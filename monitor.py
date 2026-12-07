# Usage: python3 monitor.py --interval 1 --duration 60 [--db monitor.db] [--ports 80,443]
# By default this uses StaticMonitor: plain monitoring only.
# Add --mode ips/switch to use SwitchMonitor, whose run() performs profile switching;
# --manager-dir tells it where the manager scripts and profile files live, and
# --nginx-configs/--php-configs pick a state's file, e.g.
# --nginx-configs restricted=nginx_restricted_gate.conf.
# HTTP access-log sampling and nginx error-log sampling are enabled by default
# if the logs exist. Disable access-log buckets with --no-http, error buckets
# with --no-errors, or change paths with --access-log/--error-log. Existing
# monitor DBs remain readable: HTTP buckets are stored in a separate http_codes
# table and missing error columns are added on upgrade. ips/switch modes write one
# row per interval into a health table (score, components, window, threshold and the
# profile state at that moment), so the score trace is queryable even when no switch
# ever happens.
import argparse
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
from collections import Counter

import psutil

# The manager scripts and profile files live in the manager/ folder next to
# monitor.py; --manager-dir points at them when they are somewhere else.
DEFAULT_MANAGER_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "manager"
)
PROFILES = {
    "default": {
        "nginx": "nginx_default.conf",
        "php": "php_default.yaml",
    },
    "restricted": {
        "nginx": "nginx_restricted.conf",
        "php": "php_restricted.yaml",
    },
    # Defined but not selected by switch_run yet.
    "middle": {
        "nginx": "nginx_middle.conf",
        "php": "php_middle.yaml",
    },
}


def resolve_profiles(nginx_configs=None, php_configs=None):
    """PROFILES with the states named in the config specs replaced by their files.

    A spec is "state=file[,state=file]"; an empty spec keeps the defaults. The states
    themselves are fixed, so only the file a state uses can change. Raises ValueError
    on a malformed spec or an unknown state.
    """
    profiles = {state: dict(files) for state, files in PROFILES.items()}
    for service, spec in (("nginx", nginx_configs), ("php", php_configs)):
        for item in (spec or "").split(","):
            item = item.strip()
            if not item:
                continue
            state, sep, name = item.partition("=")
            if not sep or state not in profiles or not name:
                raise ValueError(f"bad --{service}-configs entry {item!r}: expected "
                                 f"state=file, with state one of {', '.join(PROFILES)}")
            profiles[state][service] = name
    return profiles

DEFAULT_HEALTH_WINDOW = 10.0
DEFAULT_HEALTH_THRESHOLD = 0.45
DEFAULT_HEALTH_HYSTERESIS = 0.10
# A profile push talks to the server over ssh. Without a bound, one hung manager
# call would stall the whole sampling loop, so every manager call is capped.
MANAGER_TIMEOUT = 60


class Probe:
    # php-fpm listens on a unix socket, which no port list can name, so it is
    # matched by its file name instead.
    FPM_SOCKET_RE = re.compile(r"fpm[^\s]*\.sock")

    def __init__(self, interval=1.0, ports=(80, 443)):
        self.interval = interval
        self.ports = {int(p) for p in ports}

    def cpu_per_core(self):
        return psutil.cpu_percent(interval=self.interval, percpu=True)

    def memory(self):
        m = psutil.virtual_memory()
        return {"total": m.total, "available": m.available,
                "used": m.used, "percent": m.percent}

    def ss_output(self):
        """One `ss -tanx` snapshot, reused by sockets() and listen_queue().

        Sharing a single snapshot keeps the socket counts and the accept queue
        numbers describing the same instant. The x flag adds the unix sockets,
        which is how the php-fpm listen queue is read.
        """
        try:
            return subprocess.run(["ss", "-tanx"], capture_output=True,
                                  text=True, timeout=10).stdout
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return ""

    @staticmethod
    def _ss_fields(line):
        """Split one ss line, dropping the Netid column that -x adds.

        ss -tan prints "State Recv-Q Send-Q Local Peer", while ss -tanx prints
        "Netid State Recv-Q Send-Q Local Peer" for every line: tcp and u_str
        become the first token, so the state is no longer at fields[0]. Both
        parsers below call this so their column indexes stay correct.
        """
        fields = line.split()
        if fields and fields[0] in ("tcp", "u_str"):
            fields = fields[1:]
        return fields

    def sockets(self, out=None):
        if out is None:
            out = self.ss_output()
        counts = {}
        for line in out.splitlines():
            fields = self._ss_fields(line)
            if len(fields) < 5:
                continue
            local = fields[3]
            port = local.rsplit(":", 1)[-1].strip("[]")
            if port.isdigit() and int(port) in self.ports:
                counts[fields[0]] = counts.get(fields[0], 0) + 1
        return counts

    def listen_queue(self, out=None):
        """The kernel accept queue on the watched ports and on php-fpm.

        On a LISTEN line ss prints "Recv-Q Send-Q Local Peer" after the state
        (and after the Netid token that -x adds, which _ss_fields removes), where
        Recv-Q is the number of established connections waiting for the server
        to accept() them and Send-Q is the backlog that bounds that queue. For
        every other state Recv-Q is a byte count, not a connection count, so
        those lines are deliberately ignored.

        php-fpm is a unix socket, so its Local column is a path rather than an
        address:port, and it is included when that path looks like a php-fpm
        socket. It matters because nginx can be accepting happily while every
        php worker is busy, and the queue in front of php-fpm is where that shows
        up first.

        The ratio is per listening socket (Recv-Q / backlog) and the reported
        value is the worst socket, so a full queue on one socket is not diluted
        by an idle queue on another. A backlog of 0 means ss did not report one;
        the ratio for that socket is then 0 and backlog_known is False so the
        number is never read as a real saturation.
        """
        if out is None:
            out = self.ss_output()
        queued_by_socket = {}
        backlog_by_socket = {}
        ratios = []
        backlog_known = True
        for line in out.splitlines():
            fields = self._ss_fields(line)
            if len(fields) < 4 or fields[0] != "LISTEN":
                continue
            queued, backlog, name = fields[1], fields[2], fields[3]
            if ":" in name:
                name = name.rsplit(":", 1)[-1].strip("[]")
            if name.isdigit():
                if int(name) not in self.ports:
                    continue
                name = int(name)
            elif not self.FPM_SOCKET_RE.search(name):
                continue
            try:
                queued = int(queued)
                backlog = int(backlog)
            except ValueError:
                continue
            queued_by_socket[name] = queued_by_socket.get(name, 0) + queued
            backlog_by_socket[name] = backlog_by_socket.get(name, 0) + backlog
            if backlog <= 0:
                backlog_known = False
                ratios.append(0.0)
            else:
                ratios.append(min(1.0, queued / backlog))
        return {
            "queued": sum(queued_by_socket.values()),
            "backlog": sum(backlog_by_socket.values()),
            "ratio": max(ratios) if ratios else 0.0,
            "queued_by_socket": queued_by_socket,
            "backlog_by_socket": backlog_by_socket,
            "backlog_known": backlog_known,
        }

    def connections(self, counts=None):
        # Pass the counts from sockets() when available: calling sockets() again
        # here would run a second `ss` and give numbers from a different instant.
        if counts is None:
            counts = self.sockets()
        return {"established": counts.get("ESTAB", 0),
                "half_open": counts.get("SYN-RECV", 0),
                "time_wait": counts.get("TIME-WAIT", 0)}


