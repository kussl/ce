#!/usr/bin/env python3
"""explore.py - replay knobs.py over result sets and print publishable tables.

For every set folder (results/<set>/, as runstack.sh writes them) and every
experiment in it, the default run's trace is the traffic. knobs.py splits it into
crowd and attack, solves the MILP for the limits that keep the crowd served, and
replays the fixed settings (default, gate, perip1) and the MILP's answer. Next to
the predictions the table shows the crowd success each run really measured.

Reps: a run folder that holds rep1..repN (orch.py --reps) is replayed rep by rep;
predicted and measured values are reported as mean +- sd over the reps (sample
sd), and the MILP's answer as each distinct setting with how many reps chose it.
A set without a default run (perip1_* sets reuse the default runs of the gate_*
set with the same traffic) takes its trace from that gate_* set.

Output, in --out (default explorer/results/):
    knobs.txt                     the text table (also printed)
    settings.txt, .tex, .pdf      knobs side by side: per set, every setting's knob
                                  values with its predicted and measured success
    knobs.tex, knobs.pdf          booktabs table, compiled when pdflatex is available
    predicted.pdf/.png            crowd success per setting, per set: predicted
                                  (solid) and measured (hatched, where it ran)
    nginx_restricted_joint.conf   the joint setting as an nginx profile (stock
                                  default plus its limits), for manager/
    calibration.pdf/.png          predicted vs measured crowd success for the
                                  settings that ran (default, and the set's
                                  restricted variant: perip1 in perip1_* sets, gate
                                  otherwise), with sd error bars when there are reps

Test runs (from the repo root):
    python3 explorer/explore.py results/perip1_ramp5
    python3 explorer/explore.py results/perip1_nat20 results/perip1_ramp200
    python3 explorer/explore.py --all
    python3 explorer/explore.py --all --out /tmp/knobs_out     # another output folder
    python3 explorer/explore.py --all --benign 0.02 --capacity 57
    python3 explorer/explore.py --all --root results/          # another results folder
"""

import argparse
import glob
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import knobs  # noqa: E402

PREDICTED = ("default", "gate", "perip1", "joint")
MEASURED = ("default", "restricted", "auto", "auto_restricted")
# Set-name prefixes of the validation runs: a joint_X set runs the joint MILP
# setting as its restricted profile on the traffic of gate_X.
VALIDATION = ("joint",)


def rep_dirs(run_dir):
    """The rep folders of a run, or the run itself when it has no reps."""
    reps = sorted(glob.glob(os.path.join(run_dir, "rep*", "run.json")),
                  key=lambda p: int(os.path.basename(os.path.dirname(p))[3:] or 0))
    if reps:
        return [os.path.dirname(p) for p in reps]
    return [run_dir] if os.path.isfile(os.path.join(run_dir, "run.json")) else []


def runs_in(set_dir):
    """{experiment: {behavior: [rep folders]}} for one set folder."""
    found = {}
    for run_dir in sorted(glob.glob(os.path.join(set_dir, "*", ""))):
        reps = rep_dirs(run_dir.rstrip("/"))
        if not reps:
            continue
        with open(os.path.join(reps[0], "run.json")) as handle:
            run_json = json.load(handle)
        found.setdefault(run_json.get("experiment"), {}).setdefault(
            run_json.get("switch_behavior"), []).extend(reps)
    return found


def set_dirs(root):
    """Set folders under root: results/<set>/ or, grouped by profile,
    results/<profile>/<set>/. A set folder is one that holds runs."""
    found = []
    for path in sorted(glob.glob(os.path.join(root, "*", ""))):
        path = path.rstrip("/")
        if runs_in(path):
            found.append(path)
        else:
            found += [d.rstrip("/") for d in sorted(glob.glob(os.path.join(path, "*", "")))
                      if runs_in(d.rstrip("/"))]
    return found


def find_set(set_dir, name):
    """The set folder called name: next to set_dir, or in a sibling profile folder."""
    parent = os.path.dirname(set_dir)
    for candidate in [os.path.join(parent, name)] + sorted(
            glob.glob(os.path.join(os.path.dirname(parent), "*", name))):
        if os.path.isdir(candidate):
            return candidate
    return os.path.join(parent, name)


