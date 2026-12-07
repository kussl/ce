#!/usr/bin/env python3
'''
orch.py - the orchestrator: one function per experiment, chosen with --experiment.

Run from the repo root:

    python3 orch.py --list                          # every experiment available
    python3 orch.py --experiment smoke              # smoke on sb and olds
    python3 orch.py --experiment smoke --base-url http://192.168.0.186
    python3 orch.py --experiment smoke --host sb    # only one of the two hosts
    python3 orch.py --experiment benign             # benign browsing, olds only
    python3 orch.py --experiment flash              # flash crowd, olds only
    python3 orch.py --experiment blended_flash      # flash on sb + ramp on olds
    python3 orch.py --experiment waves_flash        # flash on sb + ramp waves on olds
    python3 orch.py --experiment smoke --dry-run    # push nothing, only report
    python3 orch.py --experiment smoke --aliases aliases.txt
    python3 orch.py --experiment smoke --aliases aliases.txt --max-aliases 4
    python3 orch.py --experiment blended --aliases aliases.txt --max-ramp-aliases 4 --max-browse-aliases 20
    python3 orch.py --experiment benign --aliases aliases.txt --timeout 180
    python3 orch.py --experiment ramp --timeout 180
    python3 orch.py --experiment smoke --grace 5 --monitor-interval 2
    python3 orch.py --experiment waves --switch-behavior restricted
    python3 orch.py --experiment waves --nginx-configs restricted=nginx_restricted_gate.conf
    python3 orch.py --experiment flash --nginx-configs restricted=nginx_restricted_perip1.conf --php-configs restricted=php_restricted.yaml
    python3 orch.py --experiment waves --reps 3            # 3 reps, 30 s apart
    python3 orch.py --experiment blended --reps 2 --rep-delay 60

Every experiment prints numbered stages as it goes. Stage 1 announces the machine
(or machines) the experiment is running on, the last stage prints one [OK]/[FAIL]
line per host.

Experiments and the hosts they use:
    smoke   sb + olds      benign  olds      ramp    olds      flash  olds
    blended sb + olds      waves   sb + olds
    blended_flash sb + olds  waves_flash sb + olds
    Each experiment declares its own hosts in EXPERIMENT_HOSTS; --host can only
    narrow that list, never add a machine the experiment does not use.

Repeating a run:
    --reps N runs the same experiment N times back to back, waiting --rep-delay
    seconds (30 by default) before each new rep. A rep that fails stops the
    experiment: the later reps are not run. All the reps share one folder,
    results/<experiment>_<timestamp>/, as rep1/, rep2/, ... and every rep folder
    holds exactly what a single run always held: run.json, monitor.db, monitor.log,
    analysis.txt and the pulled k6 files. The server-side db is then named
    <experiment>_<timestamp>_rep<N>.db so the reps never overwrite each other.
    With --reps 1, the default, nothing changes: the run stays directly in
    results/<experiment>_<timestamp>/.

blended and waves are staggered: the crowd (browse.js, or flash.js in blended_flash
and waves_flash) runs on sb, and the ramp starts on olds after a delay. If any run
(sb's crowd or an earlier wave) exits non-zero before a ramp would start, that ramp and
every later one never run and the experiment stops. A schedule dict
{host: [(profile, delay_seconds, run_seconds, extra_flags), ...]} is what staggers a
run; a host may list several runs, one after the other, which is how waves repeats
the ramp. Every other experiment leaves the schedule empty, so all its hosts start
at once.

Stages, identical for every experiment:
    1. announce the host(s) this experiment runs on
    2. push traffic/ to those hosts by running utilities/update_client.py push as
       a plain command
    3. push the monitor stack to the server with utilities/update_server.py:
       monitor.py -> ~/eg and manager/*.py, *.yaml, *.conf -> ~/eg/manager, followed by
       update_server.py's remote py_compile. Every run does this, so the server
       never runs an old monitor
    4. check each host's traffic folder and k6 binary over ssh
    5. with --aliases FILE, pass that file name to tg.py on every host; orch does
       not copy it - each host already has its own file in its traffic folder, and
       tg.py keeps only the addresses that host can bind (exit 1 if none of them
       are). orch asks tg.py for that count on every host first, with no profile,
       so a host that cannot bind any alias stops the run before the monitor starts.
       --max-ramp-aliases N caps aliases for runs on olds, and --max-browse-aliases N
       caps aliases for runs on sb. The old --max-aliases N still works as a fallback
       for a host whose specific cap is 0; the default 0 uses every alias available.
    6. spawn monitor.py on the server (egs) in the background. Its db is
       ~/eg/monitor_runs/<experiment>_<timestamp>.db (override with --monitor-db),
       and its console output is captured to
       results/<experiment>_<timestamp>/monitor.log. The db holds samples,
       http_codes and switches; in ips/switch mode it also writes one health row per
       interval (score, components, window, threshold, profile state). smoke monitors
       only (mode run); benign, flash, ramp, blended, blended_flash, waves and
       waves_flash run mode switch, which scores
       health and moves nginx/php between the default and restricted profiles
    7. wait --grace seconds (default 30) so the monitor is already sampling when
       the traffic starts (the monitor's startup php-fpm restart must be over). flash
       and waves set their own 30 s grace inside the function, so --grace does not
       change them
    8. run "python3 tg.py --profile <profile> --summarize <path>" on every host over
       ssh, printing progress while they run and each host's output when it ends.
       Hosts start together unless the experiment gives them a schedule, and a run
       that exits non-zero before a delayed run starts stops the experiment. Each
       ssh run is allowed twice its profile's duration: the profile's own seconds plus
       the time ssh, python and k6 take to start and k6 takes to write its summary. Each
       run's output is also saved to
       results/<experiment>_<timestamp>/<host>.log, or <host>_w<n>.log when a host
       runs more than one profile; each of those runs also writes its own k6 summary
       (runs/<profile>_<timestamp>_w<n>.json on the host). If a run fails before a
       delayed one starts, the runs already going are still waited for and only the
       runs that never started are marked "not started". Runs of a benign profile
       (BENIGN_PROFILES) also get --csv runs/<profile>_<timestamp>.csv.gz: k6's
       per-request log, for per-window benign success in analysis.py
    9. stop the monitor (SIGTERM; monitor.py finishes the current sample, commits
       and exits), pull its db to results/<experiment>_<timestamp>/monitor.db,
       delete that db from the server, then pull every host's k6 summary json (and
       each benign run's csv, as <host>_k6.csv.gz) into the same folder and write
       run.json with the settings of this run and, per
       host, its exit code, elapsed time and the last line it printed. It then runs
       analysis.py on that folder and saves its tables as analysis.txt in the same
       place
    10. summary: exit code, elapsed time and headline k6 numbers per host

Health tuning is not a command line flag: each switching experiment hardcodes its
own dict (window, threshold, hysteresis, exit_samples, weights) inside its function
and hands it to run_experiment, which turns it into monitor.py's --health-* flags.
--switch-behavior default|restricted replaces only threshold, hysteresis and
exit_samples so the switch never moves; auto (the default) leaves the dict alone.
The profile files are flags: --nginx-configs and --php-configs name the file a state
uses as comma-separated state=file pairs (e.g.
'restricted=nginx_restricted_gate.conf,default=nginx_default.conf'), and leaving them
out keeps the profiles monitor.py already knows.
An experiment can also pass restart_php=True to run_experiment, which makes
monitor.py apply php profiles with a stop/start restart rather than a reload.

Adding an experiment:
    define a function named after it, add it to EXPERIMENTS, and list the machines
    it runs on in EXPERIMENT_HOSTS. The function receives
    (base_url, hosts, timeout, dry_run, aliases, max_aliases, grace, interval,
    monitor_db, switch_behavior, rep, base_dir), where max_aliases may be an int
    or a host map such as {"olds": 4, "sb": 20}, and returns 0 on success, 1 on
    failure. Call
    run_experiment(name, profile, hosts, ..., monitor_mode=..., health=...) so the
    stages and the announcements stay the same as every other experiment.

Exit code: 0 when every host of the experiment succeeded, 1 otherwise. All ssh /
subprocess failures are captured, never raised.

Keep this comment in sync whenever orch.py changes.
'''
import argparse
import json
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
UPDATE_CLIENT = os.path.join(ROOT, "utilities", "update_client.py")
UPDATE_SERVER = os.path.join(ROOT, "utilities", "update_server.py")
ANALYSIS = os.path.join(ROOT, "analysis.py")
DEFAULT_BASE_URL = "http://192.168.0.186"
# The machines each experiment runs on. --host can narrow this, never widen it.
EXPERIMENT_HOSTS = {}  # filled in next to the experiment functions below
# Where each host keeps its working copy of traffic/.
HOSTS = {
    "sb": "~/eg/traffic",
    "olds": "/data/eg/traffic",
}
# ssh runs a non-login shell, so k6's install locations are often missing from
# PATH even when k6 is installed (sb: /usr/local/bin/k6).
PATH_EXTRAS = ("/usr/local/bin", "/opt/homebrew/bin")

