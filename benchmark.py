"""Reproducible benchmarks for the search policies and the coordinator itself.

    python benchmark.py                 # full run, writes docs/benchmarks/
    python benchmark.py --quick         # smaller run for a smoke test

Search quality: each policy gets the same budget on standard test problems, over many
seeds. Fleet: the real coordinator store schedules simulated workers on a virtual clock,
including a worker that drops offline mid-run, to measure speed-up and lease recovery.
"""
import argparse
import json
import math
import random
import statistics
import tempfile
from pathlib import Path

from search import propose, validate_campaign
from store import Store

ROOT = Path(__file__).resolve().parent


# --------------------------------------------------------------------------- problems
def objectives(x, y):
    """A 16x16 grid with a broad local basin near (3, 4) and the global optimum at (13, 14)."""
    global_basin = (x - 13) ** 2 + (y - 14) ** 2
    local_basin = 7 + (x - 3) ** 2 + (y - 4) ** 2
    return {"loss": 1 + min(global_basin, local_basin),
            "latency": 2 + min(global_basin, 10 + (x - 2) ** 2 + (y - 5) ** 2)}


def branin(p):
    x, y = p["x"], p["y"]
    return ((y - 5.1 / (4 * math.pi ** 2) * x ** 2 + 5 / math.pi * x - 6) ** 2 +
            10 * (1 - 1 / (8 * math.pi)) * math.cos(x) + 10 - .397887)


_A = [[10, 3, 17, 3.5, 1.7, 8], [.05, 10, 17, .1, 8, 14], [3, 3.5, 1.7, 10, 17, 8], [17, 8, .05, 10, .1, 14]]
_P = [[.1312, .1696, .5569, .0124, .8283, .5886], [.2329, .4135, .8307, .3736, .1004, .9991],
      [.2348, .1451, .3522, .2883, .3047, .6650], [.4047, .8828, .8732, .5743, .1091, .0381]]


def hartmann6(p):
    x = [p[f"x{index}"] for index in range(6)]
    return 3.32237 - sum(alpha * math.exp(-sum(a * (xi - pi) ** 2 for a, xi, pi in zip(row, x, centre)))
                         for alpha, row, centre in zip((1, 1.2, 3, 3.2), _A, _P))


def hyperparameters(p):
    """A stand-in for validation loss over learning rate, width, depth and optimizer."""
    return ((math.log10(p["lr"]) + 2.7) ** 2 + (math.log2(p["width"]) - 7.3) ** 2 / 4 +
            (p["depth"] - 4) ** 2 / 6 + {"adam": 0, "adamw": .05, "sgd": .8}[p["optimizer"]])


def flow_with_failures(p):
    """Physical-design style: pushing the clock too hard fails timing, otherwise it is a trade-off."""
    if p["period"] < 4 + 6 * p["density"] ** 2:
        return None
    return (p["period"] - 6) ** 2 / 10 + (p["density"] - .62) ** 2 * 30 + .1


