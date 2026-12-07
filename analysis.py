#!/usr/bin/env python3
"""Show the statistics of the metrics collected in a run folder as tables.

Three sources are read from the run directory:
  * <host>_k6_summary.json  -> the k6 summary metrics
  * <host>_k6.csv.gz        -> k6's per-request log, benign runs only (optional)
  * monitor.db              -> the monitor samples, http buckets, health trace
                              and profile switches

Each source is printed as aggregate tables, plus top-N tables of the worst
intervals recorded by the monitor, one row per switch step (the profile state
in force between two switches) and one row per WINDOW_SECONDS slice of the run
so the stages of an experiment are readable in one table.

Usage:
    python3 analysis.py results/ramp_20261204_195048
    python3 analysis.py results/<default run> --compare results/<restricted run> \
        results/<auto run> --latex results/compare.tex
"""

import argparse
import glob
import json
import os
import sqlite3
from datetime import datetime

import pandas as pd

DEFAULT_RUN = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "results", "ramp_20261204_195048")
TOP_N = 10
WINDOW_SECONDS = 30


def show(title, df):
    """Print one table on the display."""
    print()
    print(title)
    print("-" * len(title))
    if df is None or df.empty:
        print("(no rows)")
    else:
        print(df.to_string(index=False))
    return df