# The machine under test. monitor.py is deployed there by utilities/update_server.py.
SERVER = "egs"
SERVER_MONITOR_DIR = "~/eg"
SERVER_MANAGER_DIR = "~/eg/manager"
SERVER_MONITOR_RUNS = "~/eg/monitor_runs"
DEFAULT_GRACE = 30
DEFAULT_INTERVAL = 1.0
# --switch-behavior freezes the switch with thresholds only, no monitor change. The
# score is a weighted sum of components in [0, 1], so threshold 1.0 is never reached
# (stays default) and threshold 0.0 is reached on the first sample, and leaving needs
# score < 0.0 - 0.0, which is impossible (stays restricted). Note that the monitor
# starts on default, so "restricted" is applied at the first sample, one interval
# after the grace period ends.
FROZEN_HEALTH = {
    "default": {"threshold": 1.0, "hysteresis": 0.0, "exit_samples": 1},
    "restricted": {"threshold": 0.0, "hysteresis": 0.0, "exit_samples": 1},
}
# Profile files picked by --nginx-configs/--php-configs, "state=file" pairs. Empty
# means the profiles monitor.py already knows. Set in main(), so every experiment
# uses them without its own function having to carry them.
CONFIGS = {"nginx": "", "php": ""}
# Every experiment states its own run durations inside its function, so each ssh run
# gets a deadline of its own: twice the profile's duration. The extra half covers ssh
# connect, python and k6 startup and k6 writing its summary, which measured about 15 s
# on a 60 s profile and is what killed short runs when the slack was only 20%.
RUN_DEADLINE_FACTOR = 2
# Profiles that play legitimate users. Only these runs write k6's per-request csv
# (tg.py --csv); the attack runs are far heavier and their summary json is enough.
BENIGN_PROFILES = ("browse", "flash")

OK, WARN, NOTE, FAIL = "OK", "WARN", "NOTE", "FAIL"

if sys.stdout.isatty():
    GREEN, RED, YELLOW, ORANGE, RESET = "\033[32m", "\033[31m", "\033[33m", \
                                       "\033[38;5;208m", "\033[0m"
else:
    GREEN, RED, YELLOW, ORANGE, RESET = "", "", "", "", ""


def stamp():
    """Timestamp used for the monitor db and the results folder."""
    return time.strftime("%Y%m%d_%H%M%S")