PROBLEMS = {
    "deceptive-grid": {
        "title": "Deceptive 16×16 grid (two basins)", "target": 1,
        "space": {"x": list(range(16)), "y": list(range(16))},
        "objectives": {"loss": {"direction": "min", "scale": 1}, "latency": {"direction": "min", "scale": 2}},
        "evaluate": lambda p: objectives(**p), "value": lambda m: (m["loss"] + m["latency"] / 2) / 2},
    "hyperparameters": {
        "title": "ML hyperparameters (mixed, log-scaled)", "target": .02,
        "space": {"lr": {"type": "float", "low": 1e-5, "high": 1, "log": True},
                  "width": {"type": "int", "low": 8, "high": 1024, "log": True},
                  "depth": {"type": "int", "low": 1, "high": 12}, "optimizer": ["adam", "adamw", "sgd"]},
        "objectives": {"loss": {"direction": "min", "scale": 1}},
        "evaluate": lambda p: {"loss": hyperparameters(p)}, "value": lambda m: m["loss"]},
    "branin": {
        "title": "Branin (2-D continuous)", "target": .05,
        "space": {"x": {"type": "float", "low": -5, "high": 10}, "y": {"type": "float", "low": 0, "high": 15}},
        "objectives": {"loss": {"direction": "min", "scale": 1}},
        "evaluate": lambda p: {"loss": branin(p)}, "value": lambda m: m["loss"]},
    "hartmann6": {
        "title": "Hartmann-6 (6-D continuous)", "target": .5,
        "space": {f"x{index}": {"type": "float", "low": 0, "high": 1} for index in range(6)},
        "objectives": {"loss": {"direction": "min", "scale": 1}},
        "evaluate": lambda p: {"loss": hartmann6(p)}, "value": lambda m: m["loss"]},
    "failing-flow": {
        "title": "Flow tuning with an infeasible region", "target": .2,
        "space": {"period": {"type": "float", "low": 3, "high": 12},
                  "density": {"type": "float", "low": .3, "high": .9}},
        "objectives": {"loss": {"direction": "min", "scale": 1}},
        "evaluate": lambda p: None if flow_with_failures(p) is None else {"loss": flow_with_failures(p)},
        "value": lambda m: m["loss"]},
}
POLICIES = {"tpe": "TrialFleet TPE", "adaptive": "Pareto local search (v0.2)", "random": "Random", "grid": "Grid"}


def run_search(problem, policy, seed, budget):
    config = validate_campaign({"adapter": "bench", "space": problem["space"], "objectives": problem["objectives"],
                                "budget": budget, "seconds": 1, "memory_mb": 1, "disk_mb": 1,
                                "policy": policy, "seed": seed})
    if policy == "grid":
        # Evenly spaced coverage, the usual manual sweep.
        side = max(1, math.isqrt(budget))
        spacing = [round((index + .5) * 16 / side - .5) for index in range(side)]
        order = [{"x": x, "y": y} for x in spacing for y in spacing]
    attempts, trace, best, failures = [], [], math.inf, 0
    for index in range(budget):
        if policy == "grid":
            params, phase = (order[index], "verify") if index < len(order) else (None, None)
            if params is None:
                trace.append(best)
                continue
        else:
            params, phase = propose(config, attempts, 0)
        metrics = problem["evaluate"](params)
        if metrics is None:
            failures += 1
            attempts.append({"params": params, "phase": phase, "status": "failed", "metrics": {}})
        else:
            attempts.append({"params": params, "phase": phase, "status": "passed", "metrics": metrics})
            best = min(best, problem["value"](metrics))
        trace.append(best)
    return trace, failures


def search_benchmark(seeds, budget):
    report = {}
    for name, problem in PROBLEMS.items():
        report[name] = {"title": problem["title"], "target": problem["target"], "budget": budget, "policies": {}}
        for policy in POLICIES:
            if policy == "grid" and name != "deceptive-grid":
                continue
            traces, failures = zip(*(run_search(problem, policy, seed * 7919, budget) for seed in range(seeds)))
            finals = [trace[-1] for trace in traces]
            reached = [next((index + 1 for index, value in enumerate(trace) if value <= problem["target"]), None)
                       for trace in traces]
            report[name]["policies"][policy] = {
                "label": POLICIES[policy],
                "median_final": statistics.median(finals),
                "hit_rate": sum(value is not None for value in reached) / seeds,
                "median_trials_to_target": statistics.median(value or budget + 1 for value in reached),
                "failed_trials_per_run": statistics.mean(failures),
                "median_trace": [statistics.median(step) for step in zip(*traces)],
            }
            print(f"{name:16} {policy:9} median {report[name]['policies'][policy]['median_final']:.4f} "
                  f"hit {report[name]['policies'][policy]['hit_rate']:.0%}", flush=True)
    return report