STATUS_RE = re.compile(r'" (\d{3}) (\d+)(?: (\d+(?:\.\d+)?))?')
SEVERITY_RE = re.compile(
    r"^\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2} \[(error|warn|alert|crit|notice|info)\]"
)
ERROR_SEVERITIES = {"error", "warn", "alert", "crit"}

ERROR_CLASSIFIERS = [
    (re.compile(r"limiting connections", re.I), "limit_conn"),
    (re.compile(r"limiting requests", re.I), "limit_req"),
    (re.compile(r"connect\(\) to .* failed \(11: Resource temporarily unavailable\) while connecting to upstream", re.I),
     "upstream_connect_unavailable"),
    (re.compile(r"connect\(\) to .* failed \(111: Connection refused\) while connecting to upstream", re.I),
     "upstream_connect_refused"),
    (re.compile(r"connect\(\) to .* failed \(110: Connection timed out\) while connecting to upstream", re.I),
     "upstream_connect_timeout"),
    (re.compile(r"connect\(\) to .* timed out while connecting to upstream", re.I),
     "upstream_connect_timeout"),
    (re.compile(r"upstream timed out", re.I), "upstream_timeout"),
    (re.compile(r"upstream prematurely closed connection", re.I), "upstream_closed"),
    (re.compile(r"error while reading response header from upstream", re.I), "upstream_header_error"),
    (re.compile(r"upstream connect error or disconnect/reset before headers", re.I), "upstream_connect_error"),
    (re.compile(r"accept\(\) failed", re.I), "accept_failed"),
    (re.compile(r"connection refused", re.I), "connection_refused"),
    (re.compile(r"connection reset by peer", re.I), "connection_reset"),
    (re.compile(r"FastCGI sent in stderr", re.I), "fastcgi_stderr"),
    (re.compile(r"exceeded limit", re.I), "limit_exceeded"),
    (re.compile(r"worker_connections", re.I), "worker_connections"),
    (re.compile(r"ssl", re.I), "ssl_error"),
]


def status_bucket(status):
    if 200 <= status <= 299 or status == 302:
        return "success"
    if status in (408, 499, 504):
        return "timeout"
    if 500 <= status <= 599:
        return "server_error"
    if 400 <= status <= 499:
        return "client_error"
    return "other"


def read_complete_log_lines(path, offset, size):
    with open(path, "rb") as f:
        f.seek(offset)
        chunk = f.read(size - offset)
    end = chunk.rfind(b"\n") + 1
    return chunk[:end].decode("utf-8", errors="replace").splitlines(), offset + end


class ErrorLogProbe:
    def __init__(self, paths, error_filter=None):
        self.paths = [p.strip() for p in paths.split(",") if p.strip()]
        self.error_filter = re.compile(error_filter) if error_filter else None
        self.state = {}
        self.missing = set()
        for path in self.paths:
            try:
                st = os.stat(path)
                self.state[path] = (st.st_ino, st.st_size)
            except OSError:
                self.missing.add(path)
                print(f"WARNING: error log not readable: {path}", file=sys.stderr)

    def sample(self):
        counts = Counter()
        total = 0

        for path in self.paths:
            try:
                st = os.stat(path)
            except OSError:
                if path not in self.missing:
                    self.missing.add(path)
                    print(f"WARNING: error log not readable: {path}", file=sys.stderr)
                continue

            last_inode, last_offset = self.state.get(path, (None, 0))
            if last_inode is None or last_inode != st.st_ino or st.st_size < last_offset:
                offset = 0
            else:
                offset = last_offset
            if offset == st.st_size:
                self.state[path] = (st.st_ino, offset)
                continue

            try:
                lines, next_offset = read_complete_log_lines(path, offset, st.st_size)
            except OSError as exc:
                print(f"WARNING: failed to read error log {path}: {exc}", file=sys.stderr)
                continue
            self.state[path] = (st.st_ino, next_offset)

            for line in lines:
                if self.error_filter and not self.error_filter.search(line):
                    continue
                severity = SEVERITY_RE.search(line)
                if not severity:
                    continue
                if severity.group(1).lower() not in ERROR_SEVERITIES:
                    continue

                total += 1
                for pattern, key in ERROR_CLASSIFIERS:
                    if pattern.search(line):
                        counts[key] += 1
                        break
                else:
                    counts["other"] += 1

        return {"total": total, "counts": dict(counts)}


