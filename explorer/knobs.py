#!/usr/bin/env python3
"""Find the nginx limits that keep the benign crowd served, by replaying a run.

The traffic is the trace a default run produced (no limits, so the trace is what
arrived): per health window, the request rate the monitor logged, the requests'
average response time, and the established connections. Each window is split
into crowd and attack:

    crowd   b_t = min(rate_t, B), B = median rate over the run (the waves take
                  less than half the time, so the median is the crowd's rate)
    attack  a_t = rate_t - b_t   (0 in a run without ramp, where it is noise)

The crowd and attack source counts come from run.json: the alias cap of the host
that ran the benign profile (n_c) and of the host that ran ramp (n_a).

Knobs (a setting is a dict with these keys; OFF = no such limit):
    r   per-IP limit_req rate (r/s)          rb  its burst (requests)
    h   host limit_req rate, the gate (r/s)  hb  its burst (requests)
    c   limit_conn per IP (concurrent requests)
pm.max_children is not a knob: it needs a php-fpm restart, so it stays the
default profile's value; it enters only through the backend capacity C.

Two models score a setting.

1. Linear (the MILP, solve()). Per window, a source's allowance is
       min(r,  c / R0)                 R0 = the crowd's response time at low load
   (limit_conn caps a source at c concurrent requests, i.e. c / R0 per second by
   Little's law), the gate's allowance is h + hb / W, and every max() is exact
   with binaries:
       Sb = max(0, b - n_c * allowance)        crowd shed per IP
       Sa = max(0, a - n_a * allowance)        attack shed per IP
       G  = max(0, b - Sb + a - Sa - gate)     shed by the gate
       O  = max(0, admitted - C)               backend overload
   Burst is not in the linear model (a bucket adds nothing per window under
   sustained load), so the MILP decides r, h and c, and refine_bursts() then
   picks rb and hb for that answer with the simulation.
   Target: mean crowd shed share (Sb + G * b / rate) / b <= --benign.
   Objective: minimise the mean share (O + G) / rate: gate shed and backend
   overload fall on crowd and attack alike, while a per-IP cut that lands on
   attack sources costs nothing. Tie-break toward looser limits.
   solve_joint() picks one setting for many traces at once (shared knobs, each
   trace keeps its own target, the objective averages over traces). replay() evaluates any setting with the same equations.

2. Simulation (simulate(), retired for now: not used by explore.py; a replay of the trace window by window). The attack
   is open loop (the trace's a_t). The crowd is closed loop: U users each send
   one request per (think + response time), with U = B * (Z + R0) taken from the
   trace and Z the profile's mean think time, so a slow server gets fewer crowd
   requests, as the real k6 crowd does. Per window: per-IP token buckets
   (rate r, size rb), the limit_conn cap c / R per source (R = time at php only:
   nginx runs limit_req first, so a request delayed in the gate queue does not
   count against limit_conn yet), the gate as a token
   bucket of rate h with a queue of hb requests, then php at C r/s with a
   listen backlog of 500. A request fails when it is rejected (fast) or waits
   longer than the client timeout (10 s). Queues are FIFO with their crowd and
   attack shares tracked. The crowd success is served crowd requests / crowd
   requests sent, request-weighted like the k6 numbers.
   grid_search() scores a grid of settings with it and returns the best.

Usage: see explore.py (the driver); knobs.py on its own replays one set folder:
    python3 explorer/knobs.py results/perip1_nat20
"""

import argparse
import csv
import glob
import gzip
import itertools
import json
import os
import sqlite3
import statistics

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp

BENIGN = ("browse", "flash")
OFF = 10**6
KNOBS = ("r", "rb", "h", "hb", "c")
# MILP ranges. r and h up to 1000 r/s and c up to 1000 mean "off" for this traffic.
# Bursts: the linear model is blind to them (section 3 of milp.md), so the per-IP
# burst takes its lower bound (5, as in the gate and perip1 profiles); the gate
# burst stays 0 (the joint answer has no gate).
RANGE = {"r": (1, 1000), "rb": (5, 50), "h": (1, 1000), "hb": (0, 0), "c": (5, 1000)}
CANDIDATES = {
    "default": {"r": OFF, "rb": 0, "h": OFF, "hb": 0, "c": OFF},
    "gate": {"r": 10, "rb": 5, "h": 30, "hb": 150, "c": 5},
    "perip1": {"r": 1, "rb": 5, "h": OFF, "hb": 0, "c": 5},
}
GRID = {"r": (1, 2, 3, 5, 10, 20, 50, OFF), "rb": (0, 5, 20), "h": (30, 45, 57, 75, 100, OFF),
        "hb": (0, 150, 500), "c": (2, 5, 10, OFF)}
THINK = 5.0          # flash.js and browse.js: think time uniform in 2..8 s
TIMEOUT = 10.0       # k6 request timeout
BACKLOG = 500        # php-fpm listen.backlog


def trace(run_dir):
    """One row per non-overlapping health window: rate, response time, sockets."""
    conn = sqlite3.connect(os.path.join(run_dir, "monitor.db"))
    health = conn.execute(
        "SELECT ts, window, window_requests FROM health ORDER BY ts").fetchall()
    probes = conn.execute("SELECT ts, connections FROM samples ORDER BY ts").fetchall()
    codes = conn.execute("SELECT ts, request_time_count, request_time_avg FROM http_codes "
                         "ORDER BY ts").fetchall()
    conn.close()
    rows, next_ts = [], None
    for ts, window, requests in health:
        window = float(window or 0)
        if window <= 0 or (next_ts is not None and ts < next_ts):
            continue
        next_ts = ts + window
        sockets = [float(json.loads(c or "{}").get("established", 0))
                   for t, c in probes if ts - window <= t <= ts]
        timed = [(n, avg) for t, n, avg in codes if ts - window < t <= ts and n]
        count = sum(n for n, _ in timed)
        latency = sum(n * avg for n, avg in timed) / count if count else 0.0
        rows.append({"rate": float(requests or 0) / window, "window": window,
                     "latency": latency, "connections": max(sockets or [0.0])})
    return [row for row in rows if row["rate"] > 0]


def sources(run_json):
    """(crowd IPs, attack IPs) from the schedule and the per-host alias caps."""
    caps = run_json.get("max_aliases_by_host") or {}
    crowd = attack = 0
    for host, runs in (run_json.get("schedule") or {}).items():
        profiles = {run["profile"] for run in runs}
        cap = int(caps.get(host) or run_json.get("max_aliases") or 0)
        if profiles & set(BENIGN):
            crowd += cap
        if "ramp" in profiles:
            attack += cap
    return crowd, attack


def split(rows, attack_ips):
    """Crowd and attack rate per window, and the crowd's low-load response time."""
    base = statistics.median(row["rate"] for row in rows)
    for row in rows:
        row["b"] = min(row["rate"], base)
        row["a"] = row["rate"] - row["b"] if attack_ips else 0.0
    calm = [row["latency"] for row in rows if row["a"] < 0.1 * base and row["latency"] > 0]
    r0 = statistics.median(calm) if calm else 0.1
    for row in rows:
        row["base"], row["r0"] = base, r0
    return base


# ---------------------------------------------------------------- linear model

def allowance(setting, window, r0):
    """Sustained per-source r/s a setting lets through: limit_req and limit_conn.

    Burst is left out: a bucket of rb requests refills only while the source is
    under its rate, so under sustained load it adds nothing per window. Bursts are
    tuned by the simulation (refine_bursts)."""
    return min(setting["r"], setting["c"] / max(r0, 1e-3))