# --------------------------------------------------------------------------- fleet
def fleet_run(workers, budget, seed, outage):
    """Schedule ``budget`` trials on ``workers`` simulated machines with the real coordinator store."""
    rng = random.Random(seed)
    clock = [0.0]
    campaign = validate_campaign({
        "adapter": "sim", "budget": budget, "attempts": 4, "seconds": 3600, "memory_mb": 1, "disk_mb": 1,
        "require_artifact": False, "seed": seed, "space": PROBLEMS["hartmann6"]["space"],
        "objectives": PROBLEMS["hartmann6"]["objectives"]})
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        store = Store(Path(folder) / "fleet.sqlite", campaign, clock=lambda: clock[0], lease_seconds=90)
        store.setting("paused", False)
        machines = []
        for index in range(workers):
            device, _ = store.enroll(f"worker-{index}")
            # Heterogeneous machines: the single-worker baseline gets the fastest one, the rest are
            # up to 1.6x slower, so reported speed-ups are conservative.
            speed = 1.0 if index == 0 else 1 + .6 * rng.random()
            machines.append({"id": device, "speed": speed, "job": None, "busy": 0.0})
        health = {"adapters": ["sim"], "limit": 1, "threads": 4, "memory_free_mb": 99, "disk_free_mb": 99}
        step, finished, best, curve, reassigned = 5.0, 0, math.inf, [], 0
        down = {0: (1800, 3600)} if outage and workers > 1 else {}
        while finished < budget and clock[0] < 10 ** 7:
            for index, machine in enumerate(machines):
                start, end = down.get(index, (math.inf, math.inf))
                if start <= clock[0] < end:
                    machine["job"] = None  # the machine vanished and its work with it
                    continue
                job = machine["job"]
                if job and clock[0] >= job["done"]:
                    metrics = {"loss": hartmann6(job["offer"]["params"])}
                    reply = store.finish(machine["id"], job["offer"]["lease"],
                                         {"status": "passed", "validated": True, "metrics": metrics})
                    if reply.get("accepted") and reply.get("status") == "passed":
                        finished += 1
                        best = min(best, metrics["loss"])
                        curve.append((clock[0], best))
                    machine["job"] = job = None
                reply = store.poll(machine["id"], health, [job["offer"]["lease"]] if job else [])
                if reply.get("offer"):
                    duration = 600 * machine["speed"] * rng.lognormvariate(0, .25)
                    machine["job"] = {"offer": reply["offer"], "done": clock[0] + duration}
                if machine["job"]:
                    machine["busy"] += step
            clock[0] += step
            if not any(machine["job"] for machine in machines) and finished < budget:
                trials = store.snapshot()[0]
                if all(row["status"] in ("passed", "failed") for row in trials) and len(trials) >= budget:
                    break
        attempts = store.snapshot()[2]
        reassigned = sum(row["status"] in ("expired", "revoked") for row in attempts)
        return {"workers": workers, "makespan_hours": clock[0] / 3600,
                "utilization": sum(machine["busy"] for machine in machines) / (workers * clock[0]),
                "reassigned": reassigned, "finished": finished, "best": best,
                "curve": [(round(t / 3600, 3), value) for t, value in curve]}


def fleet_benchmark(budget, seeds):
    rows = []
    for workers in (1, 2, 4, 8):
        runs = [fleet_run(workers, budget, seed, outage=True) for seed in range(seeds)]
        row = {"workers": workers,
               "makespan_hours": statistics.median(run["makespan_hours"] for run in runs),
               "utilization": statistics.median(run["utilization"] for run in runs),
               "reassigned": statistics.mean(run["reassigned"] for run in runs),
               "finished": min(run["finished"] for run in runs), "curve": runs[0]["curve"]}
        rows.append(row)
        print(f"fleet {workers} workers: {row['makespan_hours']:.1f} h, utilisation {row['utilization']:.0%}, "
              f"reassigned {row['reassigned']:.1f}, finished {row['finished']}/{budget}", flush=True)
    base = rows[0]["makespan_hours"]
    for row in rows:
        row["speedup"] = base / row["makespan_hours"]
    return {"budget": budget, "trial_minutes": 10, "outage": "worker-0 offline from 0.5 h to 1.0 h",
            "rows": rows}


