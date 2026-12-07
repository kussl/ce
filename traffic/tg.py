'''
TG: a wrapper that operates k6 on macOS or Ubuntu.

Run from this folder (traffic/):

    python3 tg.py                                     # check k6, load the endpoints csv
    python3 tg.py --probe                             # ... and GET every endpoint once
    python3 tg.py --profile smoke                     # 1 VU, 5 requests: is the host alive?
    python3 tg.py --profile browse                    # 50 VUs browsing for 5 minutes
    python3 tg.py --profile ramp                      # bell curve 100 -> 2000 req/s, 2 minutes
    python3 tg.py --profile browse --base-url http://192.168.0.186
    python3 tg.py --probe --base-url http://192.168.0.186
    python3 tg.py --profile ramp --aliases aliases.txt     # k6 --local-ips from aliases.txt
    python3 tg.py --profile browse --summarize        # runs/browse_2026-12-04_130000.json
    python3 tg.py --profile smoke --summarize runs/baseline.json
    python3 tg.py --profile ramp --summarize runs/ramp_ceiling.json
    python3 tg.py --profile browse --env DURATION=3m    # override a profile constant
    python3 tg.py --profile flash --csv runs/flash.csv.gz # one row per request, gzipped

As a library:

    from tg import TG
    tg = TG(base_url="http://192.168.0.186")
    tg.check()                                      # k6 present? self.os is "mac" or "ubuntu"
    tg.load_endpoints("endpoints.csv")              # list[Endpoint], each with a full url
    tg.probe()                                      # [(endpoint, status, ms), ...]
    tg.run("smoke")                                 # k6 run smoke.js, BASE_URL from tg.base_url
    tg.run("browse")                                # same for the browsing profile
    tg.run("browse", {"VUS": 10})                   # extra keys are sent as --env too
    tg.run("browse", summary="runs/browse_2026-12-04_130000.json")
    tg.summary_path("browse")                       # the default timestamped file name
    tg.load_aliases("aliases.txt")                  # list[str], also stored in tg.aliases
    tg.aliases = usable_ips(tg.aliases)             # keep only addresses this machine has
    tg.run("ramp", aliases=["192.168.16.10"])       # k6 --local-ips 192.168.16.10
    tg.run("flash", csv="runs/flash.csv.gz")        # k6 --out csv=runs/flash.csv.gz

Profiles:
    --profile takes a name; ".js" is optional and the "k6_" prefix is optional, so
    --profile browse resolves to browse.js or k6_browse.js in traffic/ or the cwd.
    run() always hands the profile --env BASE_URL=<self.base_url>, and every key in
    the env dict is passed the same way; the profile reads it as __ENV.KEY. Right now
    BASE_URL is the only setting the profiles use - VUs, duration, delays, timeouts
    and paths are constants in the TUNING block at the top of each profile file.
    A profile that never reads __ENV simply ignores whatever tg.py sends.

Summary:
    --summarize makes k6 write the end-of-test report to runs/<profile>_<timestamp>.json
    (runs/ is created if it is missing); pass a path to name the file yourself. tg.py
    then prints the headline numbers from that json. k6's own output still streams to
    the terminal, and the exit code is k6's.

    ramp.js keeps a custom metric per step of the bell (step_N_requests, step_N_failed,
    step_N_latency), so --summarize on it also prints a per-step table: where the rate
    stopped being served, and where latency and failures started climbing. k6 exits 99
    when a threshold in the profile is crossed, 0 otherwise.

CSV:
    --csv PATH adds k6's --out csv=PATH: every metric sample, one row each, written
    as the test runs (not kept in memory). A path ending in .gz is gzipped by k6.
    Meant for the benign profiles only, so a run can be split into per-window
    success on the client side; the summary json is written as before.

Aliases:
    --aliases FILE reads one source IP per line (blank lines and # comments ignored,
    order preserved, no ranges assumed) and passes them to k6 as --local-ips. Before
    the run tg.py binds a socket to every address in the file (same on mac and
    ubuntu): lines that are not a valid IP, or that this machine cannot bind, are
    dropped, and tg.py prints how many aliases are active and will be used. If the
    file has no usable address at all, tg.py stops with exit code 1 and k6 is never
    started. tg.py reports counts only, never the addresses themselves.
    --max-aliases N caps how many of the usable aliases are sent (the first
    N in file order); 0, the default, uses every usable one. Without --aliases, k6
    uses whatever source address the OS picks.

Keep this comment in sync whenever tg.py changes.
'''