def replay(rows, setting, crowd_ips, attack_ips, capacity):
    """Linear model: predicted crowd success and overload share for one setting."""
    success, overload = [], []
    for row in rows:
        b, a, w = row["b"], row["a"], row["window"]
        allow = allowance(setting, w, row["r0"])
        sb = max(0.0, b - crowd_ips * allow)
        sa = max(0.0, a - attack_ips * allow) if attack_ips else 0.0
        passed = b - sb + a - sa
        gate = max(0.0, passed - setting["h"])
        crowd_in = (b - sb) * (1 - gate / passed) if passed > 0 else 0.0
        admitted = passed - gate
        served = min(1.0, capacity / admitted) if admitted > 0 else 1.0
        success.append(crowd_in / b * served if b > 0 else 1.0)
        overload.append(max(0.0, admitted - capacity) / row["rate"])
    return 100 * float(np.mean(success)), float(np.mean(overload))


def solve(rows, crowd_ips, attack_ips, capacity, benign_target):
    """The MILP for one scenario (see solve_joint)."""
    return solve_joint([(rows, crowd_ips, attack_ips)], capacity, benign_target)


def solve_joint(scenarios, capacity, benign_target):
    """One setting for all scenarios: the MILP of the module docstring with shared
    knobs. scenarios is a list of (rows, crowd_ips, attack_ips), one per trace.

    Every scenario keeps its own target (mean crowd shed share <= benign_target),
    and the objective is the mean over scenarios of each scenario's mean
    (O + G) / rate, so a long trace does not outweigh a short one. The allowance
    min(r, c / R0) depends on the scenario's R0, so each scenario gets its own
    allowance variable and branch binary. Returns a setting dict or None.
    """
    scenarios = [(rows, c, a) for rows, c, a in scenarios if rows]
    if not scenarios:
        return None
    shared = list(KNOBS)
    idx = {name: i for i, name in enumerate(shared)}
    per = 7                                       # Sb, zb, Sa, za, G, zg, O
    SB, ZB, SA, ZA, G, ZG, O = range(per)
    # layout: shared knobs, then per scenario [A, y, then per window 7 vars]
    offsets, nvars = [], len(shared)
    for rows, _, _ in scenarios:
        offsets.append(nvars)
        nvars += 2 + per * len(rows)

    peak = max(row["rate"] for rows, _, _ in scenarios for row in rows)
    ips = max(max(c, a, 1) for _, c, a in scenarios)
    r0_min = min(max(rows[0]["r0"], 1e-3) for rows, _, _ in scenarios)
    big = 4.0 * (peak + ips * (RANGE["r"][1] + RANGE["c"][1] / r0_min) + RANGE["h"][1])

    lo = [RANGE[k][0] for k in shared] + [0.0] * (nvars - len(shared))
    hi = [RANGE[k][1] for k in shared] + [np.inf] * (nvars - len(shared))
    integrality = [1] * len(shared) + [0] * (nvars - len(shared))
    a_rows, a_lo, a_hi = [], [], []
    cost = np.zeros(nvars)

    def add(coeffs, low, high):
        row = np.zeros(nvars)
        for j, c in coeffs:
            row[j] += c
        a_rows.append(row)
        a_lo.append(low)
        a_hi.append(high)

    def exact_max(s, z, const, terms):
        """s = max(0, const + sum(c * x)) with binary z."""
        add([(s, 1.0)] + [(j, -c) for j, c in terms], const, np.inf)
        add([(s, 1.0)] + [(j, -c) for j, c in terms] + [(z, big)], -np.inf, const + big)
        add([(s, 1.0), (z, -big)], -np.inf, 0.0)

    for (rows, crowd_ips, attack_ips), base in zip(scenarios, offsets):
        n = len(rows)
        r0 = max(rows[0]["r0"], 1e-3)
        i_a, i_y = base, base + 1
        hi[i_y], integrality[i_y] = 1, 1

        def var(t, k, base=base):
            return base + 2 + per * t + k

        for t in range(n):
            for z in (ZB, ZA, ZG):
                hi[var(t, z)], integrality[var(t, z)] = 1, 1
        # A = min(r, c / R0)
        add([(i_a, 1.0), (idx["r"], -1.0)], -np.inf, 0.0)
        add([(i_a, 1.0), (idx["c"], -1.0 / r0)], -np.inf, 0.0)
        # A >= r - M*y and A >= c/R0 - M*(1 - y): y = 0 makes A = r, y = 1 A = c/R0
        add([(i_a, 1.0), (idx["r"], -1.0), (i_y, big)], 0.0, np.inf)
        add([(i_a, 1.0), (idx["c"], -1.0 / r0), (i_y, -big)], -big, np.inf)

        benign_row = np.zeros(nvars)
        for t, row in enumerate(rows):
            b, a, rate = row["b"], row["a"], row["rate"]
            sb, sa, g = var(t, SB), var(t, SA), var(t, G)
            exact_max(sb, var(t, ZB), b, [(i_a, -crowd_ips)])
            if attack_ips:
                exact_max(sa, var(t, ZA), a, [(i_a, -attack_ips)])
            else:
                add([(sa, 1.0)], 0.0, 0.0)
            exact_max(g, var(t, ZG), b + a, [(sb, -1.0), (sa, -1.0), (idx["h"], -1.0)])
            add([(var(t, O), 1.0), (sb, 1.0), (sa, 1.0), (g, 1.0)], b + a - capacity, np.inf)
            if b > 0:
                benign_row[sb] += 1.0 / b
                benign_row[g] += 1.0 / rate
            # gate shed and backend overload fall on crowd and attack alike, so
            # both count as harm; a per-IP cut on attack sources does not
            weight = 1.0 / (len(scenarios) * n * rate)
            cost[var(t, O)] = weight
            cost[g] = weight
        a_rows.append(benign_row)
        a_lo.append(-np.inf)
        a_hi.append(benign_target * n)

    for name in shared:                   # tie-break toward looser limits,
        if RANGE[name][1] > RANGE[name][0]:   # and bursts toward their lower bound
            sign = 1.0 if name in ("rb", "hb") else -1.0
            cost[idx[name]] = sign * 1e-6 / (RANGE[name][1] - RANGE[name][0])

    result = milp(c=cost, constraints=LinearConstraint(np.array(a_rows), a_lo, a_hi),
                  bounds=Bounds(lo, hi), integrality=np.array(integrality),
                  options={"time_limit": 300})
    if result.x is None:
        return None
    setting = {name: int(round(result.x[idx[name]])) for name in shared}
    # a limit that never binds on any trace is off: rate limits at or above the peak
    # rate, and a limit_conn whose per-IP cap c / R0 is at or above it
    if setting["r"] >= peak:
        setting["r"] = RANGE["r"][1]
    if setting["h"] >= peak:
        setting["h"] = RANGE["h"][1]
    if setting["c"] / r0_min >= peak:
        setting["c"] = RANGE["c"][1]
    return setting