class HttpLogProbe:
    def __init__(self, paths, access_filter=None):
        self.paths = [p.strip() for p in paths.split(",") if p.strip()]
        self.access_filter = re.compile(access_filter) if access_filter else None
        self.state = {}
        self.missing = set()
        for path in self.paths:
            try:
                st = os.stat(path)
                self.state[path] = (st.st_ino, st.st_size)
            except OSError:
                self.missing.add(path)
                print(f"WARNING: access log not readable: {path}", file=sys.stderr)

    def sample(self):
        buckets = Counter()
        codes = Counter()
        request_times = []

        for path in self.paths:
            try:
                st = os.stat(path)
            except OSError:
                if path not in self.missing:
                    self.missing.add(path)
                    print(f"WARNING: access log not readable: {path}", file=sys.stderr)
                continue

            last_inode, last_offset = self.state.get(path, (None, 0))
            if last_inode is None or last_inode != st.st_ino or st.st_size < last_offset:
                offset = 0
            else:
                offset = last_offset
            if offset == st.st_size:
                self.state[path] = (st.st_ino, offset)
                continue

            try:
                lines, next_offset = read_complete_log_lines(path, offset, st.st_size)
            except OSError as exc:
                print(f"WARNING: failed to read access log {path}: {exc}", file=sys.stderr)
                continue
            self.state[path] = (st.st_ino, next_offset)

            for line in lines:
                if self.access_filter and not self.access_filter.search(line):
                    continue
                m = STATUS_RE.search(line)
                if not m:
                    continue
                status = int(m.group(1))
                buckets[status_bucket(status)] += 1
                codes[status] += 1
                if m.group(3):
                    request_times.append(float(m.group(3)))

        return {
            "total": sum(buckets.values()),
            "success": buckets.get("success", 0),
            "server_error": buckets.get("server_error", 0),
            "timeout": buckets.get("timeout", 0),
            "client_error": buckets.get("client_error", 0),
            "other": buckets.get("other", 0),
            "codes": dict(codes),
            "request_time_count": len(request_times),
            "request_time_avg": (sum(request_times) / len(request_times)) if request_times else 0.0,
            "request_time_max": max(request_times) if request_times else 0.0,
        }


