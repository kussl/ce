#!/usr/bin/env python3
"""compare.py - the overall comparison of the configuration profiles.

Reads the profile folders under results/ (gate/, perip1/, joint/; the default runs
come from the gate_* sets) and writes tables and charts to results/tables/.

Per rep it measures, from the run's own files:
  client success      % of the crowd's requests answered 200 (k6 CSV; the
                      complement of the percentage of failed transactions,
                      Mirkovic et al. 2009)
  corrected success   successful crowd requests over the requests the crowd sent
                      under the default profile in the same scenario (capped at
                      100): Mirkovic et al.'s correction for clients that send
                      their requests one after another
  php / nginx full    seconds, and % of the run, the php-fpm / nginx listen queue
                      is at least half full (monitor samples): the attacker's side
  combined            (client success + (100 - max(php %, nginx %))) / 2
  switches            switches into the restricted profile (auto runs)

Profiles: default, gate, perip1, joint (restricted runs), and auto with each of
gate, perip1 and joint. --with-pilot fills scenarios the joint full run lacks from
results/checkruns/ (one rep each), marked with * in the tables.

Outputs in results/tables/:
  client_success.{txt,csv,tex}  per scenario and profile, mean +- sd, with the
                                mean and the lowest over scenarios
  queue.{txt,csv,tex}           php queue half full: seconds and % of the run
  summary.{txt,csv,tex}         one line per profile, every metric
  client_success.pdf            fixed profiles per scenario
  auto_success.pdf              auto runs per scenario, with the default
  queue_full.pdf                php queue half full (% of run) in the attack scenarios
  tradeoff.pdf                  mean client success against mean php queue time

Run from the repo root:
    python3 explorer/compare.py
    python3 explorer/compare.py --with-pilot
"""

import argparse
import csv
import glob
import gzip
import json
import os
import sqlite3
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import knobs  # noqa: E402

SCENARIOS = (
    ("browse", "Browse"),
    ("flash", "Flash crowd"),
    ("flash_nat20", "Flash crowd, shared IPs"),
    ("waves_atk5", "Flood, 5 attack IPs"),
    ("waves_atk5_nat20", "Flood, 5 attack IPs, shared IPs"),
    ("waves_atk200", "Flood, 200 attack IPs"),
    ("waves_atk200_nat20", "Flood, 200 attack IPs, shared IPs"),
)
# name, folder pattern under results/, run behavior
PROFILES = (
    ("default", "gate/gate_{}", "default"),
    ("gate", "gate/gate_{}", "restricted"),
    ("perip1", "perip1/perip1_{}", "restricted"),
    ("joint", "joint/joint_{}", "restricted"),
    ("auto gate", "gate/gate_{}", "auto"),
    ("auto perip1", "perip1/perip1_{}", "auto"),
    ("auto joint", "joint/joint_{}", "auto"),
)
FIXED = ("default", "gate", "perip1", "joint")
AUTO = ("default", "auto gate", "auto perip1", "auto joint")
# categorical slots 1-4 of the dataviz reference palette (light), fixed per profile
COLORS = {"default": "#257de0", "gate": "#f47230", "perip1": "#00b894", "joint": "#f2a600",
          "auto gate": "#f47230", "auto perip1": "#00b894", "auto joint": "#f2a600"}
METRICS = ("client", "corrected", "php_s", "php_pct", "nginx_s", "nginx_pct", "combined",
           "switches")


def reps(set_dir, behavior):
    """Rep folders of the runs in set_dir with this switch behavior."""
    found = []
    for path in sorted(glob.glob(os.path.join(set_dir, "*", "rep*", "run.json"))
                       + glob.glob(os.path.join(set_dir, "*", "run.json"))):
        with open(path) as handle:
            if json.load(handle).get("switch_behavior") == behavior:
                found.append(os.path.dirname(path))
    return found


def requests(rep_dir):
    """(crowd requests, crowd requests answered 200) from the rep's k6 CSV."""
    paths = glob.glob(os.path.join(rep_dir, "*_k6.csv.gz"))
    total = ok = 0
    if paths:
        with gzip.open(paths[0], "rt") as handle:
            for rec in csv.DictReader(handle):
                if rec.get("metric_name") == "http_req_duration":
                    total += 1
                    ok += rec.get("status") == "200"
    return total, ok


def switches(rep_dir):
    conn = sqlite3.connect(os.path.join(rep_dir, "monitor.db"))
    try:
        return conn.execute("SELECT COUNT(*) FROM switches WHERE to_state = 'restricted'"
                            ).fetchone()[0]
    except sqlite3.Error:
        return 0
    finally:
        conn.close()