def default_reps(set_dir, experiment, runs):
    """Default rep folders for the trace: this set, or the matching gate_* set
    (perip1_X and joint_X sets reuse gate_X's default runs)."""
    if runs.get("default"):
        return runs["default"]
    name = os.path.basename(set_dir)
    for prefix in ("perip1",) + VALIDATION:
        if name.startswith(prefix + "_"):
            twin = find_set(set_dir, "gate_" + name[len(prefix) + 1:])
            return runs_in(twin).get(experiment, {}).get("default", [])
    return []


def mean_sd(values):
    values = [v for v in values if v is not None]
    if not values:
        return None
    return statistics.mean(values), statistics.stdev(values) if len(values) > 1 else 0.0


def fmt(stat, latex=False):
    if stat is None:
        return "--"
    mean, sd = stat
    if sd == 0:
        return f"{mean:.1f}"
    return f"{mean:.1f} $\\pm$ {sd:.1f}" if latex else f"{mean:.1f} +- {sd:.1f}"


def display(setting):
    """Knob values as text: a limit at the top of its range (or OFF) is "off", and
    the burst of a limit that is off is "--"."""
    r_off = setting["r"] >= knobs.RANGE["r"][1]
    h_off = setting["h"] >= knobs.RANGE["h"][1]
    return {"rate": "off" if r_off else str(setting["r"]),
            "burst": "--" if r_off else str(setting["rb"]),
            "gate": "off" if h_off else str(setting["h"]),
            "gate burst": "--" if h_off else str(setting["hb"]),
            "limit_conn": "off" if setting["c"] >= knobs.RANGE["c"][1] else str(setting["c"])}


def knob_text(setting):
    shown = display(setting)
    return (f"per-IP rate {shown['rate']}, gate {shown['gate']}, "
            f"limit_conn {shown['limit_conn']}")


def collect(set_dir):
    """Scenarios of one set: per experiment, its runs and its default traces."""
    scenarios = []
    for experiment, runs in sorted(runs_in(set_dir).items()):
        traces = default_reps(set_dir, experiment, runs)
        if not traces:
            print(f"  skip {set_dir} / {experiment}: no default run for the trace",
                  file=sys.stderr)
            continue
        # the IP counts come from this set's runs: a perip1 set may reuse a gate
        # set's default trace, but both use the same alias caps
        any_run = next(iter(runs.values()))[0]
        with open(os.path.join(any_run, "run.json")) as handle:
            crowd_ips, attack_ips = knobs.sources(json.load(handle))
        rows = []
        for trace_dir in traces:
            trace = knobs.trace(trace_dir)
            if trace:
                knobs.split(trace, attack_ips)
                rows.append(trace)
        scenarios.append({"set": os.path.basename(set_dir), "experiment": experiment,
                          "runs": runs, "trace_dirs": traces, "traces": rows,
                          "crowd": crowd_ips, "attack": attack_ips})
    return scenarios


def evaluate(scenario, settings, capacity):
    """One result row: every setting replayed on the scenario's traces."""
    runs = scenario["runs"]
    predicted = {name: [knobs.replay(trace, setting, scenario["crowd"], scenario["attack"],
                                     capacity)[0] for trace in scenario["traces"]]
                 for name, setting in settings.items()}
    measured = {b: [knobs.measured(d) for d in runs.get(b, [])] for b in MEASURED}
    saturated = {b: [knobs.saturation(d) for d in runs.get(b, [])] for b in MEASURED}
    if not runs.get("default"):
        measured["default"] = [knobs.measured(d) for d in scenario["trace_dirs"]]
        saturated["default"] = [knobs.saturation(d) for d in scenario["trace_dirs"]]
    return {"set": scenario["set"], "experiment": scenario["experiment"],
            "crowd": scenario["crowd"], "attack": scenario["attack"],
            "reps": len(scenario["traces"]),
            "knobs": {name: display(setting) for name, setting in settings.items()},
            "predicted": {k: mean_sd(v) for k, v in predicted.items()},
            "measured": {k: mean_sd(v) for k, v in measured.items()},
            "full": {queue: {k: mean_sd([x[queue][0] for x in v if x]) for k, v in saturated.items()}
                     for queue in ("php", "nginx")},
            "full_pct": {queue: {k: mean_sd([100.0 * x[queue][0] / x["seconds"] for x in v
                                             if x and x["seconds"]]) for k, v in saturated.items()}
                         for queue in ("php", "nginx")}}