# ------------------------------------------------------------------ simulation

def simulate(rows, setting, crowd_ips, attack_ips, capacity, think=THINK,
             timeout=TIMEOUT, backlog=BACKLOG):
    """Closed-loop replay of the trace (see the module docstring). Crowd success %."""
    if not rows:
        return 100.0
    base, r0 = rows[0]["base"], max(rows[0]["r0"], 1e-3)
    users_max = base * (think + r0)
    service = r0
    r, rb, h, hb, c = (setting[k] for k in KNOBS)
    bucket_c = bucket_a = float(rb)        # per-IP tokens, crowd and attack sources
    gate_tokens = float(hb) if h < OFF else 0.0
    gq_c = gq_a = 0.0                      # gate queue (crowd, attack)
    pq_c = pq_a = 0.0                      # php queue (crowd, attack)
    resp = r0                              # crowd response time, previous window
    php_time = service                     # time a request spends at php, previous window
    sent = served = 0.0
    for row in rows:
        w = row["window"]
        users = users_max * (row["b"] / base if base else 1.0)
        want_c = users / (think + resp) * w if users else 0.0
        want_a = row["a"] * w
        sent += want_c

        # per-IP limit_req: identical sources, so one bucket per class
        def per_ip(want, ips, bucket):
            if r >= OFF or ips == 0:
                return want, bucket
            per = want / ips
            allowed = min(per, r * w + bucket)
            bucket = min(float(rb), bucket + r * w - allowed)
            return allowed * ips, max(0.0, bucket)
        pass_c, bucket_c = per_ip(want_c, crowd_ips, bucket_c)
        pass_a, bucket_a = per_ip(want_a, attack_ips, bucket_a)
        # limit_conn: c concurrent requests per source -> c / resp per second
        if c < OFF:
            cap = c / max(php_time, service) * w
            pass_c = min(pass_c, cap * crowd_ips) if crowd_ips else pass_c
            pass_a = min(pass_a, cap * attack_ips) if attack_ips else pass_a

        # gate: token bucket of rate h; waiting queue of hb requests (no nodelay)
        if h < OFF:
            gq_c, gq_a = gq_c + pass_c, gq_a + pass_a
            out = min(gq_c + gq_a, h * w)
            share = gq_c / (gq_c + gq_a) if gq_c + gq_a > 0 else 0.0
            in_c, in_a = out * share, out * (1 - share)
            gq_c, gq_a = gq_c - in_c, gq_a - in_a
            over = max(0.0, gq_c + gq_a - hb)
            if over > 0:                   # beyond the queue: 503 at once
                total = gq_c + gq_a
                gq_c, gq_a = gq_c - over * gq_c / total, gq_a - over * gq_a / total
            gate_wait = (gq_c + gq_a) / h
        else:
            in_c, in_a, gate_wait = pass_c, pass_a, 0.0

        # php: C r/s, FIFO queue bounded by the listen backlog (beyond: 502 at once)
        pq_c, pq_a = pq_c + in_c, pq_a + in_a
        excess = max(0.0, pq_c + pq_a - (backlog + capacity * w))
        if excess > 0:
            total = pq_c + pq_a
            pq_c, pq_a = pq_c - excess * pq_c / total, pq_a - excess * pq_a / total
        done = min(pq_c + pq_a, capacity * w)
        share = pq_c / (pq_c + pq_a) if pq_c + pq_a > 0 else 0.0
        done_c = done * share
        pq_c, pq_a = pq_c - done_c, pq_a - done * (1 - share)
        php_wait = (pq_c + pq_a) / capacity
        php_time = php_wait + service
        wait = gate_wait + php_wait + service
        ok_c = done_c if wait <= timeout else done_c * max(0.0, timeout / wait)
        served += ok_c
        # crowd response time: served ones wait, rejected ones return at once,
        # timed-out ones take the timeout
        rejected = max(0.0, want_c - in_c)
        late = done_c - ok_c
        n = ok_c + rejected + late
        resp = ((ok_c * min(wait, timeout) + rejected * service + late * timeout) / n
                if n > 0 else r0)
    return 100.0 * served / sent if sent else 100.0