def rep_metrics(rep_dir, baseline):
    """Every metric of one rep; baseline is the default runs' mean crowd requests."""
    total, ok = requests(rep_dir)
    if not total:
        return None
    full = knobs.saturation(rep_dir) or {"php": (0, 0), "nginx": (0, 0), "seconds": 0}
    seconds = full["seconds"] or 1
    php_pct = 100.0 * full["php"][0] / seconds
    nginx_pct = 100.0 * full["nginx"][0] / seconds
    client = 100.0 * ok / total
    return {"client": client,
            "corrected": min(100.0, 100.0 * ok / baseline) if baseline else client,
            "php_s": full["php"][0], "php_pct": php_pct,
            "nginx_s": full["nginx"][0], "nginx_pct": nginx_pct,
            "combined": (client + 100.0 - max(php_pct, nginx_pct)) / 2,
            "switches": switches(rep_dir)}


def collect(root, with_pilot):
    """{(profile, scenario): {"reps": [metrics...], "pilot": bool}}"""
    data = {}
    for scenario, _ in SCENARIOS:
        default_reps = reps(os.path.join(root, f"gate/gate_{scenario}"), "default")
        baseline = (statistics.mean(requests(r)[0] for r in default_reps)
                    if default_reps else None)
        for name, pattern, behavior in PROFILES:
            dirs = reps(os.path.join(root, pattern.format(scenario)), behavior)
            pilot = False
            if not dirs and with_pilot and name == "joint":
                dirs = reps(os.path.join(root, f"checkruns/check_joint_{scenario}"), behavior)
                pilot = bool(dirs)
            values = [m for m in (rep_metrics(d, baseline) for d in dirs) if m]
            if values:
                data[(name, scenario)] = {"reps": values, "pilot": pilot}
    return data


def stat(data, name, scenario, metric):
    """(mean, sd, n, pilot) of a metric, or None."""
    cell = data.get((name, scenario))
    if not cell:
        return None
    values = [m[metric] for m in cell["reps"]]
    sd = statistics.stdev(values) if len(values) > 1 else 0.0
    return statistics.mean(values), sd, len(values), cell["pilot"]


def text(cell, unit="", digits=1, latex=False):
    if cell is None:
        return "--"
    mean, sd, n, pilot = cell
    star = "*" if pilot else ""
    pm = r" $\pm$ " if latex else " +- "
    body = (f"{mean:.{digits}f}{unit}" if n == 1 or sd == 0
            else f"{mean:.{digits}f}{pm}{sd:.{digits}f}{unit}")
    return body + star


def over_scenarios(data, name, metric, scenarios):
    """(mean, lowest, complete) of a metric's scenario means for one profile."""
    means = [stat(data, name, s, metric) for s in scenarios]
    values = [m[0] for m in means if m]
    if not values:
        return None, None, False
    return statistics.mean(values), min(values), len(values) == len(scenarios)