def run(cmd, timeout=120):
    """Run a local command and capture every kind of failure as (rc, out, err)."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout.strip(), p.stderr.strip()
    except FileNotFoundError:
        return 127, "", f"command not found: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout}s: {' '.join(map(str, cmd))}"
    except Exception as e:
        return 1, "", f"{type(e).__name__}: {e}"


def ssh(target, command, timeout=30):
    """Run a command on a host over ssh, capturing every failure as (rc, out, err)."""
    return run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", target, command],
               timeout=timeout)


def remote_command(command):
    """Wrap a remote command so the usual k6 locations are on PATH."""
    return f"export PATH={':'.join(PATH_EXTRAS)}:$PATH; {command}"


def show(name, status, detail):
    """Print one status line."""
    color = {OK: GREEN, FAIL: RED, WARN: YELLOW, NOTE: ORANGE}[status]
    print(f"  {color}[{status:>4}]{RESET} {name:<20} {detail}")


def stage(number, total, title, detail=""):
    """Print a stage header so the run shows what is happening right now."""
    line = f"\n[stage {number}/{total}] {title}"
    if detail:
        line += f" | {detail}"
    print(line)
    sys.stdout.flush()


def push_traffic(hosts, dry_run=False):
    """Run utilities/update_client.py push as a plain command for every host."""
    cmd = [sys.executable, UPDATE_CLIENT, "push"]
    for host in hosts:
        cmd += ["--host", host]
    if dry_run:
        cmd.append("--dry-run")

    rc, out, err = run(cmd, timeout=120)
    print(out)
    if rc != 0:
        show("push traffic", FAIL, f"update_client.py exited {rc}: {err or out}")
        return False
    show("push traffic", OK, f"traffic pushed to {', '.join(hosts)}")
    return True


def push_monitor(dry_run=False):
    """Run utilities/update_server.py so the server's monitor stack matches the repo.

    This copies monitor.py to ~/eg and manager/*.py, *.yaml, *.conf to ~/eg/manager on the
    machine under test (SERVER), then py_compiles monitor.py there. Every run does
    it, so the experiment never measures an old monitor.
    """
    cmd = [sys.executable, UPDATE_SERVER, "--target", SERVER]
    if dry_run:
        cmd.append("--dry-run")
    if SERVER_MONITOR_DIR:
        cmd += ["--remote-dir", SERVER_MONITOR_DIR]
    if SERVER_MANAGER_DIR:
        cmd += ["--manager-dir", SERVER_MANAGER_DIR]

    rc, out, err = run(cmd, timeout=120)
    print(out)
    if rc != 0:
        show("push monitor", FAIL, f"update_server.py exited {rc}: {err or out}")
        return False
    verb = "would be synced" if dry_run else "synced"
    show("push monitor", OK, f"monitor.py and manager/ {verb} to {SERVER}")
    return True


def check_paths(hosts):
    """Confirm each host has its traffic folder and a k6 binary before running."""
    for host in hosts:
        remote = HOSTS[host]
        rc, out, err = ssh(
            host,
            remote_command(f"cd {remote} && echo DIR_OK && command -v k6 && k6 version"),
        )
        if rc != 0 or "DIR_OK" not in out:
            show(f"{host} traffic dir", FAIL, f"{remote} not reachable: {err or out}")
            return False
        found = [line for line in out.splitlines()[1:] if line.strip()]
        if not found:
            show(f"{host} k6", FAIL,
                f"no k6 in PATH or {', '.join(PATH_EXTRAS)} on {host}")
            return False
        show(f"{host} paths", OK, f"traffic {remote} | k6 {found[0]} ({found[-1]})")
    return True


def alias_limit(max_aliases, host):
    """Return the alias cap for one host.

    max_aliases may be a single number for all hosts or a host map such as
    {"olds": 4, "sb": 20}.
    """
    if isinstance(max_aliases, dict):
        return max_aliases.get(host, 0)
    return max_aliases


def check_aliases(hosts, base_url, aliases, max_aliases):
    """Ask tg.py, without running k6, how many of its aliases each host can bind.

    tg.py with no --profile prints the alias report and exits 1 when the file has
    no address that host can bind, so this catches a dead alias list in a couple of
    seconds instead of after the traffic has started.
    """
    for host in hosts:
        remote = HOSTS[host]
        limit = alias_limit(max_aliases, host)
        flag = f" --aliases {aliases}"
        if limit:
            flag += f" --max-aliases {limit}"
        rc, out, err = ssh(
            host, remote_command(f"cd {remote} && python3 tg.py --base-url {base_url}{flag}")
        )
        lines = [line.strip() for line in (out + "\n" + err).splitlines() if line.strip()]
        if rc != 0:
            show(f"{host} aliases", FAIL,
                 f"tg.py exited {rc}: {lines[-1] if lines else 'no output'}")
            return False
        report = next((line for line in lines if "alias" in line.lower()), "no alias report")
        show(f"{host} aliases", OK, report)
    return True


def start_remote(host, command):
    """Start command on host over ssh without waiting; returns the Popen handle."""
    return subprocess.Popen(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", host, command],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def ssh_limit(delay, seconds):
    """Seconds an ssh run is allowed, counted from the start of the experiment.

    delay is when that run starts, seconds is the profile's own duration. The deadline
    is twice that: the profile plus the time ssh, python and k6 take to start and k6
    takes to write its summary. A run that finishes normally is never cut off, and a
    run that is really hung is still stopped rather than left running forever.
    """
    return delay + RUN_DEADLINE_FACTOR * seconds


def wait_for(runs, limits, started):
    """Wait for every ssh run, printing progress until all of them finish.

    limits is {host: absolute deadline} and started is when the schedule began, so
    the seconds reported for a host are measured from the start of the experiment.
    A host still going at its own deadline is killed and reports exit code 124.

    Returns {host: (exit code, output, seconds)}.
    """
    results = {}
    while runs:
        for host, (command, proc) in list(runs.items()):
            try:
                out, _ = proc.communicate(timeout=5)
                results[host] = (proc.returncode, out, time.time() - started)
                del runs[host]
                print(f"  {host} finished in {results[host][2]:.1f}s "
                      f"(exit {proc.returncode})")
            except subprocess.TimeoutExpired:
                print(f"  {host} still running "
                      f"({time.time() - started:.1f}s of {limits[host] - started:.0f}s)")
            sys.stdout.flush()

        for host, limit in limits.items():
            if host in runs and time.time() > limit:
                proc = runs[host][1]
                proc.kill()
                out, _ = proc.communicate()
                results[host] = (124, out, time.time() - started)
                del runs[host]
                print(f"  {host} killed at its {limit - started:.0f}s deadline "
                      f"(exit 124)")
            sys.stdout.flush()
    return results


def k6_summary_path(host, profile, when, key=None):
    """Where tg.py writes k6's --summary-export json on this host for this run.

    key is the run's id from run_key. A host with several runs of the same profile
    (the waves) gets a _w<n> suffix per run, otherwise every wave would write, and
    orch would pull back, the same file.
    """
    suffix = f"_w{key.split('#', 1)[1]}" if key and "#" in key else ""
    return f"{HOSTS[host]}/runs/{profile}_{when}{suffix}.json"


def k6_csv_path(host, profile, when, key=None):
    """Where tg.py writes k6's gzipped per-request csv, or None for a non-benign
    profile (no csv is written for it)."""
    if profile not in BENIGN_PROFILES:
        return None
    suffix = f"_w{key.split('#', 1)[1]}" if key and "#" in key else ""
    return f"{HOSTS[host]}/runs/{profile}_{when}{suffix}.csv.gz"


def normalize_schedule(schedule, profile, hosts, timeout):
    """Turn any schedule shape into {host: [(profile, delay, run_seconds, extra), ...]}.

    An empty schedule means every host runs `profile` at delay 0 for `timeout`
    seconds. A host given a single tuple is wrapped in a one-item list, so the rest
    of the code only ever deals with lists and a host can have as many runs as the
    experiment wants.
    """
    if not schedule:
        return {host: [(profile, 0, timeout, "")] for host in hosts}
    normal = {}
    for host, runs in schedule.items():
        normal[host] = [runs] if isinstance(runs, tuple) else [tuple(run) for run in runs]
    return normal


def run_key(host, index, schedule):
    """The id of one scheduled run: the host alone when it has a single run."""
    return host if len(schedule[host]) == 1 else f"{host}#{index}"


def run_profile(base_url, schedule, aliases=None, max_aliases=0,
                summary_paths=None, log_dir=None, csv_paths=None):
    """Run every scheduled profile, staggered by its delay, then report each result.

    schedule is {host: [(profile, delay_seconds, run_seconds, extra_flags), ...]};
    delay 0 starts immediately, so a plain experiment is the same run on every host
    at the same time, and a host with several entries runs them one after the other
    as its delays say. run_seconds is the profile's own duration: that ssh run is
    killed only after that plus the slack, never before. Before a delayed run starts,
    the runs already going are polled: if one of them exited non-zero the experiment
    stops and the remaining runs are never started.

    aliases is the name of a file that is already in each host's traffic folder;
    it is passed to tg.py as --aliases, never copied by orch. max_aliases caps how
    many of the aliases that host can actually bind are used (0 = all of them). It
    may be one number for every host or a host map such as {"olds": 4, "sb": 20}.
    summary_paths is {run_key: path} and is passed to tg.py as --summarize, so k6
    exports its metrics json on that host for orch to pull back afterwards.
    csv_paths is {run_key: path} for the benign runs only, passed as --csv.

    log_dir, when given, is where each run's whole output is written, so a failure
    is still readable after the run.
    """
    runs = {}
    results = {}
    started = time.time()
    entries = [(host, index, run)
               for host, host_runs in schedule.items()
               for index, run in enumerate(host_runs, 1)]
    keys = [run_key(host, index, schedule) for host, index, _ in entries]

    def record(key, rc, out, seconds):
        results[key] = (rc, out, seconds)
        if log_dir:
            # sb.log for a host with one run, olds_w2.log for the second wave.
            name = key.replace("#", "_w")
            with open(os.path.join(log_dir, f"{name}.log"), "w", encoding="utf-8") as handle:
                handle.write(out if isinstance(out, str) else str(out))

    for host, index, (profile, delay, run_seconds, extra) in sorted(
            entries, key=lambda item: item[2][1]):
        key = run_key(host, index, schedule)
        if delay:
            for done, (_, proc) in list(runs.items()):
                if proc.poll() is None:
                    continue
                out, _ = proc.communicate()
                record(done, proc.returncode, out, time.time() - started)
                del runs[done]
                print(f"  {done} finished in {results[done][2]:.1f}s "
                      f"(exit {proc.returncode})")
                if proc.returncode != 0:
                    # Runs already going (sb's browse) are still waited for, so their
                    # output is kept and no ssh is left running behind the monitor;
                    # only the runs that never started are marked as such.
                    if runs:
                        going = {k: started + ssh_limit(d, s)
                                 for h, i, (_, d, s, _) in entries
                                 for k in [run_key(h, i, schedule)] if k in runs}
                        for k, (rc, out, seconds) in wait_for(runs, going, started).items():
                            record(k, rc, out, seconds)
                    for other in keys:
                        if other not in results:
                            record(other, 1, "not started: an earlier run failed", 0.0)
                    return results
            wait = delay - (time.time() - started)
            if wait > 0:
                print(f"  {key} starts in {wait:.0f}s")
                sys.stdout.flush()
                time.sleep(wait)

        remote = HOSTS[host]
        limit = alias_limit(max_aliases, host)
        flag = f" --aliases {aliases}" if aliases else ""
        if limit > 0:
            flag += f" --max-aliases {limit}"
        if summary_paths and summary_paths.get(key):
            flag += f" --summarize {summary_paths[key]}"
        if csv_paths and csv_paths.get(key):
            flag += f" --csv {csv_paths[key]}"
        command = remote_command(
            f"cd {remote} && python3 tg.py --profile {profile} "
            f"--base-url {base_url}{flag}{extra}"
        )
        runs[key] = (command, start_remote(host, command))
        print(f"  started on {host}: {command}")
    sys.stdout.flush()

    # Each run gets its own deadline: when it starts, plus its own duration, plus
    # the slack, so nothing is cut off before its profile really ends.
    limits = {run_key(host, index, schedule): started + ssh_limit(delay, seconds)
              for host, index, (_, delay, seconds, _) in entries}
    print("  ssh deadlines: " + ", ".join(
        f"{key} {limits[key] - started:.0f}s" for key in keys))
    sys.stdout.flush()
    for key, (rc, out, seconds) in wait_for(runs, limits, started).items():
        record(key, rc, out, seconds)
    for key in keys:
        if key not in results:
            record(key, 1, "not started", 0.0)

    for key in keys:
        rc, out, seconds = results[key]
        print(f"\n--- {key} (exit {rc}, {seconds:.1f}s) ---")
        print(out.strip() or "(no output)")
    return results


def monitor_paths(name, when, remote_db=None, rep=1, base_dir=None):
    """The paths one monitor run uses.

    remote_db overrides the server-side sqlite path; without it the db is
    ~/eg/monitor_runs/<experiment>_<timestamp>.db. Locally everything lands in
    results/<experiment>_<timestamp>/: monitor.db (pulled) and monitor.log
    (the monitor's own console output, captured while it runs).

    base_dir is set when the experiment is repeated with --reps: it is the shared
    results/<experiment>_<timestamp>/ folder, and this rep writes into base_dir/rep<N>
    instead, with its server db named <experiment>_<timestamp>_rep<N>.db so the reps
    never overwrite each other.
    """
    if base_dir:
        run_dir = os.path.join(base_dir, f"rep{rep}")
        remote = f"{SERVER_MONITOR_RUNS}/{name}_{when}_rep{rep}.db"
        pid = f"{SERVER_MONITOR_RUNS}/{name}_{when}_rep{rep}.pid"
    else:
        run_dir = os.path.join(ROOT, "results", f"{name}_{when}")
        remote = f"{SERVER_MONITOR_RUNS}/{name}_{when}.db"
        pid = f"{SERVER_MONITOR_RUNS}/{name}_{when}.pid"
    return {
        "db": remote_db or remote,
        "pid": pid,
        "dir": run_dir,
        "rep": rep,
        "local_db": os.path.join(run_dir, "monitor.db"),
        "local_log": os.path.join(run_dir, "monitor.log"),
        "local_analysis": os.path.join(run_dir, "analysis.txt"),
    }


def health_flags(mode, health):
    """The monitor.py health switches for a switching experiment.

    Only mode ips/switch accepts them. health is the dict each experiment defines
    for itself: window, threshold, hysteresis, exit_samples and weights.
    """
    if mode not in ("ips", "switch") or not health:
        return ""
    flags = (f" --health-window {health['window']}"
             f" --health-threshold {health['threshold']}"
             f" --health-hysteresis {health['hysteresis']}"
             f" --exit-samples {health['exit_samples']}")
    if health.get("weights"):
        flags += f" --health-weights '{json.dumps(health['weights'])}'"
    if health.get("initial_state"):
        flags += f" --initial-state {health['initial_state']}"
    return flags


def profile_flags(mode):
    """The --nginx-configs/--php-configs flags handed to monitor.py, empty when unset.

    Only ips/switch modes apply profiles, so a plain monitor run never sees them.
    """
    if mode not in ("ips", "switch"):
        return ""
    return "".join(f" --{service}-configs '{spec}'"
                   for service, spec in CONFIGS.items() if spec)


def freeze_health(health, switch_behavior):
    """Return the experiment's health dict with the switch thresholds frozen.

    switch_behavior "auto" leaves the dict untouched. "default" and "restricted" only
    change threshold, hysteresis and exit_samples so the score can never move the
    profile; window and weights still shape the health rows the monitor writes.
    """
    if switch_behavior == "auto" or not health:
        return health
    if switch_behavior == "auto_restricted":
        # auto switch, but the run starts in the restricted profile
        return dict(health, initial_state="restricted")
    frozen = dict(health)
    frozen.update(FROZEN_HEALTH[switch_behavior])
    return frozen


def spawn_monitor(paths, duration, interval, mode="run", health=None,
                  restart_php=False):
    """Start monitor.py on the server in the background and return its Popen handle.

    The monitor's console output is written straight to the local log file; its
    sqlite db is written on the server and pulled back after the run. Its pid is
    put in a file on the server so the run can stop it with SIGTERM, which monitor.py
    handles by finishing the current sample and committing.

    restart_php makes monitor.py apply php profiles with a full stop/start restart
    instead of a graceful reload, so pm.max_children changes really take effect.
    """
    # The parentheses matter: without them "&" backgrounds the whole mkdir/cd/python
    # chain, so the pid file is written before the folder exists and nothing stops
    # the monitor later.
    restart_flag = " --restart-php" if restart_php and mode in ("ips", "switch") else ""
    command = remote_command(
        f"mkdir -p {SERVER_MONITOR_RUNS} && cd {SERVER_MONITOR_DIR} && "
        f"( python3 monitor.py --interval {interval} --duration {duration} "
        f"--mode {mode} --db {paths['db']} --manager-dir {SERVER_MANAGER_DIR} "
        f"{health_flags(mode, health)}{profile_flags(mode)}{restart_flag} "
        f"& pid=$!; echo $pid > {paths['pid']}; wait $pid )"
    )
    log = open(paths["local_log"], "w")
    try:
        proc = subprocess.Popen(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", SERVER, command],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            text=True,
        )
    except Exception as exc:
        log.close()
        show("monitor spawn", FAIL, f"{type(exc).__name__}: {exc}")
        return None

    # ssh exits straight away when the server is unreachable, so a short poll is
    # enough to tell that the monitor never started; the run stops in that case.
    for _ in range(10):
        time.sleep(1)
        rc = proc.poll()
        if rc is not None:
            log.close()
            with open(paths["local_log"], "r", encoding="utf-8") as fh:
                detail = fh.read().strip() or f"ssh exited {rc}"
            show("monitor spawn", FAIL, f"monitor never started on {SERVER}: {detail}")
            return None
    return proc


def stop_monitor(paths):
    """SIGTERM the server monitor, wait for it to commit, and remove its pid file.

    If the pid file is missing, the monitor is matched by the db name in its own
    command line instead.
    """
    rc, out, err = ssh(SERVER, f"cat {paths['pid']} 2>/dev/null")
    pid = out.strip()

    if not pid:
        rc, out, err = ssh(SERVER,
                           f"pkill -TERM -f {os.path.basename(paths['db'])} 2>/dev/null; "
                           f"echo matched")
        show("monitor stop", WARN, f"no pid file, matched "
            f"{os.path.basename(paths['db'])} with pkill on {SERVER}")
        ssh(SERVER, f"rm -f {paths['pid']}")
        time.sleep(2)
        return True

    ssh(SERVER, f"kill -TERM {pid} 2>/dev/null")
    for _ in range(15):
        rc, _, _ = ssh(SERVER, f"kill -0 {pid} 2>/dev/null")
        if rc != 0:
            break
        time.sleep(1)
    ssh(SERVER, f"rm -f {paths['pid']}")
    show("monitor stop", OK, f"pid {pid} stopped on {SERVER}")
    return True


def pull_file(remote_path, local_path, timeout=60, target=None):
    """Copy a file from a host to local_path over ssh cat (binary safe).

    target defaults to SERVER (egs); the k6 summaries live on the host that ran
    the profile, so they are pulled with their own target. The bytes land in a
    temporary file first and are only moved into place when ssh succeeded and
    there is something to copy, so a missing remote file leaves no empty local
    copy behind.

    Returns the number of bytes copied, 0 when nothing was pulled.
    """
    host = target or SERVER
    part_path = f"{local_path}.part"
    try:
        with open(part_path, "wb") as handle:
            p = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", host,
                 f"cat {remote_path}"],
                stdout=handle,
                timeout=timeout,
            )
        size = os.path.getsize(part_path) if p.returncode == 0 else 0
        if size:
            os.replace(part_path, local_path)
            return size
    except Exception:
        pass
    try:
        os.remove(part_path)
    except OSError:
        pass
    return 0


def remove_remote(remote_path):
    """Delete a file on the server and confirm it is really gone."""
    rc, out, err = ssh(SERVER, f"rm -f {remote_path}; test -e {remote_path} && echo STILL_THERE || echo GONE")
    return "GONE" in out


def collect_monitor(paths, monitor):
    """Stop the server monitor, pull its db into results/<experiment>_<timestamp>/,
    and delete the db from the server."""
    stopped = stop_monitor(paths)
    if monitor:
        try:
            monitor.wait(timeout=30)
        except Exception:
            pass

    size = pull_file(paths["db"], paths["local_db"])
    if size:
        show("monitor db", OK, f"{paths['local_db']} ({size} bytes)")
    else:
        show("monitor db", FAIL, f"nothing pulled from {paths['db']}")

    if remove_remote(paths["db"]):
        show("server db", OK, f"deleted {paths['db']} on {SERVER}")
    else:
        show("server db", WARN, f"could not delete {paths['db']} on {SERVER}")
    return stopped and size > 0


def pull_summaries(paths, summary_paths):
    """Copy each run's k6 summary json into results/<experiment>_<timestamp>/."""
    saved = {}
    for key, remote in summary_paths.items():
        host = key.split("#", 1)[0]
        local = os.path.join(paths["dir"], f"{key.replace('#', '_w')}_k6_summary.json")
        size = pull_file(remote, local, target=host)
        if size:
            show(f"k6 summary {key}", OK, f"{local} ({size} bytes)")
            saved[key] = local
        else:
            show(f"k6 summary {key}", FAIL, f"nothing pulled from {remote}")
    return saved


def pull_csvs(paths, csv_paths):
    """Copy each benign run's k6 csv into results/<experiment>_<timestamp>/."""
    for key, remote in csv_paths.items():
        host = key.split("#", 1)[0]
        local = os.path.join(paths["dir"], f"{key.replace('#', '_w')}_k6.csv.gz")
        size = pull_file(remote, local, target=host)
        if size:
            show(f"k6 csv {key}", OK, f"{local} ({size} bytes)")
        else:
            show(f"k6 csv {key}", FAIL, f"nothing pulled from {remote}")


def run_analysis(paths):
    """Run analysis.py on the run folder and redirect its output to analysis.txt.

    analysis.py reads monitor.db, the *k6_summary.json files and run.json from the
    same folder, so it is called only after the db and the summaries are pulled.
    Its stdout (and stderr) goes straight into
    results/<experiment>_<timestamp>/analysis.txt; nothing is printed to the
    terminal. A failure is reported as a WARN and does not change the experiment's
    exit code: the run itself succeeded even if the tables could not be built.
    """
    try:
        with open(paths["local_analysis"], "w", encoding="utf-8") as handle:
            proc = subprocess.run(
                [sys.executable, ANALYSIS, paths["dir"]],
                stdout=handle,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=180,
            )
        rc = proc.returncode
    except Exception as exc:
        show("analysis", FAIL, f"analysis.py failed: {type(exc).__name__}: {exc}")
        return False

    size = os.path.getsize(paths["local_analysis"])
    if rc != 0:
        show("analysis", WARN,
            f"analysis.py exited {rc}, output in {paths['local_analysis']}")
        return False
    show("analysis", OK,
         f"tables saved to {paths['local_analysis']} ({size} bytes)")
    return True


def headline(local_path):
    """One line of headline numbers from a k6 --summary-export json."""
    try:
        with open(local_path) as handle:
            metrics = json.load(handle).get("metrics", {})
    except Exception:
        return None

    def metric(name, field, default=0):
        return metrics.get(name, {}).get(field, default)

    reqs = metric("http_reqs", "count")
    failed = round(metric("http_req_failed", "value", 0) * reqs)
    checks = metrics.get("checks", {})
    passed = checks.get("passes", 0)
    return (f"{reqs} reqs at {metric('http_reqs', 'rate', 0):.1f}/s, "
            f"{failed} failed, checks {passed}/{passed + checks.get('fails', 0)}, "
            f"avg {metric('http_req_duration', 'avg', 0):.1f} ms, "
            f"p95 {metric('http_req_duration', 'p(95)', 0):.1f} ms, "
            f"max VUs {metric('vus_max', 'max', 0)}")


def write_run_record(paths, name, profile, hosts, base_url, aliases, max_aliases,
                     grace, interval, monitor_mode, health, results, schedule=None,
                     switch_behavior="auto", restart_php=False):
    """Write run.json: everything this run was, so the db can be read later."""
    record = {
        "experiment": name,
        "rep": paths.get("rep", 1),
        "profile": profile,
        "hosts": list(hosts),
        "server": SERVER,
        "base_url": base_url,
        "switch_behavior": switch_behavior,
        "restart_php": restart_php,
        "nginx_configs": CONFIGS["nginx"] or None,
        "php_configs": CONFIGS["php"] or None,
        "aliases": aliases,
        "max_aliases": max_aliases,
        "max_aliases_by_host": {
            host: alias_limit(max_aliases, host) for host in hosts
        },
        "max_ramp_aliases": alias_limit(max_aliases, "olds"),
        "max_browse_aliases": alias_limit(max_aliases, "sb"),
        "grace": grace,
        "monitor_interval": interval,
        "monitor_mode": monitor_mode,
        "monitor_db": paths["db"],
        "health": health,
        "schedule": {host: [{"run": index, "profile": run, "delay": delay,
                            "run_seconds": seconds}
                           for index, (run, delay, seconds, _) in enumerate(runs, 1)]
                     for host, runs in (schedule or {}).items()},
    }
    host_results = {}
    for key, (rc, out, seconds) in results.items():
        entry = {"exit": rc, "seconds": round(seconds, 1)}
        if rc:
            lines = [line.strip() for line in (out or "").splitlines() if line.strip()]
            entry["reason"] = lines[-1] if lines else "no output"
        host_results[key] = entry
    record["host_results"] = host_results
    with open(os.path.join(paths["dir"], "run.json"), "w") as handle:
        json.dump(record, handle, indent=2)


def run_experiment(name, profile, hosts, base_url, timeout, dry_run, aliases,
                   max_aliases, grace=DEFAULT_GRACE, interval=DEFAULT_INTERVAL,
                   monitor_db=None, monitor_mode="run", health=None, schedule=None,
                   switch_behavior="auto", restart_php=False, rep=1, base_dir=None):
    """Run one profile through the stages on the hosts this experiment uses.

    Every experiment goes through the same steps: announce the machines, push
    traffic, check paths, count the aliases each host can bind, spawn the monitor
    on the server, wait the grace period, run tg.py --profile <profile> on the
    scheduled hosts (all at once unless the experiment staggers them), saving each
    host's output as <host>.log, stop the monitor and pull its db plus each host's
    k6 summary json into results/<experiment>_<timestamp>/, delete the db from the
    server, then summarise exit code and time per host.

    health is the switch-mode tuning the experiment sets for itself (see
    health_flags); it is ignored when monitor_mode is "run".

    schedule staggers the traffic: {host: [(profile, delay_seconds, run_seconds,
    extra_flags), ...]}, where run_seconds is that profile's own duration and a host
    may list several runs, one after the other; a plain tuple is accepted too. Without
    it every host runs `profile` at delay 0 for `timeout` seconds. The monitor's safety
    cap is the grace plus the latest run deadline.

    switch_behavior freezes the switch for this run: "auto" is the experiment's own
    health tuning, "default" and "restricted" replace the thresholds so the profile
    never moves (see FROZEN_HEALTH). It does nothing in mode "run", which never
    touches the profiles.

    restart_php asks the monitor to apply php profiles with a full stop/start
    restart rather than a graceful reload, which is what makes a pm.max_children
    change actually take effect. nginx is always reloaded.

    dry_run is truly dry: every stage only reports what would happen, nothing is
    pushed, ssh'd to, started, pulled or deleted.

    rep and base_dir come from --reps: base_dir is the shared
    results/<experiment>_<timestamp>/ folder and each rep writes into base_dir/rep<N>.
    Without base_dir (the default, one run) the folder stays as it always was.
    """
    total = 10
    when = stamp()
    paths = monitor_paths(name, when, monitor_db, rep, base_dir)
    schedule = normalize_schedule(schedule, profile, hosts, timeout)
    health = freeze_health(health, switch_behavior)
    keys = []
    summaries = {}
    csvs = {}
    profiles = {}
    for host, runs in schedule.items():
        for index, run in enumerate(runs, 1):
            key = run_key(host, index, schedule)
            keys.append(key)
            summaries[key] = k6_summary_path(host, run[0], when, key)
            if k6_csv_path(host, run[0], when, key):
                csvs[key] = k6_csv_path(host, run[0], when, key)
            profiles[key] = run[0]
    flags = health_flags(monitor_mode, health)
    restart_flag = (" --restart-php" if restart_php and monitor_mode in ("ips", "switch")
                    else "")

    caps = {host: alias_limit(max_aliases, host) for host in hosts}
    if aliases:
        if any(caps.values()):
            alias_detail = f"{aliases}, caps: " + ", ".join(
                f"{host} {caps[host]}" for host in hosts if caps[host]
            )
        else:
            alias_detail = f"{aliases}, all available per host"
    else:
        alias_detail = "none given"

    stage(1, total, "hosts", f"{name} runs on {', '.join(hosts)}")

    if dry_run:
        stage(2, total, "push traffic", "dry run: nothing is copied")
        print("  would run: " + " ".join(
            [sys.executable, UPDATE_CLIENT, "push"] +
            [item for host in hosts for item in ("--host", host)]
        ))
        stage(3, total, "push monitor", "dry run: nothing is copied")
        print("  would run: " + " ".join(
            [sys.executable, UPDATE_SERVER, "--target", SERVER,
             "--remote-dir", SERVER_MONITOR_DIR,
             "--manager-dir", SERVER_MANAGER_DIR, "--dry-run"]
        ))
        stage(4, total, "check paths", "dry run: no ssh")
        stage(5, total, "aliases", alias_detail)
        stage(6, total, "spawn monitor", "dry run: nothing is started")
        print(f"  would run on {SERVER}: python3 monitor.py --interval {interval} "
              f"--mode {monitor_mode} --db {paths['db']} "
              f"--manager-dir {SERVER_MANAGER_DIR}{flags}{profile_flags(monitor_mode)}{restart_flag}")
        stage(7, total, "grace", f"dry run: no {grace}s wait")
        dry_runs = [(host, index, run) for host, host_runs in schedule.items()
                    for index, run in enumerate(host_runs, 1)]
        stage(8, total, f"run {', '.join(sorted({run[0] for _, _, run in dry_runs}))}",
              "dry run: nothing is started")
        for host, index, (run_name, delay, run_timeout, extra) in dry_runs:
            key = run_key(host, index, schedule)
            limit = alias_limit(max_aliases, host)
            flag = f" --aliases {aliases}" if aliases else ""
            if limit > 0:
                flag += f" --max-aliases {limit}"
            print(f"  would run on {host} after {delay}s: python3 tg.py "
                  f"--profile {run_name} --base-url {base_url}{flag}{extra} "
                  f"--summarize {summaries[key]} "
                  + (f"--csv {csvs[key]} " if key in csvs else "") +
                  f"(allowed {ssh_limit(delay, run_timeout)}s)")
        stage(9, total, "collect results",
              "dry run: nothing pulled, nothing deleted, no analysis")
        stage(10, total, "summary", "dry run: nothing was executed")
        for host, index, (run_name, _, _, _) in dry_runs:
            show(run_key(host, index, schedule), WARN, f"{run_name} not run")
        return 0

    os.makedirs(paths["dir"], exist_ok=True)
    # The monitor is stopped when the run ends; the duration is only a safety cap,
    # and it has to outlast the latest run deadline, not just one timeout.
    duration = grace + max(ssh_limit(delay, run_timeout)
                           for host_runs in schedule.values()
                           for _, delay, run_timeout, _ in host_runs)

    stage(2, total, "push traffic", f"update_client.py push -> {', '.join(hosts)}")
    if not push_traffic(hosts, dry_run):
        return 1

    stage(3, total, "push monitor",
          f"update_server.py push -> {SERVER} ({SERVER_MONITOR_DIR})")
    if not push_monitor(dry_run):
        return 1

    stage(4, total, "check paths", "traffic folder and k6 on each host")
    if not check_paths(hosts):
        return 1

    stage(5, total, "aliases", alias_detail)
    if aliases:
        print(f"  orch does not copy alias files: every host reads its own {aliases} "
            "from its traffic folder, and tg.py keeps only the addresses that host "
            "can bind (exit 1 if none are)")
        if any(caps.values()):
            print("  caps: " + ", ".join(
                f"{host} {caps[host]}" for host in hosts if caps[host]
            ))
        if not check_aliases(hosts, base_url, aliases, max_aliases):
            print("  stopping: a host has no alias it can bind, the traffic would "
                "run from one source address")
            return 1
    else:
        print("  no alias file, k6 uses the source address the OS picks")

    stage(6, total, "spawn monitor",
          f"monitor.py on {SERVER} (mode {monitor_mode}, interval {interval}s, "
          f"cap {duration}s)")
    print(f"  monitor db: {paths['db']}")
    if restart_php and monitor_mode in ("ips", "switch"):
        print("  php-fpm is restarted (stop/start) on every profile change; nginx "
            "is still reloaded")
    if health:
        if switch_behavior == "auto_restricted":
            print("  switch behavior auto, starting in the restricted profile")
        elif switch_behavior != "auto":
            print(f"  switch behavior forced to {switch_behavior}: thresholds frozen, "
                "the switch never moves")
        print(f"  health: window {health['window']}s threshold {health['threshold']} "
            f"hysteresis {health['hysteresis']} exit_samples {health['exit_samples']} "
            f"weights {health.get('weights') or 'default cpu/http_error/throttle/accept_pressure/half_open/accept_queue'}")
    elif switch_behavior != "auto":
        print(f"  note: mode {monitor_mode} never applies profiles, so "
              f"--switch-behavior {switch_behavior} has no effect")
    monitor = spawn_monitor(paths, duration, interval, monitor_mode, health,
                            restart_php)
    if monitor is None:
        return 1

    stage(7, total, "grace", f"{grace}s before the traffic starts")
    time.sleep(grace)

    stage(8, total, f"run {', '.join(sorted({run[0] for host_runs in schedule.values() for run in host_runs}))}",
          "; ".join(f"{run_key(host, index, schedule)}: {run[0]} after {run[1]}s"
                    for host, host_runs in schedule.items()
                    for index, run in enumerate(host_runs, 1)))
    results = run_profile(base_url, schedule,
                          aliases=aliases, max_aliases=max_aliases,
                          summary_paths=summaries, log_dir=paths["dir"],
                          csv_paths=csvs)

    stage(9, total, "collect results", os.path.relpath(paths["dir"], ROOT))
    collect_monitor(paths, monitor)
    saved = pull_summaries(paths, summaries)
    pull_csvs(paths, csvs)
    write_run_record(paths, name, profile, hosts, base_url, aliases, max_aliases,
                     grace, interval, monitor_mode, health, results, schedule,
                     switch_behavior, restart_php)
    print(f"  run.json written to {paths['dir']}")
    run_analysis(paths)

    stage(10, total, "summary", f"{len(keys)} ssh run(s) on {', '.join(hosts)}")
    for key in keys:
        rc, _, seconds = results[key]
        line = f"{profiles[key]} exit {rc} in {seconds:.1f}s"
        if key in saved:
            numbers = headline(saved[key])
            if numbers:
                line += f" | {numbers}"
        if rc == 0:
            status = OK
        elif rc == 255 and key in saved:
            status = NOTE
            line += " | k6 ended abnormally, run completed"
        else:
            status = FAIL
        show(key, status, line)
    return 0 if all(rc == 0 for rc, _, _ in results.values()) else 1


def smoke(base_url, hosts, timeout, dry_run=False, aliases=None, max_aliases=0,
          grace=DEFAULT_GRACE, interval=DEFAULT_INTERVAL, monitor_db=None,
          switch_behavior="auto", rep=1, base_dir=None):
    """Smoke test: 1 VU, 5 requests per host, sb and olds at the same time.

    The monitor samples only (mode run): it changes nothing on the server, so this
    experiment has no health tuning of its own.
    """
    smoke_seconds = 15  # smoke.js: 1 VU, 5 requests, 0.5 s pauses
    schedule = {host: ("smoke", 0, smoke_seconds, "") for host in hosts}
    return run_experiment("smoke", "smoke", hosts, base_url, timeout, dry_run,
                          aliases, max_aliases, grace, interval, monitor_db, "run",
                          None, schedule, switch_behavior, rep=rep, base_dir=base_dir)


def benign(base_url, hosts, timeout, dry_run=False, aliases=None, max_aliases=0,
           grace=DEFAULT_GRACE, interval=DEFAULT_INTERVAL, monitor_db=None,
           switch_behavior="auto", rep=1, base_dir=None):
    """Benign browsing (browse.js, 50 VUs for 1 minute) on olds only.

    The monitor runs in switch mode: it scores server health every interval and
    moves nginx/php between the default and restricted profiles when the score
    crosses the threshold below.
    """
    browse_seconds = 60  # browse.js default DURATION
    # window 10 s means every score is the average of the last 10 samples.
    health = {
        "window": 10.0,
        "threshold": 0.45,
        "hysteresis": 0.10,
        "exit_samples": 3,
        "weights": {"cpu": 0.25, "http_error": 0.25, "throttle": 0.25,
                    "accept_pressure": 0.25, "half_open": 0.0, "accept_queue": 0.0},
    }
    schedule = {host: ("browse", 0, browse_seconds, "") for host in hosts}
    return run_experiment("benign", "browse", hosts, base_url, timeout, dry_run,
                         aliases, max_aliases, grace, interval, monitor_db,
                         "switch", health, schedule, switch_behavior,
                         rep=rep, base_dir=base_dir)


def flash(base_url, hosts, timeout, dry_run=False, aliases=None, max_aliases=0,
          grace=DEFAULT_GRACE, interval=DEFAULT_INTERVAL, monitor_db=None,
          switch_behavior="auto", rep=1, base_dir=None):
    """Flash crowd (flash.js, 330 users for 180 s) on olds only.

    Each user is closed-loop and gentle, like browse.js; only the crowd size makes
    the load heavy. The crowd ramps from 0 to 330 users in 30 s and then holds. The
    monitor runs in switch mode with the health dict below, the same tuning benign
    uses, so nginx/php move to the restricted profile when the score crosses the
    threshold and back to default when it stays under it for exit_samples samples.
    """
    flash_seconds = 180  # flash.js DURATION
    vus = 330           # flash.js VUS: users in the crowd
    rise = 30           # flash.js RISE: seconds to reach that many users
    grace = 30  # flash wants 30 s of sampling first: the monitor restarts php-fpm
    health = {
        "window": 10.0,
        "threshold": 0.45,
        "hysteresis": 0.10,
        "exit_samples": 3,
        "weights": {"cpu": 0.25, "http_error": 0.25, "throttle": 0.25,
                    "accept_pressure": 0.25, "half_open": 0.0, "accept_queue": 0.0},
    }
    schedule = {
        host: ("flash", 0, flash_seconds,
               f" --env DURATION={flash_seconds}s --env VUS={vus} --env RISE={rise}s")
        for host in hosts
    }
    return run_experiment("flash", "flash", hosts, base_url, timeout, dry_run,
                         aliases, max_aliases, grace, interval, monitor_db,
                         "switch", health, schedule, switch_behavior,
                         rep=rep, base_dir=base_dir)


def ramp(base_url, hosts, timeout, dry_run=False, aliases=None, max_aliases=0,
         grace=DEFAULT_GRACE, interval=DEFAULT_INTERVAL, monitor_db=None,
         switch_behavior="auto", rep=1, base_dir=None):
    """Ramp requests/sec from 10 to 1000 on olds only (ramp.js, 1 minute total).

    The first half of the run climbs in 10 s steps, the second half holds at 1000
    req/s. The monitor runs in switch mode with the health dict below, so nginx/php
    move to the restricted profile when the score crosses the threshold and back to
    default when it stays under it for exit_samples samples.
    """
    # window 5 s reacts twice as fast as benign because the load changes every 10 s
    # during the ramp, and exit_samples 2 avoids staying restricted for a long time
    # after the score drops.
    health = {
        "window": 5.0,
        "threshold": 0.50,
        "hysteresis": 0.20,
        "exit_samples": 2,
        "weights": {"cpu": 0.25, "http_error": 0.25, "throttle": 0.25,
                    "accept_pressure": 0.25, "half_open": 0.0, "accept_queue": 0.0},
    }
    return run_experiment("ramp", "ramp", hosts, base_url, timeout, dry_run,
                         aliases, max_aliases, grace, interval, monitor_db,
                         "switch", health, None, switch_behavior,
                         rep=rep, base_dir=base_dir)


# Blended load: sb runs a benign crowd for 3 minutes while olds takes the 1 minute
# ramp, which starts 60 s after the crowd does. The ramp is the load that can push
# the score over the threshold, so blended tunes the switch itself. The crowd profile
# is a parameter: blended_flash swaps browse.js for flash.js and everything else stays.


def blended(base_url, hosts, timeout, dry_run=False, aliases=None, max_aliases=0,
            grace=DEFAULT_GRACE, interval=DEFAULT_INTERVAL, monitor_db=None,
            switch_behavior="auto", rep=1, base_dir=None, crowd="browse",
            crowd_env=""):
    """Run a benign crowd on sb for 3 minutes, with a 1 minute ramp on olds from 60 s.

    crowd is the profile sb runs (browse.js by default) and crowd_env is the extra
    --env flags that profile needs; sb always gets --env DURATION=<crowd_seconds>s.
    60 s after the crowd starts, olds runs the 1 minute ramp while sb keeps going. If
    any run exits non-zero before the ramp would start, the ramp is never run and the
    experiment stops. The monitor runs in switch mode with the health dict below.
    """
    crowd_seconds = 240  # sb: 3 minutes of benign crowd traffic
    ramp_seconds = 60    # olds: the 1 minute ramp
    ramp_delay = 60      # the ramp starts 60 s after the crowd does
    health = {
        "window": 5.0,
        "threshold": 0.50,
        "hysteresis": 0.20,
        "exit_samples": 2,
        "weights": {"cpu": 0.25, "http_error": 0.25, "throttle": 0.25,
                    "accept_pressure": 0.25, "half_open": 0.0, "accept_queue": 0.0},
    }
    schedule = {
        "sb": (crowd, 0, crowd_seconds, f" --env DURATION={crowd_seconds}s{crowd_env}"),
        "olds": ("ramp", ramp_delay, ramp_seconds, ""),
    }
    schedule = {host: item for host, item in schedule.items() if host in hosts}
    name = "blended" if crowd == "browse" else f"blended_{crowd}"
    return run_experiment(name, f"{crowd}+ramp", hosts, base_url, timeout, dry_run,
                         aliases, max_aliases, grace, interval, monitor_db,
                         "switch", health, schedule, switch_behavior,
                         rep=rep, base_dir=base_dir)


def blended_flash(base_url, hosts, timeout, dry_run=False, aliases=None, max_aliases=0,
                  grace=DEFAULT_GRACE, interval=DEFAULT_INTERVAL, monitor_db=None,
                  switch_behavior="auto", rep=1, base_dir=None):
    """blended with flash.js on sb instead of browse.js: 330 users for 3 minutes.

    The timing is exactly blended's: the crowd runs 240 s on sb and the 1 minute ramp
    still starts on olds at 60 s. flash.js takes VUS and RISE through --env, so they
    are set here. The switch tuning is blended's own health dict.
    """
    vus = 330  # flash.js VUS: users in the crowd
    rise = 60  # flash.js RISE: seconds to reach that many users
    return blended(base_url, hosts, timeout, dry_run, aliases, max_aliases, grace,
                   interval, monitor_db, switch_behavior,
                   rep=rep, base_dir=base_dir,
                   crowd="flash", crowd_env=f" --env VUS={vus} --env RISE={rise}s")


# Waves: the same blend as blended, but the ramp on olds is repeated instead of
# running once. sb browses for the whole run, and each wave is preceded by a quiet
# headroom so the server has a chance to come back to the default profile before the
# next wave. waves tunes the switch with its own health dict, written inside the
# function, because each wave only loads the server for 30 s.


def waves(base_url, hosts, timeout, dry_run=False, aliases=None, max_aliases=0,
          grace=DEFAULT_GRACE, interval=DEFAULT_INTERVAL, monitor_db=None,
          switch_behavior="auto", rep=1, base_dir=None, crowd="browse",
          crowd_env="",total_seconds=270):
    """Run a benign crowd on sb for 270 s with 30 s ramp waves on olds.

    The three constants below are the whole experiment: total_seconds is how long sb
    runs the crowd, headroom is the quiet gap before a wave, and wave_seconds is how
    long each ramp lasts. The first wave starts after headroom, every later wave starts
    headroom after the previous one ends, so headroom + wave_seconds is the period and
    the run holds as many whole waves as total_seconds allows (3 here, starting at
    60 s, 150 s and 240 s). ramp.js reads its duration from --env DURATION in seconds.
    grace is fixed at 30 s in this experiment, so --grace has no effect here. crowd is
    the profile sb runs (browse.js by default) and crowd_env the extra --env flags
    it needs; sb always gets --env DURATION=<total_seconds>s. If any run (sb's crowd
    or an earlier wave) exits non-zero before a wave would start, the waves that have
    not started are skipped and the experiment stops. The monitor runs in switch mode
    with the health dict defined below.
    """
    # sb: the full run of benign crowd traffic
    headroom = 60        # quiet gap between waves
    wave_seconds = 30    # length of each ramp wave
    wave_count = (total_seconds - headroom) // (headroom + wave_seconds) + 1
    grace = 30  # this experiment wants 30 s of sampling before the first wave
    # Health tuning for this run: window is how many seconds of samples the score
    # averages, threshold moves default -> restricted, hysteresis is how far the
    # score must drop to leave, exit_samples is how many low samples that takes.
    # The weights add up to 1 over components each in [0, 1].
    health = {
        "window": 5.0,
        "threshold": 0.50,
        "hysteresis": 0.20,
        "exit_samples": 2,
        "weights": {"cpu": 0.45, "http_error": 0.45, "throttle": 0.05,
                    "accept_pressure": 0.05, "half_open": 0.0, "accept_queue": 0.0},
    }
    schedule = {
        "sb": [(crowd, 0, total_seconds, f" --env DURATION={total_seconds}s{crowd_env}")],
        "olds": [("ramp", headroom + i * (headroom + wave_seconds), wave_seconds,
                  f" --env DURATION={wave_seconds}") for i in range(wave_count)],
    }
    schedule = {host: runs for host, runs in schedule.items() if host in hosts}
    name = "waves" if crowd == "browse" else f"waves_{crowd}"
    return run_experiment(name, f"{crowd}+ramp", hosts, base_url, timeout, dry_run,
                         aliases, max_aliases, grace, interval, monitor_db,
                         "switch", health, schedule, switch_behavior,
                         rep=rep, base_dir=base_dir)


def waves_flash(base_url, hosts, timeout, dry_run=False, aliases=None, max_aliases=0,
                grace=DEFAULT_GRACE, interval=DEFAULT_INTERVAL, monitor_db=None,
                switch_behavior="auto", rep=1, base_dir=None):
    """waves with flash.js on sb instead of browse.js: 330 users for 270 s.

    Nothing else changes: the 3 waves on olds still run 30 s each, 60 s apart, and the
    switch tuning is waves' own health dict. flash.js takes VUS and RISE through --env,
    so they are set here.
    """
    vus = 330  # flash.js VUS: users in the crowd
    rise = 60  # flash.js RISE: seconds to reach that many users
    return waves(base_url, hosts, timeout, dry_run, aliases, max_aliases, grace,
                 interval, monitor_db, switch_behavior,
                 rep=rep, base_dir=base_dir,
                 crowd="flash", crowd_env=f" --env VUS={vus} --env RISE={rise}s")


EXPERIMENTS = {
    "smoke": smoke,
    "benign": benign,
    "flash": flash,
    "ramp": ramp,
    "blended": blended,
    "blended_flash": blended_flash,
    "waves": waves,
    "waves_flash": waves_flash,
    # Add the next experiment here: def ramp(...): ... then "ramp": ramp.
}
EXPERIMENT_HOSTS.update({
    "smoke": ("sb", "olds"),
    "benign": ("olds",),
    "flash": ("olds",),
    "ramp": ("olds",),
    "blended": ("sb", "olds"),
    "blended_flash": ("sb", "olds"),
    "waves": ("sb", "olds"),
    "waves_flash": ("sb", "olds"),
})


def main(argv=None):
    ap = argparse.ArgumentParser(description="Run experiments on the client hosts")
    ap.add_argument("--experiment", help="experiment to run, e.g. smoke")
    ap.add_argument("--list", action="store_true", help="list the available experiments")
    ap.add_argument("--base-url", default=DEFAULT_BASE_URL,
                    help="url the profile is run against (default: %(default)s)")
    ap.add_argument("--host", action="append", choices=tuple(HOSTS),
                    help="only this host (repeatable); default: the hosts this "
                         "experiment runs on")
    ap.add_argument("--timeout", type=int, default=120,
                    help="fallback seconds for a host's k6 run when the experiment "
                         "does not set its own durations (default: 120)")
    ap.add_argument("--aliases", metavar="FILE",
                    help="name of an alias file (one IP per line) that already "
                         "exists in each host's traffic folder; passed to tg.py as "
                         "--aliases and never copied")
    ap.add_argument("--max-aliases", type=int, default=0,
                    help="use at most this many aliases per host (default: 0 = all "
                         "aliases in the file that the host can bind)")
    ap.add_argument("--max-ramp-aliases", type=int, default=0,
                    help="use at most this many aliases for runs on olds")
    ap.add_argument("--max-browse-aliases", type=int, default=0,
                    help="use at most this many aliases for runs on sb")
    ap.add_argument("--dry-run", action="store_true",
                    help="pass --dry-run to update_client.py: report, copy nothing")
    ap.add_argument("--grace", type=int, default=DEFAULT_GRACE,
                    help="seconds the monitor runs before the traffic starts "
                         "(default: %(default)s)")
    ap.add_argument("--monitor-interval", type=float, default=DEFAULT_INTERVAL,
                    help="monitor.py probe interval in seconds (default: %(default)s)")
    ap.add_argument("--monitor-db", metavar="PATH",
                    help="server-side sqlite path for the monitor db "
                         "(default: ~/eg/monitor_runs/<experiment>_<timestamp>.db)")
    ap.add_argument("--switch-behavior",
                    choices=["auto", "default", "restricted", "auto_restricted"],
                    default="auto",
                    help="freeze the switch by its thresholds: default or restricted "
                         "never moves; auto (default) lets health decide; "
                         "auto_restricted is auto starting in the restricted profile")
    ap.add_argument("--nginx-configs", default="",
                    help="override a profile state's nginx file, e.g. "
                        "'restricted=nginx_restricted_gate.conf' (default: the "
                        "profiles monitor.py already knows)")
    ap.add_argument("--php-configs", default="",
                    help="same for the php pool profiles, e.g. "
                        "'restricted=php_restricted.yaml'")
    ap.add_argument("--reps", type=int, default=1,
                    help="run the experiment this many times (default: 1). With more "
                         "than one rep every rep is written under "
                         "results/<experiment>_<timestamp>/rep<N>/")
    ap.add_argument("--rep-delay", type=int, default=30,
                    help="seconds to wait between reps (default: 30)")
    args = ap.parse_args(argv)

    if (args.max_aliases < 0 or args.max_ramp_aliases < 0 or
            args.max_browse_aliases < 0):
        print("--max-aliases, --max-ramp-aliases and --max-browse-aliases must be "
            "0 (use all) or a positive number")
        return 1
    if args.grace < 0:
        print("--grace must be 0 or a positive number of seconds")
        return 1
    if args.reps < 1:
        print("--reps must be 1 or more")
        return 1
    if args.rep_delay < 0:
        print("--rep-delay must be 0 or a positive number of seconds")
        return 1
    if args.monitor_interval <= 0:
        print("--monitor-interval must be greater than 0")
        return 1
    for flag, spec in (("--nginx-configs", args.nginx_configs),
                       ("--php-configs", args.php_configs)):
        for item in spec.split(","):
            item = item.strip()
            if not item:
                continue
            state, sep, name = item.partition("=")
            if not sep or state not in ("default", "restricted", "middle") or not name:
                print(f"{flag} entries look like state=file, e.g. "
                      "restricted=nginx_restricted_gate.conf")
                return 1
    CONFIGS["nginx"] = args.nginx_configs.strip()
    CONFIGS["php"] = args.php_configs.strip()

    if args.list or not args.experiment:
        print("experiments: " + ", ".join(
            f"{name} ({', '.join(EXPERIMENT_HOSTS[name])})" for name in sorted(EXPERIMENTS)
        ))
        return 0 if args.list else 1

    if args.experiment not in EXPERIMENTS:
        print(f"unknown experiment {args.experiment!r}; available: "
            f"{', '.join(sorted(EXPERIMENTS))}")
        return 1

    experiment_hosts = EXPERIMENT_HOSTS[args.experiment]
    if args.host:
        hosts = [host for host in experiment_hosts if host in args.host]
        if not hosts:
            print(f"{args.experiment} runs on {', '.join(experiment_hosts)} only; "
                  f"--host {', '.join(args.host)} selects none of them")
            return 1
    else:
        hosts = list(experiment_hosts)

    if args.max_ramp_aliases or args.max_browse_aliases:
        limits = {
            "olds": args.max_ramp_aliases,
            "sb": args.max_browse_aliases,
        }
        if args.max_aliases:
            for host in limits:
                if limits[host] == 0:
                    limits[host] = args.max_aliases
        max_aliases = limits
    else:
        max_aliases = args.max_aliases

    print(f"experiment {args.experiment} on {', '.join(hosts)} "
          f"against {args.base_url}")
    if args.aliases:
        caps = {host: alias_limit(max_aliases, host) for host in hosts}
        print(f"aliases: {args.aliases}")
        if any(caps.values()):
            print("caps: " + ", ".join(
                f"{host} {caps[host]}" for host in hosts if caps[host]
            ))
        else:
            print("caps: all available per host")

    base_dir = os.path.join(ROOT, "results", f"{args.experiment}_{stamp()}")
    if args.reps > 1:
        print(f"{args.reps} reps, {args.rep_delay}s between them, all under "
              f"{os.path.relpath(base_dir, ROOT)}")

    codes = []
    for rep in range(1, args.reps + 1):
        if rep > 1:
            print(f"  waiting {args.rep_delay}s before rep {rep}")
            time.sleep(args.rep_delay)
        print(f"rep {rep}/{args.reps}")
        codes.append(EXPERIMENTS[args.experiment](
            base_url=args.base_url,
            hosts=hosts,
            timeout=args.timeout,
            dry_run=args.dry_run,
            aliases=args.aliases,
            max_aliases=max_aliases,
            grace=args.grace,
            interval=args.monitor_interval,
            monitor_db=args.monitor_db,
            switch_behavior=args.switch_behavior,
            rep=rep,
            base_dir=base_dir if args.reps > 1 else None,
        ))
        if codes[-1] != 0 and rep < args.reps:
            print(f"rep {rep} failed (exit {codes[-1]}): the remaining reps are not run")
            break

    if args.reps > 1:
        print("reps: " + ", ".join(
            f"rep {rep} exit {code}" for rep, code in enumerate(codes, 1)
        ))
    return codes[-1] if len(codes) == 1 else (0 if all(c == 0 for c in codes) else 1)


if __name__ == "__main__":
    sys.exit(main())