def refine_bursts(rows, setting, crowd_ips, attack_ips, capacity):
    """The MILP's r, h, c with the bursts of GRID that simulate best."""
    best, best_score = dict(setting), -1.0
    for rb, hb in itertools.product(sorted(GRID["rb"], reverse=True),
                                    sorted(GRID["hb"], reverse=True)):
        if (setting["r"] >= RANGE["r"][1] and rb) or (setting["h"] >= RANGE["h"][1] and hb):
            continue
        candidate = dict(setting, rb=rb, hb=hb)
        score = simulate(rows, candidate, crowd_ips, attack_ips, capacity)
        if score > best_score + 1e-9:
            best, best_score = candidate, score
    return best


def grid_search(rows, crowd_ips, attack_ips, capacity):
    """Best setting of GRID by simulated crowd success (ties: the looser setting)."""
    best, best_score = None, -1.0
    # loosest values first, so a tie keeps the setting with the fewest limits
    for values in itertools.product(*(sorted(GRID[k], reverse=True) for k in KNOBS)):
        setting = dict(zip(KNOBS, values))
        if setting["h"] >= OFF and setting["hb"]:
            continue                       # a gate burst without a gate is the same setting
        if setting["r"] >= OFF and setting["rb"]:
            continue
        score = simulate(rows, setting, crowd_ips, attack_ips, capacity)
        if score > best_score + 1e-9:
            best, best_score = setting, score
    return best, best_score