# --------------------------------------------------------------------------- charts
COLORS = {"tpe": "#5eead4", "adaptive": "#a78bfa", "random": "#94a3b8", "grid": "#f59e0b"}


def svg_lines(title, subtitle, series, *, log_y=True, x_label="Trials", width=640, height=360):
    """A small dependency-free line chart in the site's dark palette."""
    left, right, top, bottom = 58, 18, 64, 46
    points = [value for _, _, values in series for value in values if value > 0]
    low, high = (min(points), max(points)) if points else (1e-3, 1)
    transform = (lambda value: math.log10(max(value, low))) if log_y else (lambda value: value)
    y0, y1 = transform(low), transform(high)
    y1 = y1 if y1 > y0 else y0 + 1
    n = max(len(values) for _, _, values in series)

    def xy(index, value):
        x = left + (width - left - right) * index / max(1, n - 1)
        y = top + (height - top - bottom) * (1 - (transform(value) - y0) / (y1 - y0))
        return f"{x:.1f},{y:.1f}"

    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" role="img" '
             f'aria-label="{title}" font-family="Inter, Segoe UI, system-ui, sans-serif">',
             f'<rect width="{width}" height="{height}" rx="14" fill="#0b1324"/>',
             f'<text x="{left}" y="28" fill="#e6edf7" font-size="15" font-weight="650">{title}</text>',
             f'<text x="{left}" y="47" fill="#8ea0bb" font-size="11.5">{subtitle}</text>']
    for tick in range(5):
        y = top + (height - top - bottom) * tick / 4
        value = y1 - (y1 - y0) * tick / 4
        label = f"{10 ** value:.2g}" if log_y else f"{value:.2g}"
        parts.append(f'<line x1="{left}" x2="{width - right}" y1="{y:.1f}" y2="{y:.1f}" stroke="#1e2a40"/>')
        parts.append(f'<text x="{left - 8}" y="{y + 4:.1f}" fill="#6b7d99" font-size="10.5" '
                     f'text-anchor="end">{label}</text>')
    for tick in range(0, n + 1, max(1, n // 5)):
        x = left + (width - left - right) * min(tick, n - 1) / max(1, n - 1)
        parts.append(f'<text x="{x:.1f}" y="{height - bottom + 18}" fill="#6b7d99" font-size="10.5" '
                     f'text-anchor="middle">{tick}</text>')
    parts.append(f'<text x="{(width + left) / 2:.0f}" y="{height - 10}" fill="#8ea0bb" font-size="11" '
                 f'text-anchor="middle">{x_label}</text>')
    for key, label, values in series:
        finite = [(index, value) for index, value in enumerate(values) if math.isfinite(value)]
        path = " ".join(("M" if position == 0 else "L") + xy(index, value)
                        for position, (index, value) in enumerate(finite))
        stroke = "3" if key == "tpe" else "2"
        parts.append(f'<path d="{path}" fill="none" stroke="{COLORS.get(key, "#e2e8f0")}" '
                     f'stroke-width="{stroke}" stroke-linejoin="round" stroke-linecap="round"/>')
    y = top + 6
    for key, label, _ in series:
        parts.append(f'<rect x="{width - right - 190}" y="{y - 8}" width="10" height="10" rx="2" '
                     f'fill="{COLORS.get(key, "#e2e8f0")}"/>')
        parts.append(f'<text x="{width - right - 174}" y="{y + 1}" fill="#c7d2e3" font-size="11">{label}</text>')
        y += 17
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def svg_bars(fleet, width=640, height=360):
    left, right, top, bottom = 58, 18, 64, 46
    rows = fleet["rows"]
    peak = max(row["workers"] for row in rows)
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" role="img" '
             f'aria-label="Fleet speed-up" font-family="Inter, Segoe UI, system-ui, sans-serif">',
             f'<rect width="{width}" height="{height}" rx="14" fill="#0b1324"/>',
             f'<text x="{left}" y="28" fill="#e6edf7" font-size="15" font-weight="650">'
             f'Speed-up with more workers</text>',
             f'<text x="{left}" y="47" fill="#8ea0bb" font-size="11.5">{fleet["budget"]} trials of ~10 min on '
             f'mixed-speed machines, one worker dropping offline for 30 min</text>']
    plot_w, plot_h = width - left - right, height - top - bottom
    for tick in range(5):
        y = top + plot_h * tick / 4
        value = peak * (1 - tick / 4)
        parts.append(f'<line x1="{left}" x2="{width - right}" y1="{y:.1f}" y2="{y:.1f}" stroke="#1e2a40"/>')
        parts.append(f'<text x="{left - 8}" y="{y + 4:.1f}" fill="#6b7d99" font-size="10.5" '
                     f'text-anchor="end">{value:.0f}×</text>')
    slot = plot_w / len(rows)
    for index, row in enumerate(rows):
        x = left + slot * index + slot * .22
        bar_w = slot * .56
        ideal_h = plot_h * row["workers"] / peak
        real_h = plot_h * row["speedup"] / peak
        parts.append(f'<rect x="{x:.1f}" y="{top + plot_h - ideal_h:.1f}" width="{bar_w:.1f}" '
                     f'height="{ideal_h:.1f}" rx="6" fill="none" stroke="#334766" stroke-dasharray="4 4"/>')
        parts.append(f'<rect x="{x:.1f}" y="{top + plot_h - real_h:.1f}" width="{bar_w:.1f}" '
                     f'height="{real_h:.1f}" rx="6" fill="#5eead4"/>')
        parts.append(f'<text x="{x + bar_w / 2:.1f}" y="{top + plot_h - real_h - 8:.1f}" fill="#e6edf7" '
                     f'font-size="12" font-weight="650" text-anchor="middle">{row["speedup"]:.1f}×</text>')
        parts.append(f'<text x="{x + bar_w / 2:.1f}" y="{height - bottom + 18}" fill="#8ea0bb" '
                     f'font-size="11" text-anchor="middle">{row["workers"]} worker{"s" if row["workers"] > 1 else ""}'
                     f'</text>')
    parts.append(f'<text x="{width - right}" y="{height - 10}" fill="#6b7d99" font-size="10.5" '
                 f'text-anchor="end">dashed: ideal linear speed-up</text>')
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def write_charts(report, out):
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.json").write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    for name, data in report["search"].items():
        series = [(key, value["label"], value["median_trace"]) for key, value in data["policies"].items()]
        subtitle = (f"Median best-so-far over {report['seeds']} seeds · lower is better · "
                    f"budget {data['budget']} trials")
        (out / f"{name}.svg").write_text(svg_lines(data["title"], subtitle, series), encoding="utf-8")
    (out / "fleet.svg").write_text(svg_bars(report["fleet"]), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seeds", type=int, default=20)
    parser.add_argument("--budget", type=int, default=50)
    parser.add_argument("--fleet-budget", type=int, default=64)
    parser.add_argument("--out", type=Path, default=ROOT / "docs" / "benchmarks")
    parser.add_argument("--quick", action="store_true", help="4 seeds, 30 trials, small fleet")
    args = parser.parse_args()
    if args.quick:
        args.seeds, args.budget, args.fleet_budget = 4, 30, 24
    if not 1 <= args.budget <= 256 or args.seeds < 1:
        parser.error("Budget must be between 1 and 256 and seeds must be positive")
    report = {"seeds": args.seeds, "search": search_benchmark(args.seeds, args.budget),
              "fleet": fleet_benchmark(args.fleet_budget, max(1, min(3, args.seeds)))}
    write_charts(report, args.out)
    print(f"Wrote {args.out}")


if __name__ == "__main__":
    main()