class Health:
    """Turns a Monitor.snapshot() into an overload score in [0, 1]
    (0 = idle/healthy, 1 = saturated/failing).

    Components (each normalised to [0, 1]):
      cpu        -- median of the per-core CPU utilisation in the window. Each
                   core is averaged over the window's samples first, then the
                   cores are medians so a single busy core does not move the score.
      http_error -- share of requests that failed server-side or timed
                    out (5xx plus 408/499/504 from status_bucket), with the
                    requests nginx throttled removed: nginx writes one error-log
                    line per rejected request ("limiting requests" / "limiting
                    connections"), so those 503s are counted as throttle, not as
                    an error.
      throttle   -- share of requests nginx shed with limit_req/limit_conn in the
                    window. Kept separate from http_error so deliberate shedding
                    does not look like a server failure.
      accept_pressure -- share of incoming connections nginx could not take: the
                    "worker_connections are not enough" / "accept() failed" error
                    lines counted against the connections nginx did serve in the
                    same window. Replaces half_open, which stays near zero when the
                    listen backlog is large because nginx accepts the connections
                    instead of leaving them half-open.
      half_open  -- average SYN-RECV sockets on the watched ports divided
                    by half_open_cap; catches connection floods that never
                    reach HTTP. The default 511 is the nginx.org default
                    listen backlog on Linux. Weighted 0 by default: with a
                    large backlog nginx accepts the connections instead of
                    leaving them half-open, so it stays near zero.
      accept_queue -- the kernel accept queue on the watched ports and on
                    php-fpm, read from `ss` LISTEN lines only: Recv-Q is the number
                    of established connections waiting for the server to accept()
                    them and Send-Q is the backlog that bounds that queue, so the
                    component is queued/backlog per listening socket, worst socket
                    in the window averaged over the window's samples. 1.0 means the
                    queue is exactly full. php-fpm listens on a unix socket, so it
                    is matched by its file name rather than a port: a queue in
                    front of a busy php pool counts even when nginx's own queue is
                    empty. Only LISTEN lines are used: for any other state Recv-Q
                    is a byte count, not a connection count. Weighted 0 by default,
                    recorded for observation only, and it complements rather than
                    replaces accept_pressure: nginx can still be saturated while the
                    queue is empty, because it may be accepting connections and
                    closing them instead of refusing to accept.
      latency    -- average request_time relative to this server's own
                    baseline: 1 - baseline / current. 0 at baseline, 0.5 at
                    2x, 0.9 at 10x. The baseline is the median of the first
                    latency_baseline_samples windows that had requests, so no
                    application-specific latency target is needed. It is 0
                    until the baseline exists. Its weight defaults to 0 (off);
                    pass weights including "latency" to blend it in.
    A window with no requests contributes an error rate of 0.

    aggregator(components, weights) -> float picks how the components are
    combined; it defaults to a weighted mean. weights defaults to
    {"cpu": 0.25, "http_error": 0.25, "throttle": 0.25, "accept_pressure": 0.25,
     "half_open": 0.0, "accept_queue": 0.0}.
    half_open is weighted 0 because with a large listen backlog nginx accepts the
    connections rather than leaving them in SYN-RECV, so the component stays near
    zero even when the server is saturated; accept_pressure carries that signal.
    accept_queue is weighted 0 until its raw trace is checked against a run.
    """

    def __init__(self, aggregator=None, weights=None, half_open_cap=511,
                 latency_baseline_samples=6):
        if weights is None:
            weights = {"cpu": 0.25, "http_error": 0.25, "throttle": 0.25,
                       "accept_pressure": 0.25, "half_open": 0.0,
                       "accept_queue": 0.0}
        if aggregator is None:
            aggregator = self.weighted_mean
        self.aggregator = aggregator
        self.weights = dict(weights)
        self.half_open_cap = half_open_cap
        self.latency_baseline_samples = latency_baseline_samples
        self.latency_baseline = None
        self.latency_seen = []

    def latency_component(self, http):
        current = http.get("request_time_avg", 0.0) if http.get("request_time_count", 0) else 0.0
        if current <= 0:
            return 0.0
        if self.latency_baseline is None:
            self.latency_seen.append(current)
            if len(self.latency_seen) >= self.latency_baseline_samples:
                self.latency_baseline = sorted(self.latency_seen)[len(self.latency_seen) // 2]
            return 0.0
        return 1.0 - self.latency_baseline / current

    def weighted_mean(self, components, weights):
        total = sum(weights.get(k, 0.0) for k in components)
        if total <= 0:
            return 0.0
        return sum(v * weights.get(k, 0.0) for k, v in components.items()) / total

    def evaluate(self, snapshot):
        def clamp(x):
            return max(0.0, min(1.0, float(x)))

        http = snapshot.get("http", {})
        cpu = snapshot.get("cpu", {})
        components = {
            # Median across cores, not the mean: one core that is busy for reasons
            # unrelated to the traffic does not pull the cpu component up.
            "cpu": clamp(cpu.get("median_percent", cpu.get("avg_percent", 0.0)) / 100.0),
            # server_error_rate already excludes the requests nginx throttled,
            # which are reported separately as the throttle component.
            "http_error": clamp(http.get("server_error_rate", 0.0) + http.get("timeout_rate", 0.0)),
            "throttle": clamp(http.get("throttle_rate", 0.0)),
            "accept_pressure": clamp(http.get("accept_pressure", 0.0)),
            "half_open": clamp(snapshot.get("connections", {}).get("half_open_avg", 0.0) / self.half_open_cap),
            "accept_queue": clamp(snapshot.get("queue", {}).get("ratio_avg", 0.0)),
            "latency": clamp(self.latency_component(http)),
        }
        return {
            "score": clamp(self.aggregator(components, self.weights)),
            "components": components,
            "weights": dict(self.weights),
        }


def manager_host():
    return os.environ.get("MANAGER_HOST", "localhost")


class Monitor:
    """Base class shared by StaticMonitor and SwitchMonitor."""

    def __init__(self, interval, duration, db="monitor.db", ports=(80, 443),
                 access_log="/var/log/nginx/access.log", enable_http=True,
                 access_filter=None, error_log="/var/log/nginx/error.log",
                 enable_errors=True, error_filter=None):
        self.interval = interval
        self.duration = duration
        self.running = True
        self.conn = sqlite3.connect(db)
        self.conn.execute("CREATE TABLE IF NOT EXISTS samples ("
                          "ts REAL, cpu TEXT, mem TEXT, sockets TEXT, connections TEXT, "
                          "queue TEXT DEFAULT '{}')")
        # Older dbs have no queue column; add it on upgrade so the accept queue
        # trace is available for runs taken before it was recorded.
        try:
            self.conn.execute("ALTER TABLE samples ADD COLUMN queue TEXT DEFAULT '{}'")
        except sqlite3.Error:
            pass
        self.conn.execute("CREATE TABLE IF NOT EXISTS http_codes ("
                          "ts REAL, interval REAL, total INTEGER, success INTEGER, "
                          "server_error INTEGER, timeout INTEGER, client_error INTEGER, "
                          "other INTEGER, codes TEXT, request_time_count INTEGER, "
                          "request_time_avg REAL, request_time_max REAL, "
                          "error_count INTEGER DEFAULT 0, error_json TEXT DEFAULT '{}')")
        for column, sql in (
            ("error_count", "INTEGER DEFAULT 0"),
            ("error_json", "TEXT DEFAULT '{}'"),
        ):
            try:
                self.conn.execute(f"ALTER TABLE http_codes ADD COLUMN {column} {sql}")
            except sqlite3.Error:
                pass
        self.conn.execute("CREATE TABLE IF NOT EXISTS switches ("
                          "ts REAL, stamp TEXT, score REAL, from_state TEXT, to_state TEXT, "
                          "ok INTEGER, window REAL, threshold REAL, hysteresis REAL, "
                          "components TEXT)")
        # One row per health evaluation (every interval) so the score trace can be
        # plotted, not just the moments where a switch happened.
        self.conn.execute("CREATE TABLE IF NOT EXISTS health ("
                          "ts REAL, stamp TEXT, score REAL, cpu REAL, http_error REAL, "
                          "throttle REAL, accept_pressure REAL, half_open REAL, "
                          "accept_queue REAL, latency REAL, window REAL, threshold REAL, "
                          "state TEXT, window_requests INTEGER, sample_count INTEGER)")
        # Older dbs have no throttle/accept_pressure/accept_queue column; add them
        # on upgrade so the score trace stays queryable for runs taken before these
        # components existed.
        for column in ("throttle", "accept_pressure", "accept_queue"):
            try:
                self.conn.execute(f"ALTER TABLE health ADD COLUMN {column} REAL DEFAULT 0")
            except sqlite3.Error:
                pass
        self.probe = Probe(interval, ports)
        self.http_probe = HttpLogProbe(access_log, access_filter) if enable_http else None
        self.error_probe = ErrorLogProbe(error_log, error_filter) if enable_errors else None
        self.health = Health()
        signal.signal(signal.SIGINT, self._stop)
        signal.signal(signal.SIGTERM, self._stop)

    def _stop(self, signum, frame):
        print(f"signal {signum} received, finishing cleanly...", flush=True)
        self.running = False

    def _collect_sample(self):
        t0 = time.time()
        ss_out = self.probe.ss_output()
        socket_counts = self.probe.sockets(ss_out)
        queue = self.probe.listen_queue(ss_out)
        row = (t0, json.dumps(self.probe.cpu_per_core()),
               json.dumps(self.probe.memory()),
               json.dumps(socket_counts),
               json.dumps(self.probe.connections(socket_counts)),
               json.dumps(queue))
        self.conn.execute(
            "INSERT INTO samples (ts, cpu, mem, sockets, connections, queue) "
            "VALUES (?,?,?,?,?,?)", row)

        if self.http_probe or self.error_probe:
            http = self.http_probe.sample() if self.http_probe else {
                "total": 0,
                "success": 0,
                "server_error": 0,
                "timeout": 0,
                "client_error": 0,
                "other": 0,
                "codes": {},
                "request_time_count": 0,
                "request_time_avg": 0.0,
                "request_time_max": 0.0,
            }
            error = self.error_probe.sample() if self.error_probe else {
                "total": 0,
                "counts": {},
            }
            self.conn.execute(
                "INSERT INTO http_codes "
                "(ts, interval, total, success, server_error, timeout, client_error, "
                "other, codes, request_time_count, request_time_avg, request_time_max, "
                "error_count, error_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    t0,
                    self.interval,
                    http["total"],
                    http["success"],
                    http["server_error"],
                    http["timeout"],
                    http["client_error"],
                    http["other"],
                    json.dumps(http["codes"]),
                    http["request_time_count"],
                    http["request_time_avg"],
                    http["request_time_max"],
                    error["total"],
                    json.dumps(error["counts"]),
                )
            )

        self.conn.commit()

    def _finish(self, label):
        self.conn.commit()
        n = self.conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
        print(f"{label} stopped after {n} samples", flush=True)
        self.conn.close()

    def _record_switch(self, score, from_state, to_state, ok, window, threshold, hysteresis, components):
        ts = time.time()
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
        self.conn.execute(
            """INSERT INTO switches
               (ts, stamp, score, from_state, to_state, ok, window, threshold, hysteresis, components)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                ts,
                stamp,
                float(score),
                str(from_state),
                str(to_state),
                1 if ok else 0,
                float(window),
                float(threshold),
                float(hysteresis),
                json.dumps(components or {}),
            ),
        )
        self.conn.commit()
        return ts, stamp

    def _record_health(self, health, snapshot, window, threshold, state):
        """Store every health evaluation in the health table.

        One row per interval: the score, each component that produced it, the
        window/threshold that judged it, and the profile state the server was in
        at that moment. switch_run calls this on every sample, so the score trace
        is in the db even when no switch happens.
        """
        ts = time.time()
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
        components = health.get("components", {})
        self.conn.execute(
            """INSERT INTO health
               (ts, stamp, score, cpu, http_error, throttle, accept_pressure, half_open,
                accept_queue, latency, window, threshold, state, window_requests, sample_count)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                ts,
                stamp,
                float(health.get("score", 0.0)),
                float(components.get("cpu", 0.0)),
                float(components.get("http_error", 0.0)),
                float(components.get("throttle", 0.0)),
                float(components.get("accept_pressure", 0.0)),
                float(components.get("half_open", 0.0)),
                float(components.get("accept_queue", 0.0)),
                float(components.get("latency", 0.0)),
                float(window),
                float(threshold),
                str(state),
                int(snapshot.get("http", {}).get("total_requests", 0)),
                int(snapshot.get("sample_count", 0)),
            ),
        )
        self.conn.commit()
        return ts, stamp

    def snapshot(self, window_size=None):
        now = time.time()
        if window_size is None or window_size <= 0:
            window_size = self.interval
        start = now - window_size

        sample_rows = self.conn.execute(
            "SELECT ts, cpu, mem, sockets, connections, queue FROM samples WHERE ts >= ? ORDER BY ts",
            (start,)
        ).fetchall()
        http_rows = self.conn.execute(
            "SELECT ts, interval, total, success, server_error, timeout, client_error, "
            "other, codes, request_time_count, request_time_avg, request_time_max, "
            "error_count, error_json FROM http_codes WHERE ts >= ? ORDER BY ts",
            (start,)
        ).fetchall()

        def json_value(value, default):
            try:
                return json.loads(value)
            except (TypeError, ValueError):
                return default

        def avg(values):
            return sum(values) / len(values) if values else 0.0

        def median(values):
            if not values:
                return 0.0
            ordered = sorted(values)
            n = len(ordered)
            if n % 2:
                return ordered[n // 2]
            return (ordered[n // 2 - 1] + ordered[n // 2]) / 2.0

        def max_val(values):
            return max(values) if values else 0.0

        cpu_samples = [json_value(row[1], []) for row in sample_rows]
        mem_samples = [json_value(row[2], {}) for row in sample_rows]
        socket_samples = [json_value(row[3], {}) for row in sample_rows]
        connection_samples = [json_value(row[4], {}) for row in sample_rows]
        queue_samples = [json_value(row[5], {}) for row in sample_rows]

        socket_totals = Counter()
        socket_max = Counter()
        for counts in socket_samples:
            for state, count in counts.items():
                socket_totals[state] += count
                socket_max[state] = max(socket_max[state], count)

        connection_totals = Counter()
        connection_max = Counter()
        for counts in connection_samples:
            for state, count in counts.items():
                connection_totals[state] += count
                connection_max[state] = max(connection_max[state], count)

        total_requests = 0
        http_totals = Counter()
        status_codes = Counter()
        error_counts = Counter()
        request_count = 0
        request_time_weighted = 0.0
        request_time_max = 0.0

        for row in http_rows:
            total_requests += row[2] or 0
            http_totals["success"] += row[3] or 0
            http_totals["server_error"] += row[4] or 0
            http_totals["timeout"] += row[5] or 0
            http_totals["client_error"] += row[6] or 0
            http_totals["other"] += row[7] or 0
            status_codes.update(json_value(row[8], {}))
            error_counts.update(json_value(row[13], {}))

            count = row[9] or 0
            request_count += count
            request_time_weighted += (row[10] or 0.0) * count
            request_time_max = max(request_time_max, row[11] or 0.0)

        # nginx writes one error-log line per request it sheds with limit_req or
        # limit_conn, so those 503s can be taken out of the server-error count and
        # reported as their own throttle signal.
        throttled = error_counts.get("limit_req", 0) + error_counts.get("limit_conn", 0)

        # nginx logs "worker_connections are not enough" / "accept() failed" when it
        # has no free worker slot for an incoming connection. Those attempts never
        # become an access-log line, so the only honest normalisation is against the
        # connections nginx did manage to serve in the same window.
        accept_events = error_counts.get("worker_connections", 0) + error_counts.get("accept_failed", 0)
        accept_pressure = accept_events / (accept_events + total_requests) if (accept_events + total_requests) else 0.0

        return {
            "window_size": window_size,
            "window_start": start,
            "window_end": now,
            "sample_count": len(sample_rows),
            "http_sample_count": len(http_rows),
            "cpu": {
                "samples": cpu_samples,
                "per_core_avg": [avg(core) for core in zip(*cpu_samples)] if cpu_samples else [],
                "avg_percent": avg([avg(core) for core in cpu_samples if core]),
                # Median of the per-core averages: the health score uses this so one
                # permanently busy core cannot skew the cpu component.
                "median_percent": median([avg(core) for core in zip(*cpu_samples) if core]),
                "max_percent": max_val([max(core) for core in cpu_samples if core]),
            },
            "memory": {
                "samples": mem_samples,
                "total_avg": avg([m.get("total", 0) for m in mem_samples]),
                "available_avg": avg([m.get("available", 0) for m in mem_samples]),
                "available_min": min([m.get("available", 0) for m in mem_samples]) if mem_samples else 0,
                "used_avg": avg([m.get("used", 0) for m in mem_samples]),
                "percent_avg": avg([m.get("percent", 0) for m in mem_samples]),
                "percent_max": max_val([m.get("percent", 0) for m in mem_samples]),
            },
            "sockets": {
                "samples": socket_samples,
                "total": dict(socket_totals),
                "max": dict(socket_max),
            },
            "connections": {
                "samples": connection_samples,
                "total": dict(connection_totals),
                "max": dict(connection_max),
                "established_avg": avg([c.get("established", 0) for c in connection_samples]),
                "half_open_avg": avg([c.get("half_open", 0) for c in connection_samples]),
                "time_wait_avg": avg([c.get("time_wait", 0) for c in connection_samples]),
                "established_max": max_val([c.get("established", 0) for c in connection_samples]),
                "half_open_max": max_val([c.get("half_open", 0) for c in connection_samples]),
                "time_wait_max": max_val([c.get("time_wait", 0) for c in connection_samples]),
            },
            "queue": {
                "samples": queue_samples,
                # ratio is per listening socket (queued / its backlog), worst
                # socket in the sample; avg and max are over the window's samples.
                "ratio_avg": avg([q.get("ratio", 0.0) for q in queue_samples]),
                "ratio_max": max_val([q.get("ratio", 0.0) for q in queue_samples]),
                "queued_avg": avg([q.get("queued", 0) for q in queue_samples]),
                "queued_max": max_val([q.get("queued", 0) for q in queue_samples]),
                "backlog_avg": avg([q.get("backlog", 0) for q in queue_samples]),
                "backlog_known": all(q.get("backlog_known", False) for q in queue_samples)
                                 if queue_samples else False,
            },
            "http": {
                "total_requests": total_requests,
                "success": http_totals["success"],
                "server_error": http_totals["server_error"],
                "timeout": http_totals["timeout"],
                "client_error": http_totals["client_error"],
                "other": http_totals["other"],
                "success_rate": http_totals["success"] / total_requests if total_requests else 0.0,
                "throttled": throttled,
                "throttle_rate": throttled / total_requests if total_requests else 0.0,
                "accept_events": accept_events,
                "accept_pressure": accept_pressure,
                "server_error_rate": (max(0.0, http_totals["server_error"] - throttled)
                                      / total_requests) if total_requests else 0.0,
                "timeout_rate": http_totals["timeout"] / total_requests if total_requests else 0.0,
                "client_error_rate": http_totals["client_error"] / total_requests if total_requests else 0.0,
                "other_rate": http_totals["other"] / total_requests if total_requests else 0.0,
                "codes": dict(status_codes),
                "request_time_count": request_count,
                "request_time_avg": request_time_weighted / request_count if request_count else 0.0,
                "request_time_max": request_time_max,
            },
            "errors": {
                "total": sum(error_counts.values()),
                "counts": dict(error_counts),
            },
        }


class StaticMonitor(Monitor):
    """Plain monitoring: samples health metrics into sqlite without switching profiles."""

    def run(self):
        end = time.time() + self.duration
        while self.running and time.time() < end:
            t0 = time.time()
            self._collect_sample()
            time.sleep(max(0, self.interval - (time.time() - t0)))
        self._finish("monitor")


class SwitchMonitor(Monitor):
    """IPS/profile-switching monitor: run() calls switch_run()."""

    def __init__(self, interval, duration, db="monitor.db", ports=(80, 443),
                 access_log="/var/log/nginx/access.log", enable_http=True,
                 access_filter=None, error_log="/var/log/nginx/error.log",
                 enable_errors=True, error_filter=None,
                 manager_dir=DEFAULT_MANAGER_DIR,
                 health_window=DEFAULT_HEALTH_WINDOW,
                 health_threshold=DEFAULT_HEALTH_THRESHOLD,
                 health_hysteresis=DEFAULT_HEALTH_HYSTERESIS,
                 health_weights=None, exit_samples=1, restart_php=False,
                 initial_state="default", profiles=None):
        super().__init__(
            interval,
            duration,
            db,
            ports,
            access_log=access_log,
            enable_http=enable_http,
            access_filter=access_filter,
            error_log=error_log,
            enable_errors=enable_errors,
            error_filter=error_filter,
        )
        self.manager_dir = manager_dir
        # The state -> file map, PROFILES by default and the --nginx-configs /
        # --php-configs overrides applied by resolve_profiles.
        self.profiles = profiles or {state: dict(files) for state, files in PROFILES.items()}
        # php_manager.py push uses a graceful reload by default; restart_php=True
        # makes it a full stop/start so pm.max_children changes really apply.
        self.restart_php = bool(restart_php)
        self.health_window = health_window
        self.health_threshold = health_threshold
        self.health_hysteresis = health_hysteresis
        # Leave restricted only after this many consecutive samples below
        # threshold - hysteresis (a debounce counted in samples, like an
        # alerting "for" clause). 1 = leave on the first low sample.
        self.exit_samples = max(1, int(exit_samples))
        self.health = Health(weights=health_weights)
        self.profile_state = "default"
        # "restricted" starts the run in the restricted profile (a misconfigured
        # start), applied by reload after the default restart so the php pool stays
        # the default one.
        self.initial_state = initial_state

    def _apply_profile(self, state, restart_php=False, restart_nginx=False):
        if state not in self.profiles:
            print(f"WARNING: unknown profile state: {state}", file=sys.stderr)
            return False

        ok = True
        for service, yaml_name in self.profiles[state].items():
            script = os.path.join(self.manager_dir, f"{service}_manager.py")
            yaml_path = yaml_name if os.path.isabs(yaml_name) else os.path.join(
                self.manager_dir, yaml_name)
            if not os.path.isfile(script):
                print(f"WARNING: manager script missing: {script}", file=sys.stderr)
                ok = False
                continue
            if not os.path.isfile(yaml_path):
                print(f"WARNING: profile file missing: {yaml_path}", file=sys.stderr)
                ok = False
                continue

            host = manager_host()
            args = [sys.executable, script, "push", "--yaml", yaml_path,
                    "--host", host]
            if service == "php" and (self.restart_php or restart_php):
                args.append("--restart")
            if service == "nginx" and restart_nginx:
                args.append("--restart")
            rc, out, err = self._run_manager(args)
            if out.strip():
                print(out.strip())
            if err.strip():
                print(err.strip(), file=sys.stderr)
            if rc != 0:
                print(f"WARNING: failed to apply {service} profile '{state}'", file=sys.stderr)
                ok = False
                continue

            if service == "nginx":
                rc, out, err = self._run_manager(
                    [sys.executable, script, "enable-log-format", "--host", host]
                )
                if out.strip():
                    print(out.strip())
                if err.strip():
                    print(err.strip(), file=sys.stderr)
                if rc != 0:
                    print(f"WARNING: failed to enable nginx request_time log format", file=sys.stderr)
                    ok = False

        return ok

    def _run_manager(self, args):
        """Run a manager script with a hard time limit.

        Returns (returncode, stdout, stderr). A timeout is reported as returncode
        124 so the caller treats it as a failed profile application instead of
        waiting forever; the monitor keeps sampling either way.
        """
        try:
            result = subprocess.run(args, capture_output=True, text=True,
                                    timeout=MANAGER_TIMEOUT)
        except subprocess.TimeoutExpired:
            return 124, "", f"timed out after {MANAGER_TIMEOUT}s: {' '.join(args)}"
        except Exception as exc:
            return 1, "", f"{type(exc).__name__}: {exc}"
        return result.returncode, result.stdout, result.stderr

    def run(self):
        return self.switch_run()

    def switch_run(self, window_size=None, threshold=None, hysteresis=None):
        """Monitor samples and switch nginx/php profiles when health crosses threshold."""
        if window_size is None:
            window_size = self.health_window
        if threshold is None:
            threshold = self.health_threshold
        if hysteresis is None:
            hysteresis = self.health_hysteresis

        if window_size <= 0:
            window_size = self.interval
        if hysteresis < 0:
            hysteresis = 0.0
        threshold = max(0.0, min(1.0, threshold))

        # php is restarted so listen.backlog takes effect; nginx is only reloaded:
        # every nginx setting applies on reload, and a restart fails on egs (PID 1
        # does not reap the old master, so the init script's stop never completes
        # and nginx is left down).
        initial_ok = self._apply_profile(self.profile_state, restart_php=True)
        initial_ts, initial_stamp = self._record_switch(
            0.0,
            "default",
            self.profile_state,
            initial_ok,
            window_size,
            threshold,
            hysteresis,
            {},
        )
        print(f"{initial_stamp} switch_run started; initial profile state: {self.profile_state}", flush=True)
        if initial_ok:
            print(f"{initial_stamp} initial {self.profile_state} profiles applied", flush=True)
        else:
            print(f"{initial_stamp} initial {self.profile_state} profile application failed", flush=True)
        if self.initial_state == "restricted":
            ok = self._apply_profile("restricted")
            _, stamp = self._record_switch(0.0, "default", "restricted", ok, window_size,
                                           threshold, hysteresis, {})
            print(f"{stamp} initial state restricted {'applied' if ok else 'failed'}", flush=True)
            if ok:
                self.profile_state = "restricted"

        end = time.time() + self.duration
        low_streak = 0
        while self.running and time.time() < end:
            t0 = time.time()
            self._collect_sample()

            snapshot = self.snapshot(window_size=window_size)
            health = self.health.evaluate(snapshot)
            score = health["score"]
            self._record_health(health, snapshot, window_size, threshold,
                                self.profile_state)

            if self.profile_state == "default":
                low_streak = 0
                target = "restricted" if score >= threshold else "default"
            else:
                low_streak = low_streak + 1 if score < threshold - hysteresis else 0
                target = "default" if low_streak >= self.exit_samples else "restricted"

            if target != self.profile_state:
                ok = self._apply_profile(target)
                ts, stamp = self._record_switch(
                    score,
                    self.profile_state,
                    target,
                    ok,
                    window_size,
                    threshold,
                    hysteresis,
                    health.get("components", {}),
                )
                print(f"{stamp} health score {score:.3f}; switching from {self.profile_state} to {target}", flush=True)
                if ok:
                    self.profile_state = target
                else:
                    print(f"{stamp} health score {score:.3f}; profile switch to {target} failed", flush=True)

            time.sleep(max(0, self.interval - (time.time() - t0)))

        self._finish("switch_run")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Probe cpu/mem/sockets and log to sqlite.")
    p.add_argument("--interval", type=float, default=1.0, help="probe interval seconds")
    p.add_argument("--duration", type=float, default=60, help="max seconds to run")
    p.add_argument("--db", default="monitor.db", help="sqlite db path")
    p.add_argument("--ports", default="80,443", help="ports to count sockets on")
    p.add_argument("--mode", choices=["run", "ips", "switch"], default="run",
                   help="run uses StaticMonitor; ips/switch use SwitchMonitor.run")
    p.add_argument("--manager-dir", default=DEFAULT_MANAGER_DIR,
                   help="folder holding the manager scripts and profile files "
                        "(default: the manager/ folder next to monitor.py)")
    p.add_argument("--nginx-configs", default=None,
                   help="override a state's nginx file, e.g. "
                       "'restricted=nginx_restricted_gate.conf' (default: PROFILES)")
    p.add_argument("--php-configs", default=None,
                   help="same for the php pool profiles, e.g. 'restricted=php_restricted.yaml'")
    p.add_argument("--health-window", type=float, default=DEFAULT_HEALTH_WINDOW,
                   help="window size for SwitchMonitor.switch_run health snapshots")
    p.add_argument("--health-threshold", type=float, default=DEFAULT_HEALTH_THRESHOLD,
                   help="switch to restricted when health score is at or above this value")
    p.add_argument("--health-weights", default=None,
                   help='JSON component weights, e.g. \'{"cpu":0.25,"http_error":0.35,"half_open":0.15,"latency":0.25}\'')
    p.add_argument("--exit-samples", type=int, default=1,
                   help="consecutive low-score samples required before leaving restricted")
    p.add_argument("--restart-php", action="store_true",
                   help="apply php profiles with a full stop/start restart instead "
                        "of a graceful reload, so pm.max_children changes take effect")
    p.add_argument("--initial-state", choices=["default", "restricted"], default="default",
                   help="profile state the switch run starts in (restricted = misconfigured start)")
    p.add_argument("--health-hysteresis", type=float, default=DEFAULT_HEALTH_HYSTERESIS,
                   help="return to default only after score drops this far below threshold")
    p.add_argument("--access-log", default="/var/log/nginx/access.log",
                   help="nginx access log path(s), comma separated")
    p.add_argument("--access-filter", default=None,
                   help="optional regex applied to each access-log line before counting")
    p.add_argument("--no-http", action="store_true",
                   help="disable access-log HTTP bucket sampling")
    p.add_argument("--error-log", default="/var/log/nginx/error.log",
                   help="nginx error log path(s), comma separated")
    p.add_argument("--error-filter", default=None,
                   help="optional regex applied to each error-log line before counting")
    p.add_argument("--no-errors", action="store_true",
                   help="disable nginx error-log error bucket sampling")
    a = p.parse_args()

    profiles = None
    if a.mode in ("ips", "switch"):
        try:
            profiles = resolve_profiles(a.nginx_configs, a.php_configs)
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            sys.exit(2)
        for state, files in profiles.items():
            for service, name in files.items():
                if name == PROFILES[state][service]:
                    continue
                path = name if os.path.isabs(name) else os.path.join(a.manager_dir, name)
                if not os.path.isfile(path):
                    print(f"ERROR: --{service}-configs names a missing file: {path}",
                          file=sys.stderr)
                    sys.exit(2)

    monitor_cls = SwitchMonitor if a.mode in ("ips", "switch") else StaticMonitor
    monitor = monitor_cls(
        a.interval,
        a.duration,
        a.db,
        [int(x) for x in a.ports.split(",")],
        access_log=a.access_log,
        enable_http=not a.no_http,
        access_filter=a.access_filter,
        error_log=a.error_log,
        enable_errors=not a.no_errors,
        error_filter=a.error_filter,
        **({
            "manager_dir": a.manager_dir,
            "health_window": a.health_window,
            "health_threshold": a.health_threshold,
            "health_hysteresis": a.health_hysteresis,
            "health_weights": json.loads(a.health_weights) if a.health_weights else None,
            "exit_samples": a.exit_samples,
            "restart_php": a.restart_php,
            "initial_state": a.initial_state,
            "profiles": profiles,
        } if a.mode in ("ips", "switch") else {}),
    )
    monitor.run()