def read_text(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def parse_json(text, default=None):
    """The monitor DB stores JSON blobs as TEXT columns."""
    if text is None or text == "":
        return default
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return default


def stamp(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def queue_split(sample_queue):
    """Split one sample's accept queue into nginx and php-fpm.

    The monitor stores the queue keyed by listening socket: watched ports as
    numbers, php-fpm by its socket path. Each side keeps the sum of its queued
    connections and the worst ratio it reported, so a full php queue is not
    diluted by an idle nginx one.
    """
    nginx = {"queued": 0, "backlog": 0, "ratio": 0.0}
    php = {"queued": 0, "backlog": 0, "ratio": 0.0}
    queued_by_socket = sample_queue.get("queued_by_socket") or {}
    backlog_by_socket = sample_queue.get("backlog_by_socket") or {}
    for name, queued in queued_by_socket.items():
        backlog = backlog_by_socket.get(name, 0) or 0
        ratio = min(1.0, queued / backlog) if backlog > 0 else 0.0
        side = php if "fpm" in str(name) else nginx
        side["queued"] += queued or 0
        side["backlog"] += backlog
        side["ratio"] = max(side["ratio"], ratio)
    return nginx, php


def summarize(values, label):
    """mean/min/max/p95 of a list of numbers, as one row.

    The values are used as they are: psutil already reports memory "percent"
    as a percentage, so no scaling is applied here.
    """
    if not values:
        return {"metric": label, "samples": 0, "mean": 0.0,
              "min": 0.0, "max": 0.0, "p95": 0.0}
    series = pd.Series(values, dtype=float)
    return {
        "metric": label,
        "samples": int(series.size),
        "mean": round(float(series.mean()), 2),
        "min": round(float(series.min()), 2),
        "max": round(float(series.max()), 2),
        "p95": round(float(series.quantile(0.95)), 2),
    }


# ---------------------------------------------------------------- k6 summary
def k6_tables(path):
    data = parse_json(read_text(path), {})
    metrics = data.get("metrics", {})

    counters, timings, ratios, gauges = [], [], [], []
    for name in sorted(metrics):
        metric = metrics[name]
        if not isinstance(metric, dict):
            continue
        if "count" in metric:
            counters.append({"metric": name,
                            "count": metric.get("count", 0),
                            "rate": round(metric.get("rate", 0.0), 2)})
        elif "avg" in metric:
            timings.append({"metric": name,
                            "avg": round(metric.get("avg", 0.0), 2),
                            "min": round(metric.get("min", 0.0), 2),
                            "med": round(metric.get("med", 0.0), 2),
                            "max": round(metric.get("max", 0.0), 2),
                            "p90": round(metric.get("p(90)", 0.0), 2),
                            "p95": round(metric.get("p(95)", 0.0), 2)})
        elif "value" in metric and ("passes" in metric or "fails" in metric):
            # k6 stores a rate counter as passes (counter true) / fails (counter
            # false), so for http_req_failed "passes" means failed requests.
            ratios.append({"metric": name,
                           "count_true": metric.get("passes", 0),
                           "count_false": metric.get("fails", 0),
                           "value %": round(metric.get("value", 0.0) * 100, 2)})
        elif "value" in metric:
            gauges.append({"metric": name,
                           "value": metric.get("value", 0),
                           "min": metric.get("min", 0),
                           "max": metric.get("max", 0)})

    root = data.get("root_group", {})
    checks = [{"check": name,
               "path": item.get("path", name),
               "passes": item.get("passes", 0),
               "fails": item.get("fails", 0),
               "pass %": round(item.get("passes", 0) /
                               max(item.get("passes", 0) + item.get("fails", 0), 1) * 100, 2)}
               for name, item in sorted(root.get("checks", {}).items())]

    show(f"k6 summary (counters)  {os.path.basename(path)}",
         pd.DataFrame(counters))
    show("k6 summary (timings, ms)", pd.DataFrame(timings))
    show("k6 summary (ratios)", pd.DataFrame(ratios))
    show("k6 summary (gauges)", pd.DataFrame(gauges))
    show("k6 summary (checks)", pd.DataFrame(checks))


def run_seconds(run_dir, csv_path):
    """The scheduled duration of the run that wrote csv_path, from run.json.

    sb_k6.csv.gz is host sb's run, olds_w2_k6.csv.gz is olds' second run. None
    when run.json or that run is missing.
    """
    run_path = os.path.join(run_dir, "run.json")
    if not os.path.exists(run_path):
        return None
    key = os.path.basename(csv_path)[:-len("_k6.csv.gz")]
    host, _, index = key.partition("_w")
    runs = (parse_json(read_text(run_path), {}) or {}).get("schedule", {}).get(host, [])
    for run in runs:
        if int(index or 1) == run.get("run", 1):
            return run.get("run_seconds")
    return None


def restricted_seconds(switches, start, end):
    """Seconds of [start, end) spent outside the default profile, from the switches."""
    total = 0.0
    for i, sw in enumerate(switches):
        if sw["to_state"] == "default":
            continue
        until = switches[i + 1]["ts"] if i + 1 < len(switches) else float("inf")
        total += max(0.0, min(end, until) - max(start, sw["ts"]))
    return total


def k6_windows(path, conn=None, duration=None, step=WINDOW_SECONDS):
    """Benign success per step-second window, from k6's per-request csv.

    This is the client side: every request k6 sent is here, including the ones
    nginx never logged (refused or timed out). Windows count from the first
    request in the file, so with a schedule in multiples of step each row is one
    phase (before the waves, a wave, a gap). status 0 is a request that got no
    response (timeout or connection error). restricted s is how long the server
    was off the default profile inside the window, from the monitor's switches.

    duration is the run's scheduled length: windows starting at or after it are
    only k6 winding down (a few requests finishing), so they are dropped and
    their request count is returned as the tail. Returns (DataFrame, tail).
    """
    df = pd.read_csv(path, usecols=["metric_name", "timestamp", "metric_value", "status"])
    df = df[df["metric_name"] == "http_req_duration"]
    if df.empty:
        return pd.DataFrame(), 0
    switches = fetch(conn, "SELECT ts, to_state FROM switches ORDER BY ts") \
        if conn is not None and "switches" in table_names(conn) else []

    start = df["timestamp"].min()
    df = df.assign(window=((df["timestamp"] - start) // step).astype(int),
                   status=df["status"].fillna(0).astype(int))
    out, tail = [], 0
    for index, rows in df.groupby("window"):
        if duration and index * step >= duration:
            tail += len(rows)
            continue
        window_start = start + index * step
        status = rows["status"]
        good = (status >= 200) & (status < 400)
        ok = int(good.sum())
        out.append({
            "window": f"{index * step:3d}-{(index + 1) * step:3d}s",
            "from": stamp(window_start),
            "requests": len(rows),
            "ok": ok,
            "success %": round(ok / len(rows) * 100, 2),
            "5xx": int((status >= 500).sum()),
            "no response": int((status == 0).sum()),
            "other": int(((status >= 400) & (status < 500)).sum()),
            "avg ms": round(float(rows["metric_value"].mean()), 1),
            "p95 ms": round(float(rows["metric_value"].quantile(0.95)), 1),
            # Latency of the successful requests only: a fast 503 lowers "avg ms"
            # without anyone being served, this one counts only the served.
            "ok avg ms": round(float(rows["metric_value"][good].mean()), 1) if ok else 0.0,
            "restricted s": round(restricted_seconds(switches, window_start,
                                                     window_start + step), 1),
        })
    return pd.DataFrame(out), tail


def k6_window_table(path, conn=None, duration=None, step=WINDOW_SECONDS):
    """Print k6_windows as a table, with a note on the dropped tail."""
    df, tail = k6_windows(path, conn, duration, step)
    show(f"k6 benign: success per {step}s window  {os.path.basename(path)}", df)
    if tail:
        print(f"({tail} requests after the scheduled {duration}s, k6 winding down, "
              "not shown)")


def run_label(run_dir):
    """switch_behavior from run.json (auto, restricted, ...), or the folder name."""
    run_path = os.path.join(run_dir, "run.json")
    if os.path.exists(run_path):
        behavior = (parse_json(read_text(run_path), {}) or {}).get("switch_behavior")
        if behavior:
            return behavior
    return os.path.basename(os.path.normpath(run_dir))


def rep_dirs(run):
    """The rep folders of a --reps run (rep1, rep2, ... in order), or [run] itself."""
    reps = [d for d in glob.glob(os.path.join(run, "rep*")) if os.path.isdir(d)]
    return sorted(reps, key=lambda d: int(os.path.basename(d)[3:] or 0)) or [run]


def run_windows(run_dir, name, step=WINDOW_SECONDS):
    """{window: {"success %", "ok avg ms", "restricted s"}} for one run's k6 csv,
    plus an "all" entry over the kept windows. {} when the csv is missing."""
    path = os.path.join(run_dir, name)
    if not os.path.exists(path):
        return {}
    db_path = os.path.join(run_dir, "monitor.db")
    conn = sqlite3.connect(db_path) if os.path.exists(db_path) else None
    try:
        df = k6_windows(path, conn, run_seconds(run_dir, path), step)[0]
    finally:
        if conn is not None:
            conn.close()
    if df.empty:
        return {}
    out = {row["window"]: {"success %": row["success %"], "ok avg ms": row["ok avg ms"],
                           "restricted s": row["restricted s"]}
           for _, row in df.iterrows()}
    requests, ok = df["requests"].sum(), df["ok"].sum()
    out["all"] = {"success %": ok / requests * 100 if requests else 0.0,
                  "ok avg ms": (df["ok avg ms"] * df["ok"]).sum() / ok if ok else 0.0,
                  "restricted s": df["restricted s"].sum()}
    return out


def mean_sd(values):
    """(mean, sample sd, n) of a list; sd is 0 for a single value, None when empty."""
    if not values:
        return None
    series = pd.Series(values, dtype=float)
    return (float(series.mean()), float(series.std(ddof=1)) if len(series) > 1 else 0.0,
            len(series))


def compare(runs, latex=None, step=WINDOW_SECONDS):
    """Benign success and served latency per window of several runs side by side,
    for every k6 csv all the runs share.

    A run is either one run folder or a --reps folder (rep1/, rep2/, ...): a reps
    folder is reduced to the mean and sample standard deviation over its reps, per
    window and for "all" (each rep's "all" first, then mean and sd of those). Each
    run is labeled by its switch_behavior (default, restricted, auto). The reference
    is the auto run (the last run when none is auto), and every other run gets a
    change column: reference mean - that run's mean. Latency is the average of the
    successful requests only (ok avg ms), so fast 503s do not make a run look fast.
    latex, when given, is a .tex path: the tables only (booktabs tabulars, no
    document) are written there and compiled through a standalone wrapper into a
    .pdf next to it.
    """
    groups = [rep_dirs(run) for run in runs]
    labels = []
    for run, reps in zip(runs, groups):
        label = run_label(reps[0])
        labels.append(label if label not in labels else f"{label} {labels.count(label) + 1}")
    ref = labels.index("auto") if "auto" in labels else len(runs) - 1
    others = [i for i in range(len(runs)) if i != ref]
    for run, label, reps in zip(runs, labels, groups):
        print(f"{label}: {run} ({len(reps)} rep{'s' if len(reps) > 1 else ''})")

    names = set.intersection(*[{os.path.basename(p) for d in reps
                                for p in glob.glob(os.path.join(d, "*k6.csv.gz"))}
                               for reps in groups])
    if not names:
        print("No k6 csv shared by all the runs.")
        return
    tables = []
    for name in sorted(names):
        per_rep = [[run_windows(d, name, step) for d in reps] for reps in groups]
        windows = sorted({w for group in per_rep for rep in group for w in rep
                          if w != "all"}) + ["all"]
        rows = []
        for window in windows:
            stats = [{metric: mean_sd([rep[window][metric] for rep in group if window in rep])
                      for metric in ("success %", "ok avg ms", "restricted s")}
                     for group in per_rep]
            row = {"window": window}
            for metric in ("success %", "ok avg ms"):
                for label, st in zip(labels, stats):
                    row[(metric, label)] = st[metric]
                for i in others:
                    r, o = stats[ref][metric], stats[i][metric]
                    row[(metric, f"{labels[ref]}-{labels[i]}")] = \
                        r[0] - o[0] if r and o else None
            row[("restricted s", labels[ref])] = stats[ref]["restricted s"]
            rows.append(row)
        tables.append((name, rows))

        def text(value, digits):
            if value is None:
                return "--"
            if isinstance(value, tuple):
                mean, sd, n = value
                return f"{mean:.{digits}f}" + (f" ± {sd:.{digits}f}" if n > 1 else "")
            return f"{value:+.{digits}f}"
        shown = pd.DataFrame([{("window" if key == "window" else f"{key[0]} {key[1]}"):
                               (value if key == "window" else
                                text(value, 1 if key[0] != "ok avg ms" else 0))
                               for key, value in row.items()} for row in rows])
        show(f"k6 benign per {step}s window  {name}  (mean ± sd over reps; "
             f"changes = {labels[ref]} - other, on the means)", shown)

    if latex:
        write_latex(tables, labels, ref, others, latex)


def write_latex(tables, labels, ref, others, path):
    """Write the comparison tables as booktabs tabulars (no document) to path and
    compile them into a pdf next to it through a temporary standalone wrapper.
    A mean over several reps is written as mean +- sd."""
    def cell(value, digits):
        if value is None:
            return "--"
        if isinstance(value, tuple):
            mean, sd, n = value
            text = f"{mean:,.{digits}f}" + (f" $\\pm$ {sd:,.{digits}f}" if n > 1 else "")
            return text
        return f"{value:+,.{digits}f}".replace("-", "$-$").replace("+", "$+$")

    changes = [f"{labels[ref]}$-${labels[i]}" for i in others]
    group = len(labels) + len(others)
    lines = [f"% generated by analysis.py --compare; columns: {', '.join(labels)}; "
             "mean $\\pm$ sample sd over reps"]
    for name, rows in tables:
        lines += [
            r"\begin{tabular}{l" + "r" * (2 * group + 1) + "}",
            r"\toprule",
            f"& \\multicolumn{{{group}}}{{c}}{{Benign success (\\%)}} "
            f"& \\multicolumn{{{group}}}{{c}}{{Served latency (ms)}} & Restricted (s) \\\\",
            f"\\cmidrule(lr){{2-{group + 1}}} \\cmidrule(lr){{{group + 2}-{2 * group + 1}}} "
            f"\\cmidrule(lr){{{2 * group + 2}-{2 * group + 2}}}",
            "Window & " + " & ".join(labels + changes + labels + changes + [labels[ref]]) + r" \\",
            r"\midrule",
        ]
        for row in rows:
            if row["window"] == "all":
                lines.append(r"\midrule")
            cells = [str(row["window"]).replace(" ", "").replace("-", "--")]
            for metric, digits in (("success %", 1), ("ok avg ms", 0)):
                cells += [cell(row[(metric, label)], digits) for label in labels]
                cells += [cell(row[(metric, f"{labels[ref]}-{labels[i]}")], digits)
                          for i in others]
            cells.append(cell(row[("restricted s", labels[ref])], 1))
            lines.append(" & ".join(cells) + r" \\")
        lines += [r"\bottomrule", r"\end{tabular}", ""]
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    print(f"\nlatex tables written to {path}")

    import shutil
    import subprocess
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        wrapper = os.path.join(tmp, "wrapper.tex")
        with open(wrapper, "w", encoding="utf-8") as fh:
            fh.write("\\documentclass[varwidth=\\maxdimen,border=6pt]{standalone}\n"
                     "\\usepackage{booktabs}\n\\begin{document}\n"
                     f"\\input{{{os.path.abspath(path)}}}\n\\end{{document}}\n")
        result = subprocess.run(["pdflatex", "-interaction=nonstopmode", "-halt-on-error",
                                 "wrapper.tex"], cwd=tmp, capture_output=True, text=True)
        pdf = os.path.splitext(path)[0] + ".pdf"
        if result.returncode == 0:
            shutil.copy(os.path.join(tmp, "wrapper.pdf"), pdf)
            print(f"pdf written to {pdf}")
        else:
            print("pdflatex failed:\n" + "\n".join(result.stdout.splitlines()[-15:]))


# ---------------------------------------------------------------- monitor db
def fetch(conn, sql):
    cur = conn.execute(sql)
    columns = [c[0] for c in cur.description]
    return [dict(zip(columns, row)) for row in cur.fetchall()]


def table_names(conn):
    return {row["name"] for row in fetch(
        conn, "SELECT name FROM sqlite_master WHERE type='table'")}


def overview(run_path, conn):
    run = parse_json(read_text(run_path), {}) if run_path else {}
    rows = []
    for key in ("experiment", "profile", "server", "base_url",
                "monitor_mode", "monitor_interval", "grace"):
        value = run.get(key)
        if value is not None:
            rows.append({"run setting": key, "value": value})
    hosts = run.get("host_results", {})
    for host, result in hosts.items():
        rows.append({"run setting": f"host {host} exit", "value": result.get("exit")})
        rows.append({"run setting": f"host {host} seconds", "value": result.get("seconds")})

    tables = sorted(table_names(conn))
    for name in tables:
        rows.append({"run setting": f"{name} rows",
                     "value": fetch(conn, f"SELECT COUNT(*) AS n FROM {name}")[0]["n"]})

    ts = []
    for name in tables:
        for row in fetch(conn, f"SELECT ts FROM {name}"):
            if row["ts"] is not None:
                ts.append(row["ts"])
    if ts:
        rows.append({"run setting": "first sample", "value": stamp(min(ts))})
        rows.append({"run setting": "last sample", "value": stamp(max(ts))})
        rows.append({"run setting": "duration (s)", "value": round(max(ts) - min(ts), 2)})

    show("Run overview", pd.DataFrame(rows))


def resource_tables(conn):
    if "samples" not in table_names(conn):
        show("Monitor samples", None)
        return

    # SELECT * so runs recorded before the queue column existed still parse: the
    # queue table below then reports zeros for them.
    samples = fetch(conn, "SELECT * FROM samples")

    cores = {}
    for row in samples:
        for core, value in enumerate(parse_json(row["cpu"], [])):
            cores.setdefault(core, []).append(value)
    cpu_rows = [{"core": core, "samples": len(values),
                 "mean %": round(sum(values) / len(values), 2),
                 "max %": round(max(values), 2)} for core, values in sorted(cores.items())]
    show("Monitor: CPU per core (%)", pd.DataFrame(cpu_rows))

    mem_rows = [summarize([parse_json(r["mem"], {}).get("percent", 0.0) for r in samples],
                          "memory used %")]
    used_gb = [parse_json(r["mem"], {}).get("used", 0) / 1024 ** 3 for r in samples]
    mem_rows.append(summarize(used_gb, "memory used (GB)"))
    show("Monitor: memory", pd.DataFrame(mem_rows))

    conn_rows = []
    for state in ("established", "half_open", "time_wait"):
        values = [parse_json(r["connections"], {}).get(state, 0) for r in samples]
        conn_rows.append(summarize(values, f"tcp {state}"))
    show("Monitor: TCP connection states", pd.DataFrame(conn_rows))

    listen_rows = []
    for r in samples:
        sockets = parse_json(r["sockets"], {})
        for state, count in sockets.items():
            listen_rows.append({"ts": stamp(r["ts"]), "socket": state, "count": count})
    show(f"Monitor: sockets in LISTEN (top {TOP_N} highest counts)",
         pd.DataFrame(sorted(listen_rows, key=lambda r: r["count"], reverse=True)[:TOP_N]))

    # The kernel accept queue: connections the server has not accepted() yet,
    # read from the ss LISTEN lines. nginx's queue is bounded by listen.backlog
    # (511) and php-fpm's by its own (4096), so the two are reported apart and
    # only the ratio is comparable. Recorded for observation; it is not in the
    # health score.
    queue_rows = []
    for r in samples:
        q = parse_json(r.get("queue"), {})
        nginx, php = queue_split(q)
        queue_rows.append({"ts": stamp(r["ts"]),
                          "nginx_queued": nginx["queued"],
                          "nginx_backlog": nginx["backlog"],
                          "nginx_ratio": round(nginx["ratio"], 4),
                          "php_queued": php["queued"],
                          "php_backlog": php["backlog"],
                          "php_ratio": round(php["ratio"], 4),
                          "worst_ratio": round(q.get("ratio", 0.0), 4)})
    show(f"Monitor: accept queue (top {TOP_N} by worst ratio)",
         pd.DataFrame(sorted(queue_rows, key=lambda r: r["worst_ratio"], reverse=True)[:TOP_N]))
    show("Monitor: accept queue (aggregate)", pd.DataFrame([
        summarize([r["nginx_queued"] for r in queue_rows], "nginx queued connections"),
        summarize([r["nginx_ratio"] for r in queue_rows], "nginx queued/backlog"),
        summarize([r["php_queued"] for r in queue_rows], "php-fpm queued connections"),
        summarize([r["php_ratio"] for r in queue_rows], "php-fpm queued/backlog"),
        summarize([r["worst_ratio"] for r in queue_rows], "worst socket queued/backlog"),
    ]))


def http_tables(conn):
    if "http_codes" not in table_names(conn):
        show("Monitor: HTTP access log", None)
        return

    rows = fetch(conn, "SELECT * FROM http_codes")
    if not rows:
        show("Monitor: HTTP access log", None)
        return
    buckets =("total", "success", "server_error", "timeout", "client_error", "other")
    totals = [{"bucket": b, "requests": sum(r.get(b, 0) or 0 for r in rows)} for b in buckets]
    total = sum(r.get("total", 0) or 0 for r in rows)
    success = sum(r.get("success", 0) or 0 for r in rows)
    totals.append({"bucket": "success rate", "requests": round(success / total * 100, 2) if total else 0.0})
    show("Monitor: HTTP buckets (all intervals)", pd.DataFrame(totals))

    counted = [(r["request_time_count"], r["request_time_avg"]) for r in rows
               if r.get("request_time_count")]
    times = [r["request_time_avg"] for r in rows if r.get("request_time_count")]
    max_time = max((r.get("request_time_max") or 0.0) for r in rows)
    error_rows = [{"metric": "request_time (s)", "samples": len(times),
                   "mean": round(sum(a * c for a, c in counted) / sum(c for c, _ in counted), 4) if counted else 0.0,
                   "min": round(min(times), 4) if times else 0.0,
                   "max": round(max_time, 4) if times else 0.0,
                   "p95": round(pd.Series(times, dtype=float).quantile(0.95), 4) if times else 0.0},
                  {"metric": "error log lines", "samples": len(rows),
                   "mean": round(sum(r.get("error_count", 0) for r in rows) / len(rows), 2),
                   "min": min((r.get("error_count", 0) for r in rows), default=0),
                   "max": max((r.get("error_count", 0) for r in rows), default=0),
                   "p95": 0.0}]
    show("Monitor: nginx access request_time and error log", pd.DataFrame(error_rows))

    codes = {}
    for r in rows:
        for code, count in (parse_json(r["codes"], {}) or {}).items():
            codes[code] = codes.get(code, 0) + count
    show(f"Monitor: HTTP status codes (top {TOP_N})",
         pd.DataFrame([{"code": c, "count": n} for c, n in
                       sorted(codes.items(), key=lambda kv: kv[1], reverse=True)[:TOP_N]]))

    show(f"Monitor: top {TOP_N} intervals by server errors + timeouts",
         pd.DataFrame([{"ts": stamp(r["ts"]), "total": r.get("total", 0),
                       "success": r.get("success", 0), "server_error": r.get("server_error", 0),
                       "timeout": r.get("timeout", 0), "client_error": r.get("client_error", 0),
                       "req_time_avg": round(r.get("request_time_avg") or 0.0, 3)}
                      for r in sorted(rows, key=lambda r: (r.get("server_error", 0) +
                                                           r.get("timeout", 0)), reverse=True)[:TOP_N]]))


def stage_table(conn, step=WINDOW_SECONDS):
    """One row per step-second slice of the run: success percentage in each.

    The monitor writes one http_codes row per interval, so the intervals are
    grouped into fixed windows counted from the first one. Each window reports
    the requests nginx logged, how many were 2xx, the success percentage, the
    worst accept-queue ratio in the window split between nginx and php-fpm, and
    the health score and profile state in force at the start of the window, so
    the stages of an experiment show up as rows.

    Requests nginx never accepted (the accept queue overflow) are not in the
    access log, so the request counts here are the requests the server touched,
    not the requests k6 sent.
    """
    if "http_codes" not in table_names(conn):
        show(f"Monitor: success per {step}s window", None)
        return

    rows = fetch(conn, "SELECT ts, total, success, server_error, timeout, client_error, "
                       "other, request_time_count, request_time_avg FROM http_codes "
                       "ORDER BY ts")
    switches = fetch(conn, "SELECT ts, to_state FROM switches ORDER BY ts") \
        if "switches" in table_names(conn) else []
    health = fetch(conn, "SELECT ts, score FROM health ORDER BY ts") \
        if "health" in table_names(conn) else []
    queues = fetch(conn, "SELECT ts, queue FROM samples ORDER BY ts") \
        if "samples" in table_names(conn) else []

    if not rows:
        show(f"Monitor: success per {step}s window", None)
        return

    start_run = min(r["ts"] for r in rows)
    end_run = max(r["ts"] for r in rows)
    buckets = {}
    for r in rows:
        index = int((r["ts"] - start_run) // step)
        bucket = buckets.setdefault(index, {"total": 0, "success": 0, "server_error": 0,
                                           "timeout": 0, "client_error": 0, "other": 0,
                                           "count": 0, "time_sum": 0.0})
        for key in ("total", "success", "server_error", "timeout", "client_error", "other"):
            bucket[key] += r.get(key) or 0
        count = r.get("request_time_count") or 0
        bucket["count"] += count
        bucket["time_sum"] += (r.get("request_time_avg") or 0.0) * count

    out = []
    for index in sorted(buckets):
        window_start = start_run + index * step
        window_end = min(window_start + step, end_run)
        bucket = buckets[index]
        state = "default"
        for sw in switches:
            if sw["ts"] <= window_start:
                state = sw["to_state"]
        scores = [h["score"] for h in health if window_start <= h["ts"] < window_end]
        nginx_ratios, php_ratios, php_queued = [], [], []
        for q in queues:
            if window_start <= q["ts"] < window_end:
                nginx, php = queue_split(parse_json(q["queue"], {}) or {})
                nginx_ratios.append(nginx["ratio"])
                php_ratios.append(php["ratio"])
                php_queued.append(php["queued"])
        requests = bucket["total"]
        out.append({
            "window": f"{index * step:3d}-{(index + 1) * step:3d}s",
            "from": stamp(window_start),
            "requests": requests,
            "success": bucket["success"],
            "success %": round(bucket["success"] / requests * 100, 2) if requests else 0.0,
            "server_error": bucket["server_error"],
            "timeout": bucket["timeout"],
            "client_error": bucket["client_error"],
            "other": bucket["other"],
            "req_time_avg": round(bucket["time_sum"] / bucket["count"], 4) if bucket["count"] else 0.0,
            "queue max": round(max(max(nginx_ratios, default=0.0),
                                   max(php_ratios, default=0.0)), 4),
            "nginx queue max": round(max(nginx_ratios, default=0.0), 4),
            "php queue max": round(max(php_ratios, default=0.0), 4),
            "php queued avg": round(sum(php_queued) / len(php_queued), 1) if php_queued else 0.0,
            "state": state,
            "score mean": round(sum(scores) / len(scores), 4) if scores else 0.0,
        })
    show(f"Monitor: success per {step}s window", pd.DataFrame(out))


def switch_step_table(conn):
    """One row per switch step: the profile state in force from a switch until
    the next switch (or the end of the run), with the metrics measured in that
    window."""
    names = table_names(conn)
    if "switches" not in names:
        show("Monitor: switch steps", None)
        return

    switches = fetch(conn, "SELECT ts, stamp, score, from_state, to_state, ok, "
                           "window, threshold, hysteresis, components "
                           "FROM switches ORDER BY ts")
    samples = fetch(conn, "SELECT ts, cpu, connections FROM samples ORDER BY ts") \
        if "samples" in names else []
    http = fetch(conn, "SELECT ts, total, success, server_error, timeout, client_error, "
                       "request_time_count, request_time_avg, request_time_max "
                       "FROM http_codes ORDER BY ts") if "http_codes" in names else []
    health = fetch(conn, "SELECT ts, score, cpu, http_error, half_open, latency "
                         "FROM health ORDER BY ts") if "health" in names else []

    last_ts = max([r["ts"] for r in samples + http + health], default=0.0)

    rows = []
    for i, sw in enumerate(switches):
        start = sw["ts"]
        # The monitor can log its last switch on shutdown, after its last sample,
        # so the final step must not end before it starts.
        end = switches[i + 1]["ts"] if i + 1 < len(switches) else max(last_ts, start)
        def inside(rows):
            return [r for r in rows if start <= r["ts"] < end]

        http_rows = inside(http)
        requests = sum(r["total"] or 0 for r in http_rows)
        success = sum(r["success"] or 0 for r in http_rows)
        server_error = sum(r["server_error"] or 0 for r in http_rows)
        timeout = sum(r["timeout"] or 0 for r in http_rows)
        client_error = sum(r["client_error"] or 0 for r in http_rows)

        counted = [(r["request_time_count"], r["request_time_avg"]) for r in http_rows
                   if r.get("request_time_count")]
        req_time = round(sum(a * c for a, c in counted) / sum(c for c, _ in counted), 4) \
            if counted else 0.0
        req_time_max = round(max((r["request_time_max"] or 0.0) for r in http_rows), 4) \
            if http_rows else 0.0

        cpu_values = [value for r in inside(samples)
                      for value in (parse_json(r["cpu"], []) or [])]
        half_open = [parse_json(r["connections"], {}).get("half_open", 0) for r in inside(samples)]
        established = [parse_json(r["connections"], {}).get("established", 0)
                       for r in inside(samples)]

        health_rows = inside(health)
        scores = [r["score"] for r in health_rows]

        rows.append({
            "step": i,
            "state": sw["to_state"],
            "since": sw["stamp"],
            "until": stamp(end) if i + 1 < len(switches) else stamp(end) + " (end)",
            "duration_s": round(end - start, 2),
            "intervals": len(http_rows),
            "requests": requests,
            "success": success,
            "server_error": server_error,
            "timeout": timeout,
            "client_error": client_error,
            "success %": round(success / requests * 100, 2) if requests else 0.0,
            "req_time_avg": req_time,
            "req_time_max": req_time_max,
            "cpu %": round(sum(cpu_values) / len(cpu_values), 2) if cpu_values else 0.0,
            "half_open avg": round(sum(half_open) / len(half_open), 2) if half_open else 0.0,
            "half_open max": max(half_open) if half_open else 0,
            "established avg": round(sum(established) / len(established), 2) if established else 0.0,
            "score mean": round(sum(scores) / len(scores), 4) if scores else 0.0,
            "score max": round(max(scores), 4) if scores else 0.0,
            "switch score": round(sw["score"], 4),
        })

    show("Monitor: switch steps (state in force per window)", pd.DataFrame(rows))


def health_tables(conn):
    names = table_names(conn)

    health_rows = fetch(conn, "SELECT * FROM health") if "health" in names else []
    if health_rows:
        rows = health_rows
        show("Monitor: health score (aggregate)",
             pd.DataFrame([summarize([r["score"] for r in rows], "health score")]))
        components = {}
        for column in ("cpu", "http_error", "throttle", "accept_pressure", "half_open",
                       "accept_queue", "latency"):
            if column in rows[0]:
                components[column] = summarize([r[column] for r in rows], column)
        show("Monitor: health score components (aggregate)", pd.DataFrame(list(components.values())))
        show(f"Monitor: top {TOP_N} intervals by health score",
             pd.DataFrame([{"ts": stamp(r["ts"]), "score": round(r["score"], 4),
                           "cpu": round(r["cpu"], 4), "http_error": round(r["http_error"], 4),
                           "throttle": round(r.get("throttle", 0.0), 4),
                           "accept_pressure": round(r.get("accept_pressure", 0.0), 4),
                           "half_open": round(r.get("half_open", 0.0), 4),
                           "accept_queue": round(r.get("accept_queue", 0.0), 4),
                           "latency": round(r["latency"], 4),
                           "state": r["state"], "window_requests": r["window_requests"],
                           "sample_count": r["sample_count"]}
                          for r in sorted(rows, key=lambda r: r["score"], reverse=True)[:TOP_N]]))

    if "switches" in names:
        rows = fetch(conn, "SELECT * FROM switches")
        show("Monitor: profile switches",
             pd.DataFrame([{"stamp": r["stamp"], "score": round(r["score"], 4),
                           "from_state": r["from_state"], "to_state": r["to_state"],
                           "ok": r["ok"], "window": r["window"], "threshold": r["threshold"],
                           "hysteresis": r["hysteresis"]} for r in rows]))
        components = []
        for r in rows:
            for name, value in (parse_json(r["components"], {}) or {}).items():
                components.append({"stamp": r["stamp"], "switch": f"{r['from_state']} -> {r['to_state']}",
                                   "component": name, "value": round(value, 4)})
        show("Monitor: switch trigger components", pd.DataFrame(components))


def analyse(run_dir):
    if not os.path.exists(os.path.join(run_dir, "run.json")) and len(rep_dirs(run_dir)) > 1:
        # A --reps folder: every rep has its own analysis.txt, so only the benign
        # mean and sd over the reps is shown here.
        compare([run_dir])
        return
    k6_files = sorted(glob.glob(os.path.join(run_dir, "*k6_summary.json")))
    csv_files = sorted(glob.glob(os.path.join(run_dir, "*k6.csv.gz")))
    db_path = os.path.join(run_dir, "monitor.db")
    run_path = os.path.join(run_dir, "run.json")

    print(f"Run folder: {run_dir}")
    if k6_files:
        for path in k6_files:
            k6_tables(path)
    else:
        print("No k6 summary JSON found in the run folder.")

    if os.path.exists(db_path):
        conn = sqlite3.connect(db_path)
        try:
            overview(run_path, conn)
            resource_tables(conn)
            http_tables(conn)
            stage_table(conn)
            for path in csv_files:
                k6_window_table(path, conn, run_seconds(run_dir, path))
            health_tables(conn)
            switch_step_table(conn)
        finally:
            conn.close()
    else:
        print(f"No monitor.db found in the run folder: {db_path}")
        for path in csv_files:
            k6_window_table(path, duration=run_seconds(run_dir, path))


def main():
    parser = argparse.ArgumentParser(description="Show run metrics as tables.")
    parser.add_argument("run", nargs="?", default=DEFAULT_RUN,
                        help="run folder containing monitor.db and *k6_summary.json")
    parser.add_argument("--compare", metavar="RUN", nargs="+",
                        help="instead of the full analysis, compare the benign k6 csv "
                        "per window of run and these runs, with the change from each "
                        "run to the auto run (or the last run when none is auto). A "
                        "--reps folder (rep1/, rep2/, ...) is shown as mean ± sd")
    parser.add_argument("--latex", metavar="TEX",
                        help="with --compare: write the tables (no document) to TEX and "
                        "compile them into a pdf next to it")
    args = parser.parse_args()
    if args.compare:
        compare([args.run] + args.compare, args.latex)
    else:
        analyse(args.run)


if __name__ == "__main__":
    main()