KNOB_COLS = ("rate", "burst", "gate", "gate burst", "limit_conn")


def measured_name(setting, set_name):
    """Which measured behavior ran this setting in the set, or None."""
    if setting == "default":
        return "default"
    if setting == variant(set_name):
        return "restricted"         # a joint_* set ran the joint setting as restricted
    return None


def settings_rows(rows):
    """Long table: one line per set/experiment and setting, knobs then outcomes."""
    out = []
    for r in rows:
        for name in PREDICTED:
            if name not in r["knobs"]:
                continue
            ran = measured_name(name, r["set"])
            out.append({"case": f"{r['set']} / {r['experiment']}", "setting": name,
                        **r["knobs"][name], "predicted": r["predicted"][name],
                        "measured": r["measured"].get(ran) if ran else None})
    return out


def settings_tables(rows, out):
    lines = settings_rows(rows)
    head = ["case", "setting", *KNOB_COLS, "predicted %", "measured %"]
    body = [[l["case"], l["setting"], *[l[k] for k in KNOB_COLS], fmt(l["predicted"]),
             fmt(l["measured"])] for l in lines]
    widths = [max(len(x[i]) for x in [head] + body) for i in range(len(head))]
    text = ["  ".join(h.ljust(w) for h, w in zip(head, widths)),
            "  ".join("-" * w for w in widths)]
    last = None
    for line in body:
        if last is not None and line[0] != last:
            text.append("")
        text.append("  ".join(c.ljust(w) for c, w in zip(line, widths)))
        last = line[0]
    with open(os.path.join(out, "settings.txt"), "w") as handle:
        handle.write("\n".join(text) + "\n")

    esc = lambda v: v.replace("_", r"\_")
    tex = [r"\begin{tabular}{ll" + "r" * (len(KNOB_COLS) + 2) + "}", r"\toprule",
           r" & & \multicolumn{%d}{c}{knobs} & \multicolumn{2}{c}{crowd success (\%%)} \\"
           % len(KNOB_COLS),
           r"\cmidrule(lr){3-%d} \cmidrule(lr){%d-%d}" % (2 + len(KNOB_COLS),
                                                         3 + len(KNOB_COLS), 4 + len(KNOB_COLS)),
           "case & setting & per-IP r/s & burst & gate r/s & gate burst & "
           r"limit\_conn & predicted & measured \\", r"\midrule"]
    last = None
    for l in lines:
        if last is not None and l["case"] != last:
            tex.append(r"\midrule")
        case = esc(l["case"]) if l["case"] != last else ""
        tex.append(f"{case} & {l['setting']} & "
                   + " & ".join(esc(l[k]) for k in KNOB_COLS) + " & "
                   + fmt(l["predicted"], latex=True) + " & " + fmt(l["measured"], latex=True)
                   + r" \\")
        last = l["case"]
    tex += [r"\bottomrule", r"\end{tabular}", ""]
    path = os.path.join(out, "settings.tex")
    with open(path, "w") as handle:
        handle.write("\n".join(tex))
    compile_pdf(path)
    print(f"settings table written to {out}: settings.txt, settings.tex/.pdf")


def variant(set_name):
    """The restricted profile a set ran with, from the set name's prefix."""
    for prefix in VALIDATION + ("perip1",):
        if set_name.startswith(prefix + "_"):
            return "joint" if prefix in VALIDATION else prefix
    return "gate"


