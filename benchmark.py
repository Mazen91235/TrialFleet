"""Compare candidate selection against random and grid on a finite synthetic surface."""
import argparse
import json
import math
import statistics

from search import bounds, fingerprint, propose


def objectives(x, y):
    global_basin = (x - 13) ** 2 + (y - 14) ** 2
    local_basin = 7 + (x - 3) ** 2 + (y - 4) ** 2
    return {"loss": 1 + min(global_basin, local_basin),
            "latency": 2 + min(global_basin, 10 + (x - 2) ** 2 + (y - 5) ** 2)}


def experiment(policy, seed, budget):
    campaign = {
        "space": {"x": list(range(16)), "y": list(range(16))},
        "objectives": {"loss": {"direction": "min", "scale": 1},
                       "latency": {"direction": "min", "scale": 2}},
        "budget": budget, "seconds": 1, "verify_seconds": 1,
        "policy": policy, "seed": seed,
    }
    candidates = [(fingerprint(params), params) for params in bounds(campaign)]
    if policy == "grid":
        side = max(1, math.isqrt(budget))
        spacing = [round((index + .5) * 16 / side - .5) for index in range(side)]
        grid = [{"x": x, "y": y} for x in spacing for y in spacing]
        grid.extend(params for _, params in candidates if params not in grid)
    attempts, trace = [], []
    best = float("inf")
    for index in range(budget):
        if policy == "grid":
            params = grid[index]
        else:
            params, _ = propose(campaign, attempts, 0, candidates)
        metrics = objectives(**params)
        attempts.append({"params": params, "metrics": metrics, "phase": "verify", "status": "passed"})
        best = min(best, (metrics["loss"] + metrics["latency"] / 2) / 2)
        trace.append(best)
    return trace


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seeds", type=int, default=12)
    parser.add_argument("--budget", type=int, default=32)
    args = parser.parse_args()
    if not 1 <= args.budget <= 256 or args.seeds < 1:
        parser.error("Budget must be between 1 and 256 and seeds must be positive")
    report = {"budget": args.budget, "seeds": args.seeds, "known_optimum": 1, "policies": {}}
    for policy in ("adaptive", "random", "grid"):
        traces = [experiment(policy, seed, args.budget) for seed in range(args.seeds)]
        report["policies"][policy] = {
            "median_best": statistics.median(trace[-1] for trace in traces),
            "optimal_runs": sum(trace[-1] == 1 for trace in traces),
            "median_trace": [statistics.median(values) for values in zip(*traces)],
        }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