# --------------------------------------------------------------------- outcome

def measured(run_dir):
    """Crowd success % from the run's k6 CSV (share of requests answered 200)."""
    paths = glob.glob(os.path.join(run_dir, "*_k6.csv.gz"))
    if not paths:
        return None
    ok = total = 0
    with gzip.open(paths[0], "rt") as handle:
        for rec in csv.DictReader(handle):
            if rec.get("metric_name") != "http_req_duration":
                continue
            total += 1
            ok += rec.get("status") == "200"
    return 100.0 * ok / total if total else None


def saturation(run_dir, share=0.5):
    """The attacker's success: seconds a server queue is at least `share` of its
    backlog full, from the monitor's 1 s samples. Returns {queue: (seconds,
    episodes)} for the php-fpm socket ("php") and nginx's listen socket ("nginx");
    an episode is a run of consecutive full seconds. The flash crowds alone never
    fill the php queue, so its full seconds are the attack's doing. "share" in the
    result is the run's sampled seconds, for full seconds as a percentage."""
    path = os.path.join(run_dir, "monitor.db")
    if not os.path.isfile(path):
        return None
    conn = sqlite3.connect(path)
    rows = conn.execute("SELECT queue FROM samples ORDER BY ts").fetchall()
    conn.close()
    sockets = {"php": "/run/php/php8.5-fpm.sock", "nginx": "80"}
    out = {}
    for name, sock in sockets.items():
        seconds = episodes = 0
        previous = False
        for (raw,) in rows:
            queue = json.loads(raw or "{}")
            backlog = queue.get("backlog_by_socket", {}).get(sock) or 0
            full = backlog > 0 and queue.get("queued_by_socket", {}).get(sock, 0) >= share * backlog
            seconds += full
            episodes += full and not previous
            previous = full
        out[name] = (seconds, episodes)
    out["seconds"] = len(rows)
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("set", help="set folder holding a default run")
    parser.add_argument("--capacity", type=float, default=57.0)
    parser.add_argument("--benign", type=float, default=0.05)
    args = parser.parse_args()
    for path in sorted(glob.glob(os.path.join(args.set, "*", "run.json"))):
        with open(path) as handle:
            run_json = json.load(handle)
        if run_json.get("switch_behavior") != "default":
            continue
        rows = trace(os.path.dirname(path))
        crowd, attack = sources(run_json)
        split(rows, attack)
        print(f"{run_json['experiment']}: crowd {crowd} IPs, attack {attack} IPs")
        settings = dict(CANDIDATES)
        solved = solve(rows, crowd, attack, args.capacity, args.benign)
        if solved:
            settings["milp"] = refine_bursts(rows, solved, crowd, attack, args.capacity)
        settings["sim"] = grid_search(rows, crowd, attack, args.capacity)[0]
        for name, setting in settings.items():
            print(f"  {name:8} {setting}  linear {replay(rows, setting, crowd, attack, args.capacity)[0]:5.1f}"
                  f"  sim {simulate(rows, setting, crowd, attack, args.capacity):5.1f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