from __future__ import annotations

import argparse
import csv
import ipaddress
import json
import os
import platform
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass


DEFAULT_ENDPOINTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "endpoints.csv")
DEFAULT_PROFILES = os.path.dirname(os.path.abspath(__file__))
DEFAULT_RUNS = os.path.join(DEFAULT_PROFILES, "runs")
DEFAULT_BASE_URL = "http://192.168.0.186"


@dataclass
class Endpoint:
    """One endpoint from the endpoints csv."""

    path: str
    type: str
    url: str = ""
    trials: int = 0
    ok: int = 0
    avg_ms: float = 0.0
    min_ms: float = 0.0
    max_ms: float = 0.0


def run_stamp() -> str:
    """Timestamp for a run file, e.g. 2026-12-04_124500."""
    return time.strftime("%Y-%m-%d_%H%M%S")


def usable_ips(ips: list[str]) -> tuple[list[str], list[str]]:
    """Split ips into (can be bound on this machine, cannot), keeping file order.

    k6 can only use a source address that is actually configured on an interface,
    so each token is checked by binding a socket to it: bind succeeds only for an
    address this machine owns. Works the same on mac and ubuntu. Anything that is
    not a valid IP is unusable too.
    """
    usable, unusable = [], []
    for ip in ips:
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            unusable.append(ip)
            continue
        family = socket.AF_INET6 if addr.version == 6 else socket.AF_INET
        try:
            with socket.socket(family, socket.SOCK_STREAM) as sock:
                sock.bind((str(addr), 0))
        except OSError:
            unusable.append(ip)
        else:
            usable.append(ip)
    return usable, unusable


def read_summary(path: str) -> list[tuple[str, str]]:
    """Headline numbers from a k6 --summary-export json file, as (label, value) pairs."""
    with open(path) as f:
        metrics = json.load(f).get("metrics", {})

    def metric(name: str, field: str, default=0):
        return metrics.get(name, {}).get(field, default)

    requests = metric("http_reqs", "count")
    # http_req_failed and checks are boolean metrics: in the json export "passes"
    # counts the times the metric was true, so passes = failed requests / passed checks.
    failed_ratio = metric("http_req_failed", "value", 0)
    failed = round(failed_ratio * requests)
    checks = metrics.get("checks", {})
    passed = checks.get("passes", 0)
    checks_total = passed + checks.get("fails", 0)

    return [
        ("requests", f"{requests} at {metric('http_reqs', 'rate', 0):.1f}/s"),
        ("failed requests", f"{failed} of {requests} ({failed / requests * 100:.2f}%)" if requests else "0 of 0"),
        ("checks passed", f"{passed} of {checks_total}" if checks_total else "none in the profile"),
        ("avg response", f"{metric('http_req_duration', 'avg', 0):.1f} ms"),
        ("p95 response", f"{metric('http_req_duration', 'p(95)', 0):.1f} ms"),
        ("max response", f"{metric('http_req_duration', 'max', 0):.1f} ms"),
        ("iterations", f"{metric('iterations', 'count')} at {metric('iterations', 'rate', 0):.1f}/s"),
        ("max VUs", str(metric("vus_max", "max", 0))),
        # dropped_iterations is the ceiling tell: the arrival rate asked for more
        # requests per second than the VUs could carry.
        ("dropped iterations", str(metric("dropped_iterations", "count", 0))),
    ]