def write_table(out, stem, head, rows, title):
    """Write rows as .txt (aligned), .csv and .tex (booktabs tabular)."""
    widths = [max(len(str(r[i])) for r in [head] + rows) for i in range(len(head))]
    lines = [title, "", "  ".join(h.ljust(w) for h, w in zip(head, widths)),
             "  ".join("-" * w for w in widths)]
    lines += ["  ".join(str(c).ljust(w) for c, w in zip(r, widths)) for r in rows]
    with open(os.path.join(out, stem + ".txt"), "w") as handle:
        handle.write("\n".join(lines) + "\n")
    with open(os.path.join(out, stem + ".csv"), "w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(head)
        writer.writerows(rows)
    esc = lambda s: str(s).replace("_", r"\_").replace("%", r"\%").replace("+-", r"$\pm$")
    tex = [f"% {title}", r"\begin{tabular}{l" + "r" * (len(head) - 1) + "}", r"\toprule",
           " & ".join(esc(h) for h in head) + r" \\", r"\midrule"]
    tex += [" & ".join(esc(c) for c in r) + r" \\" for r in rows]
    tex += [r"\bottomrule", r"\end{tabular}", ""]
    with open(os.path.join(out, stem + ".tex"), "w") as handle:
        handle.write("\n".join(tex))


def tables(data, out):
    names = [p[0] for p in PROFILES]
    labels = dict(SCENARIOS)
    keys = [s for s, _ in SCENARIOS]
    attacks = [s for s in keys if s.startswith("waves")]

    rows = [[labels[s]] + [text(stat(data, n, s, "client")) for n in names] for s in keys]
    for label, pick in (("mean over scenarios", 0), ("lowest scenario", 1)):
        row = [label]
        for n in names:
            value = over_scenarios(data, n, "client", keys)
            row.append("--" if value[pick] is None else
                       f"{value[pick]:.1f}" + ("" if value[2] else " (partial)"))
        rows.append(row)
    write_table(out, "client_success", ["scenario"] + names, rows,
                "Client success (% of crowd requests answered 200), mean +- sd over reps; "
                "* = joint pilot, one rep")

    rows = [[labels[s]] + [f"{text(stat(data, n, s, 'php_s'), ' s', 0)} / "
                           f"{text(stat(data, n, s, 'php_pct'), '%')}" for n in names]
            for s in attacks]
    rows.append(["mean, attack scenarios"]
                + [("--" if over_scenarios(data, n, "php_pct", attacks)[0] is None else
                    f"{over_scenarios(data, n, 'php_pct', attacks)[0]:.1f}%") for n in names])
    write_table(out, "queue", ["scenario"] + names, rows,
                "php-fpm queue at least half full: seconds / % of the run (attack scenarios; "
                "the queue is never half full without an attack)")

    head = ["profile", "client mean", "client lowest", "corrected mean", "corrected lowest",
            "php full % mean", "nginx full % mean", "combined mean", "combined lowest",
            "switches mean", "scenarios", "reps"]
    rows = []
    for n in names:
        client = over_scenarios(data, n, "client", keys)
        corrected = over_scenarios(data, n, "corrected", keys)
        combined = over_scenarios(data, n, "combined", keys)
        php = over_scenarios(data, n, "php_pct", keys)
        nginx = over_scenarios(data, n, "nginx_pct", keys)
        sw = over_scenarios(data, n, "switches", keys)
        count = sum(1 for s in keys if (n, s) in data)
        reps_total = sum(len(data[(n, s)]["reps"]) for s in keys if (n, s) in data)
        f = lambda v: "--" if v is None else f"{v:.1f}"
        rows.append([n, f(client[0]), f(client[1]), f(corrected[0]), f(corrected[1]),
                     f(php[0]), f(nginx[0]), f(combined[0]), f(combined[1]),
                     f(sw[0]) if n.startswith("auto") else "--", f"{count}/{len(keys)}",
                     str(reps_total)])
    write_table(out, "summary", head, rows,
                "Per profile, over scenarios (mean of scenario means; lowest = the profile's "
                "worst scenario). combined = (client + (100 - max(php %, nginx %))) / 2")


def bars(data, out, stem, names, scenarios, metric, ylabel, title):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    labels = dict(SCENARIOS)
    width = 0.8 / len(names)
    fig, ax = plt.subplots(figsize=(10, 4.2))
    for i, name in enumerate(names):
        xs, ys, es = [], [], []
        for j, s in enumerate(scenarios):
            cell = stat(data, name, s, metric)
            if cell:
                xs.append(j - 0.4 + width * (i + 0.5))
                ys.append(cell[0])
                es.append(cell[1])
        hatch = "//" if name.startswith("auto") else None
        ax.bar(xs, ys, width * 0.92, yerr=es, color=COLORS[name], label=name, hatch=hatch,
               edgecolor="white", linewidth=0.5, error_kw={"elinewidth": 0.8, "capsize": 2})
    ax.set_xticks(range(len(scenarios)))
    ax.set_xticklabels([labels[s] for s in scenarios], rotation=20, ha="right", fontsize=8)
    ax.set_ylabel(ylabel)
    ax.set_title(title, fontsize=10)
    ax.grid(axis="y", color="#dddddd", linewidth=0.6)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    ax.legend(fontsize=8, frameon=False, ncol=len(names), loc="upper center",
              bbox_to_anchor=(0.5, -0.32))
    fig.tight_layout()
    for ext in ("pdf",):
        fig.savefig(os.path.join(out, f"{stem}.{ext}"), dpi=200)
    plt.close(fig)


def tradeoff(data, out):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    keys = [s for s, _ in SCENARIOS]
    fig, ax = plt.subplots(figsize=(5.5, 4.2))
    for name in FIXED:
        client = over_scenarios(data, name, "client", keys)[0]
        php = over_scenarios(data, name, "php_pct", keys)[0]
        if client is None or php is None:
            continue
        ax.scatter([php], [client], s=60, color=COLORS[name], edgecolor="white",
                   linewidth=2, zorder=3)
        ax.annotate(name, (php, client), xytext=(6, 4), textcoords="offset points",
                    fontsize=9, color="#191919")
    ax.set_xlabel("php queue half full, mean % of run (attacker's side)")
    ax.set_ylabel("client success, mean over scenarios (%)")
    ax.set_title("Client success against the attacker's queue time", fontsize=10)
    ax.grid(color="#dddddd", linewidth=0.6)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    fig.tight_layout()
    for ext in ("pdf",):
        fig.savefig(os.path.join(out, f"tradeoff.{ext}"), dpi=200)
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", default="results")
    parser.add_argument("--out", default=None, help="default: <root>/tables")
    parser.add_argument("--with-pilot", action="store_true",
                        help="fill missing joint scenarios from results/checkruns/ (marked *)")
    args = parser.parse_args()
    out = args.out or os.path.join(args.root, "tables")
    os.makedirs(out, exist_ok=True)
    data = collect(args.root, args.with_pilot)
    if not data:
        print(f"no runs found under {args.root}")
        return 1
    keys = [s for s, _ in SCENARIOS]
    tables(data, out)
    bars(data, out, "client_success", FIXED, keys, "client",
         "client success (%)", "Client success per scenario, fixed profiles")
    bars(data, out, "auto_success", AUTO, keys, "client",
         "client success (%)", "Client success per scenario, online switching")
    bars(data, out, "queue_full", FIXED, [s for s in keys if s.startswith("waves")], "php_pct",
         "php queue half full (% of run)", "Attacker's side: php queue time, attack scenarios")
    tradeoff(data, out)
    print(f"tables and charts written to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