def charts(rows, out):
    """predicted.* and calibration.* in out (static figures for the paper)."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    # categorical slots 1-4 of the reference palette, fixed order per setting
    color = {"default": "#257de0", "gate": "#f47230", "perip1": "#00b894", "joint": "#f2a600"}
    marker = {"default": "o", "gate": "s", "perip1": "^", "joint": "D"}
    ink, muted, grid = "#191919", "#666666", "#e5e5e5"
    plt.rcParams.update({"font.size": 8, "axes.edgecolor": muted, "axes.labelcolor": ink,
                         "xtick.color": muted, "ytick.color": muted, "axes.linewidth": 0.6})

    labels = [f"{r['set']} / {r['experiment']}" for r in rows]
    fig, ax = plt.subplots(figsize=(max(6, 0.9 * len(rows)), 3.8))
    # slots per group: each setting's prediction, then (if it ran) its measurement
    slots = [(name, kind) for name in PREDICTED for kind in ("pred", "meas")
             ]
    width = 0.84 / len(slots)
    for i, (name, kind) in enumerate(slots):
        xs, ys, es = [], [], []
        for j, r in enumerate(rows):
            if kind == "pred":
                stat = r["predicted"][name]
            else:
                ran = measured_name(name, r["set"])
                stat = r["measured"].get(ran) if ran else None
            if stat:
                xs.append(j - 0.42 + width * (i + 0.5))
                ys.append(stat[0])
                es.append(stat[1])
        if not xs:
            continue
        style = ({"color": color[name], "edgecolor": "white", "linewidth": 0.8}
                 if kind == "pred" else
                 {"facecolor": "white", "edgecolor": color[name], "hatch": "/////",
                  "linewidth": 0.8})
        ax.bar(xs, ys, width * 0.92, yerr=es if any(es) else None,
               error_kw={"lw": 0.6, "ecolor": ink},
               label=name if kind == "pred" else None, **style)
    from matplotlib.patches import Patch
    handles, names = ax.get_legend_handles_labels()
    handles.append(Patch(facecolor="white", edgecolor=muted, hatch="/////", linewidth=0.8))
    names.append("measured (hatched)")
    ax.set_xticks(range(len(rows)))
    ax.set_xticklabels(labels, rotation=30, ha="right", fontsize=6.5)
    ax.set_ylim(0, 105)
    ax.set_ylabel("crowd success (%)")
    ax.yaxis.grid(True, color=grid, lw=0.6)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    ax.legend(handles, names, ncol=len(names), frameon=False, loc="lower center",
              bbox_to_anchor=(0.5, 1.0), fontsize=7)
    fig.tight_layout()
    for ext in ("pdf", "png"):
        fig.savefig(os.path.join(out, f"predicted.{ext}"), dpi=200)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(3.4, 3.2))
    ax.plot([0, 100], [0, 100], color=muted, lw=0.8, ls="--", zorder=1)
    plotted = set()
    for r in rows:
        pairs = (("default", "default"), (variant(r["set"]), "restricted"))
        for name, ran in pairs:
            p, m = r["predicted"].get(name), r["measured"].get(ran)
            if not p or not m:
                continue
            ax.errorbar(p[0], m[0], xerr=p[1] or None, yerr=m[1] or None, fmt=marker[name],
                        ms=5, color=color[name], mec="white", mew=0.8, ecolor=ink, elinewidth=0.6,
                        label=name if name not in plotted else None, zorder=2)
            plotted.add(name)
    ax.set_xlim(0, 105)
    ax.set_ylim(0, 105)
    ax.set_xlabel("predicted crowd success (%)")
    ax.set_ylabel("measured crowd success (%)")
    ax.grid(True, color=grid, lw=0.6)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    ax.legend(frameon=False, loc="upper left", fontsize=7)
    fig.tight_layout()
    for ext in ("pdf", "png"):
        fig.savefig(os.path.join(out, f"calibration.{ext}"), dpi=200)
    plt.close(fig)
    print(f"charts written to {out}: predicted.pdf/.png, calibration.pdf/.png")


def text_table(rows):
    head = (["set", "experiment", "crowd", "attack", "reps"]
            + [f"pred {k}" for k in PREDICTED] + [f"meas {k}" for k in MEASURED]
            + [f"php full s {k}" for k in MEASURED] + [f"php full % {k}" for k in MEASURED]
            + [f"nginx full s {k}" for k in MEASURED])
    body = [[r["set"], r["experiment"], str(r["crowd"]), str(r["attack"]), str(r["reps"])]
            + [fmt(r["predicted"][k]) for k in PREDICTED]
            + [fmt(r["measured"][k]) for k in MEASURED]
            + [fmt(r["full"]["php"][k]) for k in MEASURED]
            + [fmt(r["full_pct"]["php"][k]) for k in MEASURED]
            + [fmt(r["full"]["nginx"][k]) for k in MEASURED] for r in rows]
    widths = [max(len(line[i]) for line in [head] + body) for i in range(len(head))]
    lines = ["  ".join(h.ljust(w) for h, w in zip(head, widths)),
             "  ".join("-" * w for w in widths)]
    lines += ["  ".join(c.ljust(w) for c, w in zip(line, widths)) for line in body]
    return "\n".join(lines)


def latex_table(rows, path):
    esc = lambda s: s.replace("_", r"\_")
    cols = "lllr" + "r" * (len(PREDICTED) + 4 * len(MEASURED))
    lines = [
        r"\begin{tabular}{" + cols + "}",
        r"\toprule",
        r" & & & & \multicolumn{%d}{c}{predicted crowd success (\%%)} & "
        r"\multicolumn{%d}{c}{measured crowd success (\%%)} & "
        r"\multicolumn{%d}{c}{php queue half full (s)} & "
        r"\multicolumn{%d}{c}{php queue half full (\%% of run)} & "
        r"\multicolumn{%d}{c}{nginx queue half full (s)} \\" % (
            len(PREDICTED), len(MEASURED), len(MEASURED), len(MEASURED), len(MEASURED)),
        " ".join(r"\cmidrule(lr){%d-%d}" % (a, b) for a, b in
                 [(5, 4 + len(PREDICTED))]
                 + [(5 + len(PREDICTED) + i * len(MEASURED), 4 + len(PREDICTED) + (i + 1) * len(MEASURED))
                    for i in range(4)]),
        "set & crowd/attack IPs & reps & & "
        + " & ".join(esc(k) for k in PREDICTED) + " & "
        + " & ".join(" & ".join(esc(k) for k in MEASURED) for _ in range(4)) + r" \\",
        r"\midrule",
    ]
    for r in rows:
        lines.append(
            f"{esc(r['set'])} ({esc(r['experiment'])}) & {r['crowd']}/{r['attack']} & "
            f"{r['reps']} & & "
            + " & ".join(fmt(r["predicted"][k], latex=True) for k in PREDICTED) + " & "
            + " & ".join(fmt(r["measured"][k], latex=True) for k in MEASURED) + " & "
            + " & ".join(fmt(r["full"]["php"][k], latex=True) for k in MEASURED) + " & "
            + " & ".join(fmt(r["full_pct"]["php"][k], latex=True) for k in MEASURED) + " & "
            + " & ".join(fmt(r["full"]["nginx"][k], latex=True) for k in MEASURED) + r" \\")
    lines += [r"\bottomrule", r"\end{tabular}", ""]
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w") as handle:
        handle.write("\n".join(lines))
    print(f"latex table written to {path}")
    compile_pdf(path)


def compile_pdf(path):
    """Compile a tabular-only .tex into a .pdf next to it (standalone wrapper)."""
    if not shutil.which("pdflatex"):
        print("pdflatex not found: no pdf")
        return
    with tempfile.TemporaryDirectory() as tmp:
        with open(os.path.join(tmp, "t.tex"), "w") as handle:
            handle.write("\\documentclass[border=6pt,varwidth=\\maxdimen]{standalone}\n"
                         "\\usepackage{booktabs}\n\\begin{document}\n\\scriptsize\n"
                         f"\\input{{{os.path.abspath(path)}}}\n\\end{{document}}\n")
        proc = subprocess.run(["pdflatex", "-interaction=nonstopmode", "t.tex"],
                              cwd=tmp, capture_output=True, text=True)
        pdf = os.path.splitext(path)[0] + ".pdf"
        if proc.returncode == 0:
            shutil.copy(os.path.join(tmp, "t.pdf"), pdf)
            print(f"pdf written to {pdf}")
        else:
            print(f"pdflatex failed for {path}: no pdf")


def nginx_conf(setting, path, base=None):
    """Write the setting as an nginx profile. Everything except the limits comes
    from the manual restricted profile (manager/nginx_restricted_perip1.conf), so
    joint differs from the manual profiles only in the limits the MILP chose: the
    limits block after the log_format line (limit_* directives and their comments)
    is replaced. Per-IP limit_req uses nodelay, as the gate and perip1 profiles do."""
    base = base or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "manager", "nginx_restricted_perip1.conf")
    with open(base) as handle:
        lines = handle.read().split("\n")
    while lines and lines[0].startswith("#"):          # the base profile's own header
        lines.pop(0)
    anchor = next((i for i, line in enumerate(lines)
                   if line.strip().startswith("log_format request_time ")), None)
    if anchor is None:
        raise SystemExit(f"{base}: log_format line not found, cannot place the limits")
    stop = anchor + 1
    while stop < len(lines) and (lines[stop].strip().startswith("#")
                                 or lines[stop].strip().startswith("limit_")):
        stop += 1
    if any(line.strip().startswith("limit_") for line in lines[stop:]):
        raise SystemExit(f"{base}: limit_ directives outside the limits block")
    shown = display(setting)
    block = ["    # Limits of the joint MILP setting (explorer/explore.py writes this block):",
             f"    #   {knob_text(setting)}, per-IP burst {shown['burst']}"]
    if shown["rate"] != "off":
        block += [f"    limit_req_zone $binary_remote_addr zone=joint_req:16m rate={setting['r']}r/s;",
                  f"    limit_req zone=joint_req burst={setting['rb']} nodelay;"]
    if shown["gate"] != "off":
        block += [f"    limit_req_zone $host zone=joint_gate:1m rate={setting['h']}r/s;",
                  f"    limit_req zone=joint_gate burst={setting['hb']};"]
    if shown["limit_conn"] != "off":
        block += ["    limit_conn_zone $binary_remote_addr zone=joint_conn:16m;",
                  f"    limit_conn joint_conn {setting['c']};"]
    lines = lines[:anchor + 1] + block + lines[stop:]
    header = ("# Joint profile: the manual restricted profile (nginx_restricted_perip1.conf)\n"
              "# with its limits replaced by the joint MILP setting\n"
              "# (generated by explorer/explore.py; do not edit by hand).\n")
    with open(path, "w") as handle:
        handle.write(header + "\n".join(lines))
    print(f"nginx profile written to {path}")


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("sets", nargs="*", help="set folders, e.g. results/perip1_nat20")
    parser.add_argument("--all", action="store_true", help="every set folder under --root")
    parser.add_argument("--root", default="results", help="results folder for --all")
    parser.add_argument("--benign", type=float, default=0.05,
                        help="allowed mean share of crowd requests shed (default 0.05)")
    parser.add_argument("--capacity", type=float, default=57.0,
                        help="requests per second the default php pool serves (default 57)")
    parser.add_argument("--out", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                      "results"),
                        help="output folder for the tables and charts (default explorer/results)")
    args = parser.parse_args()

    if args.all:
        sets = set_dirs(args.root)
    else:
        sets = [s.rstrip("/") for s in args.sets]
    if not sets:
        parser.print_help()
        return 1
    scenarios = [sc for set_dir in sets for sc in collect(set_dir) if sc["traces"]]
    if not scenarios:
        print("no set with a default run found")
        return 1
    # validation sets reuse other sets' default traces and test the answer, so they
    # do not feed the solve
    joint = knobs.solve_joint([(trace, sc["crowd"], sc["attack"]) for sc in scenarios
                               if not sc["set"].startswith(tuple(v + "_" for v in VALIDATION))
                               for trace in sc["traces"]],
                              args.capacity, args.benign)
    settings = dict(knobs.CANDIDATES)
    if joint:
        settings["joint"] = joint
        print(f"joint setting over {sum(len(sc['traces']) for sc in scenarios)} traces: "
              f"{knob_text(joint)}")
        os.makedirs(args.out, exist_ok=True)
        nginx_conf(joint, os.path.join(args.out, "nginx_restricted_joint.conf"))
    else:
        print("joint MILP found no setting")
    rows = [evaluate(sc, settings, args.capacity) for sc in scenarios]
    os.makedirs(args.out, exist_ok=True)
    table = text_table(rows)
    print(table)
    with open(os.path.join(args.out, "knobs.txt"), "w") as handle:
        handle.write(table + "\n")
    latex_table(rows, os.path.join(args.out, "knobs.tex"))
    settings_tables(rows, args.out)
    charts(rows, args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