def read_steps(path: str) -> list[dict]:
    """Per-step rows from ramp.js's custom metrics: step_N_requests/failed/latency.

    Returns [] for profiles that do not define them (smoke, browse). A step with no
    failures at all has no step_N_failed metric, so its count is read as 0.
    """
    with open(path) as f:
        metrics = json.load(f).get("metrics", {})

    steps: dict[int, dict[str, float]] = {}
    for name, value in metrics.items():
        if not name.startswith("step_"):
            continue
        _, index, kind = name.split("_", 2)
        step = steps.setdefault(int(index), {"step": int(index), "requests": 0, "failed": 0})
        if kind == "requests":
            step["requests"] = value.get("count", 0)
        elif kind == "failed":
            step["failed"] = value.get("count", 0)
        elif kind == "latency":
            step["avg"] = value.get("avg", 0)
            step["p95"] = value.get("p(95)", 0)
            step["max"] = value.get("max", 0)

    return [steps[i] for i in sorted(steps)]


class TG:
    """Operate k6: check the tool, generate the script, run it."""

    def __init__(
        self,
        k6_bin: str = "k6",
        base_url: str = DEFAULT_BASE_URL,
        profiles_dir: str = DEFAULT_PROFILES,
    ) -> None:
        self.k6_bin = k6_bin
        self.base_url = base_url
        self.profiles_dir = profiles_dir
        self.os = ""
        self.k6_path = ""
        self.k6_version = ""
        self.endpoints: list[Endpoint] = []
        self.aliases: list[str] = []

    def load_aliases(self, path: str) -> list[str]:
        """Read the alias list: one source IP per line, in file order.

        Blank lines and everything after a # are ignored. Nothing is expanded into
        ranges - every line is handed to k6 exactly as written.
        """
        aliases = []
        with open(path) as f:
            for line in f:
                ip = line.split("#", 1)[0].strip().rstrip(",")
                if ip:
                    aliases.append(ip)
        self.aliases = aliases
        return aliases

    def load_endpoints(self, path: str) -> list[Endpoint]:
        """Read a endpoints csv into Endpoint instances, paths joined to self.base_url."""
        endpoints = []
        with open(path, newline="") as f:
            for row in csv.DictReader(f):
                ep_path = row.get("endpoint", "").strip()
                endpoints.append(
                    Endpoint(
                        path=ep_path,
                        type=row.get("type", "").strip(),
                        url=urllib.parse.urljoin(self.base_url, ep_path),
                        trials=int(row.get("trials") or 0),
                        ok=int(row.get("ok") or 0),
                        avg_ms=float(row.get("avg_ms") or 0.0),
                        min_ms=float(row.get("min_ms") or 0.0),
                        max_ms=float(row.get("max_ms") or 0.0),
                    )
                )
        self.endpoints = endpoints
        return endpoints

    def probe(self, timeout: float = 5.0) -> list[tuple[Endpoint, int, float]]:
        """GET every endpoint url once. Return (endpoint, status, ms); status 0 means no response."""
        results = []
        for ep in self.endpoints:
            start = time.monotonic()
            try:
                with urllib.request.urlopen(ep.url, timeout=timeout) as resp:
                    status = resp.status
            except urllib.error.HTTPError as exc:
                status = exc.code
            except (urllib.error.URLError, OSError):
                status = 0
            results.append((ep, status, (time.monotonic() - start) * 1000.0))
        return results

    def check(self) -> bool:
        """Detect the OS and verify k6 is installed. Return True if usable."""
        system = platform.system().lower()

        if system == "darwin":
            self.os = "mac"
        elif system == "linux":
            release = ""
            for path in ("/etc/os-release", "/usr/lib/os-release"):
                try:
                    with open(path) as f:
                        release = f.read()
                    break
                except OSError:
                    continue

            ids = []
            for line in release.splitlines():
                key, _, value = line.partition("=")
                if key in ("ID", "NAME"):
                    ids.append(value.strip().strip('"').lower())

            self.os = "ubuntu" if "ubuntu" in ids else "linux"
        else:
            self.os = system

        self.k6_path = shutil.which(self.k6_bin)
        if not self.k6_path:
            return False

        try:
            result = subprocess.run(
                [self.k6_path, "version"],
                capture_output=True,
                text=True,
                check=True,
            )
        except (OSError, subprocess.SubprocessError):
            return False

        self.k6_version = result.stdout.strip()
        return True

    def resolve_profile(self, profile: str) -> str:
        """Find the k6 js file for a profile name; .js and the k6_ prefix are optional."""
        names = [profile, profile + ".js", "k6_" + profile, "k6_" + profile + ".js"]
        for directory in (self.profiles_dir, os.getcwd()):
            for name in names:
                path = os.path.join(directory, name)
                if os.path.isfile(path):
                    return path
        raise FileNotFoundError(
            f"no k6 profile {profile!r} in {self.profiles_dir} or {os.getcwd()}"
        )

    def summary_path(self, profile: str, runs_dir: str = DEFAULT_RUNS) -> str:
        """Default summary file for a profile: runs/browse_2026-12-04_124500.json."""
        name = os.path.basename(profile)
        if name.endswith(".js"):
            name = name[:-3]
        if name.startswith("k6_"):
            name = name[3:]
        return os.path.join(runs_dir, f"{name}_{run_stamp()}.json")

    def run(
        self,
        profile: str,
        env: dict | None = None,
        summary: str | None = None,
        aliases: list[str] | None = None,
        csv: str | None = None,
    ) -> subprocess.CompletedProcess:
        """Run k6 on a profile.

        env is handed to k6 as --env KEY=VALUE, read by the profile as __ENV.KEY;
        BASE_URL is always sent from self.base_url unless the caller overrides it.
        summary is a path for k6 --summary-export; its folder is created if missing.
        aliases is the list of source IPs for k6 --local-ips; when it is None the
        list loaded by load_aliases() is used, and an empty list means no flag.
        csv is a path for k6 --out csv (gzipped when it ends in .gz); its folder is
        created if missing.
        """
        if not self.k6_path and not self.check():
            raise RuntimeError(f"k6 not found (detected os: {self.os})")

        settings = {"BASE_URL": self.base_url}
        settings.update(env or {})

        ips = aliases if aliases is not None else self.aliases

        cmd = [self.k6_path, "run"]
        if ips:
            cmd.extend(["--local-ips", ",".join(ips)])
        if summary:
            directory = os.path.dirname(summary)
            if directory:
                os.makedirs(directory, exist_ok=True)
            cmd.extend(["--summary-export", summary])
        if csv:
            directory = os.path.dirname(csv)
            if directory:
                os.makedirs(directory, exist_ok=True)
            cmd.extend(["--out", f"csv={csv}"])
        for key, value in settings.items():
            cmd.extend(["--env", f"{key}={value}"])
        cmd.append(self.resolve_profile(profile))
        return subprocess.run(cmd)

    def generate(self):
        """Generate the k6 script. Empty for now."""
        return
        yield


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Operate k6 through TG")
    parser.add_argument(
        "--endpoints",
        default=DEFAULT_ENDPOINTS,
        help=f"csv of endpoints to load (default: {DEFAULT_ENDPOINTS})",
    )
    parser.add_argument(
        "--base-url",
        default=DEFAULT_BASE_URL,
        help="host the endpoint paths are joined to (default: %(default)s)",
    )
    parser.add_argument(
        "--probe",
        action="store_true",
        help="GET every endpoint url once and report status and latency",
    )
    parser.add_argument(
        "--profile",
        help="k6 profile to run, .js optional (e.g. --profile ramp runs ramp.js or k6_ramp.js)",
    )
    parser.add_argument(
        "--summarize",
        nargs="?",
        default=None,
        const="",
        help="save k6's summary json. Without a value: runs/<profile>_<timestamp>.json "
        f"(default folder {DEFAULT_RUNS}); with a value, that exact path",
    )
    parser.add_argument(
        "--csv",
        help="k6 --out csv to this path: one row per metric sample, gzipped if it "
        "ends in .gz",
    )
    parser.add_argument(
        "--aliases",
        help="file of source IP aliases, one per line, passed to k6 as --local-ips",
    )
    parser.add_argument(
        "--max-aliases",
        type=int,
        default=0,
        help="use at most this many of the usable aliases (0 = use all of them)",
    )
    parser.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="extra k6 --env KEY=VALUE handed to the profile, repeatable "
            "(e.g. --env DURATION=3m for browse)",
    )
    # Add parameters here, e.g.:
    #   parser.add_argument("--url", required=True, help="target url")
    #   parser.add_argument("--vus", type=int, default=10, help="virtual users")
    args = parser.parse_args(argv)

    tg = TG(base_url=args.base_url)
    if not tg.check():
        print(f"k6 not found (detected os: {tg.os})")
        return 1

    print(f"k6 {tg.k6_version} found on {tg.os} at {tg.k6_path}")

    try:
        endpoints = tg.load_endpoints(args.endpoints)
    except OSError as exc:
        print(f"could not read endpoints file {args.endpoints}: {exc}")
        return 1

    print(f"{len(endpoints)} endpoints loaded from {args.endpoints}")

    if args.aliases:
        try:
            aliases = tg.load_aliases(args.aliases)
        except OSError as exc:
            print(f"could not read aliases file {args.aliases}: {exc}")
            return 1

        usable, unusable = usable_ips(aliases)
        if not usable:
            print(f"no usable aliases in {args.aliases} on {tg.os}")
            if aliases:
                print(f"  none of the {len(aliases)} address(es) in the file can be "
                      "bound on this machine")
            else:
                print("  the file has no IP addresses")
            return 1

        total_usable = len(usable)
        if args.max_aliases > 0 and total_usable > args.max_aliases:
            usable = usable[:args.max_aliases]
            print(f"{len(usable)} alias(es) of {total_usable} usable will be used "
                f"(--max-aliases {args.max_aliases}) on {tg.os}")
        else:
            print(f"{len(usable)} alias(es) active for --local-ips on {tg.os}")
        if unusable:
            print(f"  {len(unusable)} address(es) in the file are not available "
                "on this machine")

        tg.aliases = usable

    if args.probe:
        results = tg.probe()
        for ep, status, ms in results:
            print(f"{status:>3} {ms:8.1f} ms  {ep.type:6s} {ep.url}")
        alive = sum(1 for _, status, _ in results if status == 200)
        print(f"{alive}/{len(results)} responded 200")

    if args.profile:
        try:
            script = tg.resolve_profile(args.profile)
        except FileNotFoundError as exc:
            print(exc)
            return 1

        summary = None
        if args.summarize is not None:
            summary = args.summarize or tg.summary_path(args.profile)

        print(f"running k6 with profile {script} (BASE_URL={tg.base_url})")
        if tg.aliases:
            print(f"k6 --local-ips {len(tg.aliases)} alias(es) from {args.aliases}")

        env = {}
        for item in args.env:
            key, _, value = item.partition("=")
            if not key:
                print(f"--env {item!r} is not KEY=VALUE")
                return 1
            env[key] = value
        if env:
            print("k6 --env " + " ".join(f"{key}={value}" for key, value in env.items()))

        if args.csv:
            print(f"k6 --out csv={args.csv}")
        result = tg.run(args.profile, env=env, summary=summary, csv=args.csv)
        print(f"k6 finished, exit code {result.returncode}")

        if summary:
            if os.path.isfile(summary):
                print(f"summary saved to {summary}")
                for label, value in read_summary(summary):
                    print(f"  {label:16s} {value}")

                steps = read_steps(summary)
                if steps:
                    print(f"  {'step':>4} {'reqs':>7} {'failed':>7} {'fail %':>7} {'avg ms':>8} {'p95 ms':>8} {'max ms':>8}")
                    for s in steps:
                        pct = s["failed"] / s["requests"] * 100 if s["requests"] else 0
                        print(
                            f"  {s['step']:>4} {s['requests']:>7} {s['failed']:>7} {pct:>7.1f} "
                            f"{s.get('avg', 0):>8.1f} {s.get('p95', 0):>8.1f} {s.get('max', 0):>8.1f}"
                        )
            else:
                print(f"k6 wrote no summary to {summary}")

        return result.returncode

    if args.summarize is not None:
        print("--summarize needs --profile, there is nothing to run")
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
