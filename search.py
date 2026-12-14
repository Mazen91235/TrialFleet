"""Finite campaign spaces and reproducible, Pareto-guided proposal ordering."""
import hashlib
import itertools
import json
import math
import random
from collections import Counter


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def fingerprint(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def load_qualification(spec, base):
    if isinstance(spec, str):
        spec = json.loads((base / spec).read_text(encoding="utf-8"))
    if not isinstance(spec, dict):
        raise ValueError("A worker test must be a JSON object")
    exact = spec.get("exact_metrics", {})
    relative = spec.get("relative_metrics", {})
    bounds = spec.get("metric_bounds", {})
    if (not all(isinstance(mapping, dict) for mapping in (exact, relative, bounds)) or
            not (exact or relative or bounds or spec.get("result_fields"))):
        raise ValueError("A worker test needs at least one metric or result-field check")
    if any(type(value) not in (int, float) or not math.isfinite(value) or value == 0
           for value in relative.values()):
        raise ValueError("Relative metrics need nonzero finite reference values")
    tolerance = spec.get("tolerance", .001)
    if type(tolerance) not in (int, float) or not 0 < tolerance < 1:
        raise ValueError("Expected a relative tolerance between 0 and 1")
    for limits in bounds.values():
        if (not isinstance(limits, dict) or not limits or limits.keys() - {"min", "max"} or
                any(type(value) not in (int, float) or not math.isfinite(value) for value in limits.values()) or
                limits.get("min", -math.inf) > limits.get("max", math.inf)):
            raise ValueError("Each metric bound needs a finite minimum, maximum, or both")
    for key in ("params", "settings", "result_fields"):
        if not isinstance(spec.get(key, {}), dict):
            raise ValueError(f"Worker test {key} must be a JSON object")
    for key in ("threads", "timeout_seconds", "memory_mb", "disk_mb", "gpu_memory_mb"):
        if key in spec and (type(spec[key]) is not int or spec[key] < (0 if key == "gpu_memory_mb" else 1)):
            raise ValueError(f"Invalid worker test {key}")
    if not 1 <= spec.get("threads", 1) <= 32:
        raise ValueError("Worker test threads must be between 1 and 32")
    if "require_artifact" in spec and type(spec["require_artifact"]) is not bool:
        raise ValueError("Worker test require_artifact must be true or false")
    # Preserve the exact shape of existing specifications for stable qualification IDs.
    return spec


def load_campaign(path, qualification_override=None):
    from pathlib import Path
    path = Path(path)
    campaign = json.loads(path.read_text(encoding="utf-8"))
    if not campaign["adapter"] or not campaign["objectives"] or not campaign["space"]:
        raise ValueError("Adapter, objectives and candidate space are required")
    if any(not values for values in campaign["space"].values()):
        raise ValueError("Each search dimension needs at least one value")
    if math.prod(map(len, campaign["space"].values())) > 50000:
        raise ValueError("At most 50,000 combinations are supported")
    for seed in campaign.get("seeds", []):
        if set(seed) != campaign["space"].keys() or any(
                value not in campaign["space"][key] for key, value in seed.items()):
            raise ValueError("Every seed must belong to the configured candidate space")
    for axis in campaign["objectives"].values():
        if axis["direction"] not in {"min", "max"} or not math.isfinite(axis["scale"]) or axis["scale"] <= 0:
            raise ValueError("Each objective needs a direction and positive scale")
    for key in ("budget", "seconds", "memory_mb", "disk_mb"):
        if not isinstance(campaign[key], int) or campaign[key] < 1:
            raise ValueError(f"Expected a positive integer for {key}")
    if campaign.get("deadline"):
        from datetime import datetime
        deadline = datetime.fromisoformat(campaign["deadline"])
        if deadline.tzinfo is None:
            raise ValueError("Deadline requires an explicit time zone")
        campaign["deadline_epoch"] = deadline.timestamp()
    campaign.setdefault("verify_seconds", campaign["seconds"])
    if campaign["verify_seconds"] < 1 or (campaign.get("screen") and campaign["budget"] < 2):
        raise ValueError("Screening requires a positive verification duration and budget of at least two")
    if qualification_override:
        override = Path(qualification_override).resolve()
        campaign["qualification"] = load_qualification(override.name, override.parent)
    elif "qualification" in campaign:
        campaign["qualification"] = load_qualification(campaign["qualification"], path.parent)
    return campaign


def bounds(campaign):
    names = list(campaign["space"])
    combinations = itertools.product(*(campaign["space"][name] for name in names))
    return [dict(zip(names, values)) for values in combinations]


def vector(campaign, metrics):
    result = []
    for name, axis in campaign["objectives"].items():
        value = metrics.get(name)
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError(f"Missing or invalid objective {name}")
        if axis.get("positive") and value <= 0:
            raise ValueError(f"Objective {name} must be positive")
        result.append(value / axis["scale"] * (1 if axis["direction"] == "min" else -1))
    return tuple(result)


def frontier(vectors):
    return [index for index, point in enumerate(vectors)
            if not any(other != point and all(x <= y for x, y in zip(other, point))
                       for other in vectors)]


def propose(campaign, attempts, now, candidates=None):
    """Attempts here are logical trials, including queued/running ones."""
    remaining = campaign["budget"] - len(attempts)
    time_left = campaign.get("deadline_epoch", math.inf) - now
    verify_seconds = campaign["verify_seconds"]
    if remaining <= 0 or time_left < verify_seconds:
        return None
    tried = {(fingerprint(row["params"]), row["phase"]) for row in attempts}
    screened = campaign.get("screen", False)
    phase = "screen" if screened else "verify"
    known = [row for row in attempts if row["status"] == "passed" and row["phase"] == phase]
    if screened:
        counts = Counter(row["phase"] for row in attempts)
        ready = [row for row in known if (fingerprint(row["params"]), "verify") not in tried]
        reserve = max(1, campaign["budget"] // 4)
        if ready and (not counts["verify"] or remaining <= reserve or
                      time_left < campaign["seconds"] + verify_seconds):
            values = [vector(campaign, row["metrics"]) for row in ready]
            top = min(frontier(values), key=lambda index: sum(values[index]))
            return ready[top]["params"], "verify"
        if (remaining <= reserve and (ready or remaining == 1)) or time_left < campaign["seconds"] + verify_seconds:
            return None
    if candidates is None:
        candidates = [(fingerprint(p), p) for p in bounds(campaign)]
    available = [(key, params) for key, params in candidates if (key, phase) not in tried]
    if not available:
        if screened and ready:
            return min(ready, key=lambda row: sum(vector(campaign, row["metrics"])))["params"], "verify"
        return None
    for params in campaign.get("seeds", []):
        if (fingerprint(params), phase) not in tried:
            return params, phase
    rng = random.Random(campaign.get("seed", 0) + len(attempts))
    if not known or campaign.get("policy") == "random" or len(attempts) % 4 == 0:
        return rng.choice(available)[1], phase

    values = [vector(campaign, row["metrics"]) for row in known]
    leaders = [known[index]["params"] for index in frontier(values)]
    sampled = rng.sample(available, min(384, len(available)))

    def distance(left, right):
        total = 0
        for name, value in left.items():
            other = right[name]
            dimension = campaign["space"][name]
            if all(type(item) in (int, float) for item in dimension) and max(dimension) > min(dimension):
                total += abs(value - other) / (max(dimension) - min(dimension))
            else:
                total += value != other
        return total

    def rank(candidate):
        nearby = min(distance(candidate, leader) for leader in leaders)
        novelty = min(distance(candidate, row["params"]) for row in attempts)
        return nearby - 0.40 * novelty

    return min((params for _, params in sampled), key=rank), phase
