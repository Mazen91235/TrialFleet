"""Campaign search spaces and the proposal policies that decide what to run next.

A search space maps each parameter to one of:

* a JSON list of choices, such as ``[25, 23, 21]`` or ``["adam", "sgd"]``;
* ``{"type": "int", "low": 1, "high": 64, "step": 1, "log": false}``;
* ``{"type": "float", "low": 1e-5, "high": 1e-1, "log": true}``;
* ``{"type": "choice", "values": [...]}``.

Policies (campaign ``"policy"``):

* ``auto`` (default) and ``tpe``: a Tree-structured Parzen Estimator. It starts with
  space-filling samples, then models good and bad regions from passed, failed and pending
  trials. Once the budget covers a finite space, it evaluates every point, best-first.
* ``random``: uniform sampling without repeats.
* ``grid``: every point of a finite space in declaration order.
* ``adaptive``: the original Pareto-neighbourhood heuristic, kept for comparison.
"""
import hashlib
import itertools
import json
import math
import random
from collections import Counter

ENUMERATE_LIMIT = 50000
POLICIES = {"auto", "tpe", "random", "grid", "adaptive"}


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
    for key in ("threads", "timeout_seconds", "memory_mb", "disk_mb", "gpu_memory_mb", "gpus"):
        if key in spec and (type(spec[key]) is not int or spec[key] < (0 if key.startswith("gpu") else 1)):
            raise ValueError(f"Invalid worker test {key}")
    if not 1 <= spec.get("threads", 1) <= 32:
        raise ValueError("Worker test threads must be between 1 and 32")
    if "require_artifact" in spec and type(spec["require_artifact"]) is not bool:
        raise ValueError("Worker test require_artifact must be true or false")
    # Preserve the exact shape of existing specifications for stable qualification IDs.
    return spec


# --------------------------------------------------------------------------- dimensions
def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


class Dimension:
    """One parameter, mapped to the unit interval when it is ordered."""

    def __init__(self, name, spec):
        self.name = name
        if isinstance(spec, list):
            spec = {"type": "choice", "values": spec}
        if not isinstance(spec, dict) or spec.get("type") not in ("choice", "int", "float"):
            raise ValueError(f"Dimension {name}: use a list or a choice/int/float range")
        self.kind = spec["type"]
        self.log = spec.get("log", False)
        if type(self.log) is not bool:
            raise ValueError(f"Dimension {name}: log must be true or false")
        if self.kind == "choice":
            self.values = spec.get("values")
            if not isinstance(self.values, list) or not self.values:
                raise ValueError(f"Dimension {name}: needs at least one value")
            if len({encode(value) for value in self.values}) != len(self.values):
                raise ValueError(f"Dimension {name}: values must be distinct")
            self.ordered = all(_number(value) for value in self.values) and len(self.values) > 1
            if self.ordered:
                self.low, self.high = min(self.values), max(self.values)
                self.ordered = self.high > self.low
            return
        self.low, self.high = spec.get("low"), spec.get("high")
        if not _number(self.low) or not _number(self.high) or self.low > self.high:
            raise ValueError(f"Dimension {name}: needs finite low <= high")
        if self.log and self.low <= 0:
            raise ValueError(f"Dimension {name}: a log range needs low > 0")
        self.ordered = self.high > self.low
        if self.kind == "int":
            self.step = spec.get("step", 1)
            if any(type(value) is not int for value in (self.low, self.high, self.step)) or self.step < 1:
                raise ValueError(f"Dimension {name}: int ranges need integer low, high and step >= 1")
            self.values = list(range(self.low, self.high + 1, self.step)) if self.count() <= ENUMERATE_LIMIT else None
        elif self.kind == "float" and self.low == self.high:
            raise ValueError(f"Dimension {name}: a float range needs low < high")

    def count(self):
        if self.kind == "choice":
            return len(self.values)
        if self.kind == "int":
            return (self.high - self.low) // self.step + 1
        return math.inf

    def contains(self, value):
        if self.kind == "choice":
            return any(encode(value) == encode(option) for option in self.values)
        if not _number(value) or (self.kind == "int" and type(value) is not int):
            return False
        if not self.low <= value <= self.high:
            return False
        return self.kind != "int" or (value - self.low) % self.step == 0

    def to_unit(self, value):
        if not self.ordered:
            return .5
        low, high, value = self.low, self.high, float(value)
        if self.log and low > 0:
            low, high, value = math.log(low), math.log(high), math.log(max(value, self.low))
        return min(1.0, max(0.0, (value - low) / (high - low)))

    def from_unit(self, unit):
        unit = min(1.0, max(0.0, unit))
        if self.kind == "choice":
            return min(self.values, key=lambda option: abs(self.to_unit(option) - unit))
        low, high = (math.log(self.low), math.log(self.high)) if self.log else (self.low, self.high)
        value = low + unit * (high - low)
        value = math.exp(value) if self.log else value
        if self.kind == "int":
            steps = round((value - self.low) / self.step)
            return int(min(self.high, max(self.low, self.low + steps * self.step)))
        return float(min(self.high, max(self.low, value)))

    def sample(self, rng):
        if self.kind == "choice":
            return rng.choice(self.values)
        return self.from_unit(rng.random())


def dimensions(campaign):
    return [Dimension(name, spec) for name, spec in campaign["space"].items()]


def space_size(campaign):
    return math.prod(dimension.count() for dimension in dimensions(campaign))


def enumerable(campaign):
    return space_size(campaign) <= ENUMERATE_LIMIT


def contains(campaign, params):
    return (isinstance(params, dict) and params.keys() == campaign["space"].keys() and
            all(dimension.contains(params[dimension.name]) for dimension in dimensions(campaign)))


def sample(campaign, rng):
    return {dimension.name: dimension.sample(rng) for dimension in dimensions(campaign)}


# --------------------------------------------------------------------------- campaigns
def load_campaign(path, qualification_override=None):
    from pathlib import Path
    path = Path(path)
    campaign = json.loads(path.read_text(encoding="utf-8"))
    validate_campaign(campaign)
    if qualification_override:
        override = Path(qualification_override).resolve()
        campaign["qualification"] = load_qualification(override.name, override.parent)
    elif "qualification" in campaign:
        campaign["qualification"] = load_qualification(campaign["qualification"], path.parent)
    return campaign


def validate_campaign(campaign):
    log_limit = campaign.get("log_limit_mb", 512)
    if type(log_limit) is not int or not 1 <= log_limit <= 65536:
        raise ValueError("log_limit_mb must be an integer from 1 to 65536 MiB")
    if not campaign.get("adapter") or not campaign.get("objectives") or not campaign.get("space"):
        raise ValueError("Adapter, objectives and search space are required")
    if not isinstance(campaign["space"], dict):
        raise ValueError("The search space must map parameter names to choices or ranges")
    dimensions(campaign)
    policy = campaign.get("policy", "auto")
    if policy not in POLICIES:
        raise ValueError(f"Unknown policy {policy!r}. Use one of {', '.join(sorted(POLICIES))}")
    if policy == "grid" and not enumerable(campaign):
        raise ValueError(f"Grid search needs a finite space of at most {ENUMERATE_LIMIT:,} points")
    if "ordered_sweep" in campaign:
        sweep = campaign["ordered_sweep"]
        if not isinstance(sweep, dict) or len(campaign["space"]) != 1 or campaign.get("screen"):
            raise ValueError("ordered_sweep requires a single numeric parameter and no screening")
        parameter, choices = next(iter(campaign["space"].items()))
        if (parameter != sweep.get("parameter") or sweep.get("order") not in ("ascending", "descending")
                or not isinstance(choices, list) or not all(_number(value) for value in choices)
                or not enumerable(campaign)):
            raise ValueError("ordered_sweep requires finite numeric choices and an explicit order")
        rule = sweep.get("prune_on")
        if (not isinstance(rule, dict) or not all(isinstance(rule.get(key), str) and rule[key]
                                                for key in ("reason", "field"))
                or not isinstance(rule.get("checks"), dict) or not rule["checks"]):
            raise ValueError("ordered_sweep prune_on requires a reason, evidence field and checks")
        for check in rule["checks"].values():
            if (not isinstance(check, dict) or not check or check.keys() - {"equals", "min", "below"}
                    or not all(_number(value) for value in check.values())):
                raise ValueError("ordered_sweep checks use numeric equals, min or below")
    for seed in campaign.get("seeds", []):
        if not contains(campaign, seed):
            raise ValueError("Every seed must belong to the configured search space")
    for name, axis in campaign["objectives"].items():
        if (not isinstance(axis, dict) or axis.get("direction") not in {"min", "max"} or
                not _number(axis.get("scale")) or axis["scale"] <= 0):
            raise ValueError(f"Objective {name} needs a direction (min/max) and a positive scale")
        if "weight" in axis and (not _number(axis["weight"]) or axis["weight"] <= 0):
            raise ValueError(f"Objective {name} needs a positive weight")
    for name, limits in campaign.get("constraints", {}).items():
        if (not isinstance(limits, dict) or not limits or limits.keys() - {"min", "max"} or
                not all(_number(value) for value in limits.values())):
            raise ValueError(f"Constraint {name} needs a finite min, max or both")
    for key in ("score_label", "score_metric"):
        if key in campaign and (not isinstance(campaign[key], str) or not campaign[key].strip()):
            raise ValueError(f"{key} must be a non-empty string")
    if "baseline_metrics" in campaign:
        if not isinstance(campaign["baseline_metrics"], dict):
            raise ValueError("baseline_metrics must map objective names to numeric values")
        vector(campaign, campaign["baseline_metrics"])
    for key in ("budget", "seconds", "memory_mb", "disk_mb"):
        if not isinstance(campaign.get(key), int) or campaign[key] < 1:
            raise ValueError(f"Expected a positive integer for {key}")
    if "gpus" in campaign and (type(campaign["gpus"]) is not int or not 0 <= campaign["gpus"] <= 16):
        raise ValueError("gpus must be an integer between 0 and 16")
    if campaign.get("deadline"):
        from datetime import datetime
        deadline = datetime.fromisoformat(campaign["deadline"])
        if deadline.tzinfo is None:
            raise ValueError("Deadline requires an explicit time zone")
        campaign["deadline_epoch"] = deadline.timestamp()
    campaign.setdefault("verify_seconds", campaign["seconds"])
    if campaign["verify_seconds"] < 1 or (campaign.get("screen") and campaign["budget"] < 2):
        raise ValueError("Screening requires a positive verification duration and budget of at least two")
    return campaign


def bounds(campaign):
    """Every point of a finite space, in declaration order."""
    dims = dimensions(campaign)
    if math.prod(dimension.count() for dimension in dims) > ENUMERATE_LIMIT:
        raise ValueError(f"The space has more than {ENUMERATE_LIMIT:,} points and cannot be listed")
    names = [dimension.name for dimension in dims]
    return [dict(zip(names, values)) for values in itertools.product(*(dimension.values for dimension in dims))]


def candidate_list(campaign):
    return [(fingerprint(params), params) for params in bounds(campaign)] if enumerable(campaign) else None


# --------------------------------------------------------------------------- objectives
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


def score(campaign, metrics):
    """Weighted mean of the scaled objectives. Lower is better."""
    values = vector(campaign, metrics)
    weights = [axis.get("weight", 1) for axis in campaign["objectives"].values()]
    return sum(weight * value for weight, value in zip(weights, values)) / sum(weights)


def baseline_score(campaign, verified_trials=()):
    """Use the configured reference, the qualification reference, then a verified first seed."""
    qualification = campaign.get("qualification", {})
    reference = campaign.get("baseline_metrics")
    if reference is None:
        reference = qualification.get("exact_metrics", {}) | qualification.get("relative_metrics", {})
    if campaign["objectives"].keys() <= reference.keys():
        return score(campaign, reference)
    seeds = campaign.get("seeds", [])
    return next((score(campaign, trial["metrics"]) for trial in verified_trials
                 if seeds and trial["params"] == seeds[0]), None)


def violations(campaign, metrics):
    errors = []
    for name, limits in campaign.get("constraints", {}).items():
        value = metrics.get(name)
        if not _number(value):
            errors.append(f"{name} is missing")
        elif not limits.get("min", -math.inf) <= value <= limits.get("max", math.inf):
            errors.append(f"{name}={value} is outside {limits}")
    return errors


def frontier(vectors):
    return [index for index, point in enumerate(vectors)
            if not any(other != point and all(x <= y for x, y in zip(other, point))
                       for other in vectors)]


def pareto_ranks(vectors):
    ranks, remaining, rank = [0] * len(vectors), list(range(len(vectors))), 0
    while remaining:
        front = [index for index in remaining
                 if not any(vectors[other] != vectors[index] and
                            all(x <= y for x, y in zip(vectors[other], vectors[index]))
                            for other in remaining)]
        for index in front:
            ranks[index] = rank
        done = set(front)
        remaining = [index for index in remaining if index not in done]
        rank += 1
    return ranks


# --------------------------------------------------------------------------- policies
def propose(campaign, attempts, now, candidates=None):
    """Return ``(params, phase)`` or ``None``.

    ``attempts`` are logical trials, including queued and running ones, with ``params``,
    ``phase``, ``status`` and ``metrics``. ``candidates`` is an optional cached list of
    ``(fingerprint, params)`` pairs for a finite space.
    """
    remaining = campaign["budget"] - len(attempts)
    time_left = campaign.get("deadline_epoch", math.inf) - now
    verify_seconds = campaign["verify_seconds"]
    if remaining <= 0 or time_left < verify_seconds:
        return None
    tried = {(fingerprint(row["params"]), row["phase"]) for row in attempts}
    screened = campaign.get("screen", False)
    phase = "screen" if screened else "verify"
    known = [row for row in attempts if row["status"] == "passed" and row["phase"] == phase]
    ready = []
    if screened:
        counts = Counter(row["phase"] for row in attempts)
        ready = [row for row in known if (fingerprint(row["params"]), "verify") not in tried]
        reserve = max(1, campaign["budget"] // 4)
        if ready and (not counts["verify"] or remaining <= reserve or
                      time_left < campaign["seconds"] + verify_seconds):
            values = [vector(campaign, row["metrics"]) for row in ready]
            top = min(frontier(values), key=lambda index: score(campaign, ready[index]["metrics"]))
            return ready[top]["params"], "verify"
        if (remaining <= reserve and (ready or remaining == 1)) or time_left < campaign["seconds"] + verify_seconds:
            return None
    if candidates is None and enumerable(campaign):
        candidates = candidate_list(campaign)
    available = None if candidates is None else [
        (key, params) for key, params in candidates if (key, phase) not in tried]
    if available == []:
        if ready:
            return min(ready, key=lambda row: score(campaign, row["metrics"]))["params"], "verify"
        return None
    for params in campaign.get("seeds", []):
        if (fingerprint(params), phase) not in tried:
            return params, phase
    rng = random.Random(campaign.get("seed", 0) + len(attempts))
    policy = campaign.get("policy", "auto")
    if policy == "grid":
        return available[0][1], phase
    if policy == "random":
        return _random(campaign, available, tried, phase, rng), phase
    if policy == "adaptive":
        return _adaptive(campaign, attempts, known, available, rng), phase
    return tpe(campaign, attempts, phase, available, tried, rng), phase


def _random(campaign, available, tried, phase, rng):
    if available is not None:
        return rng.choice(available)[1]
    for _ in range(1000):
        params = sample(campaign, rng)
        if (fingerprint(params), phase) not in tried:
            return params
    raise ValueError("Could not sample an untried configuration")


def _distance(dims, left, right):
    total = 0.0
    for dimension in dims:
        a, b = left[dimension.name], right[dimension.name]
        if dimension.ordered:
            total += abs(dimension.to_unit(a) - dimension.to_unit(b))
        else:
            total += encode(a) != encode(b)
    return total / max(1, len(dims))


def _adaptive(campaign, attempts, known, available, rng):
    """The original heuristic: stay near Pareto leaders, away from previous attempts."""
    if available is None:
        available = [(None, sample(campaign, rng)) for _ in range(384)]
    if not known or len(attempts) % 4 == 0:
        return rng.choice(available)[1]
    dims = dimensions(campaign)
    values = [vector(campaign, row["metrics"]) for row in known]
    leaders = [known[index]["params"] for index in frontier(values)]
    sampled = rng.sample(available, min(384, len(available)))

    def rank(candidate):
        nearby = min(_distance(dims, candidate, leader) for leader in leaders)
        novelty = min(_distance(dims, candidate, row["params"]) for row in attempts)
        return nearby - 0.40 * novelty

    return min((params for _, params in sampled), key=rank)


def _normal_cdf(value):
    return .5 * (1 + math.erf(value / math.sqrt(2)))


def _reflect(unit):
    """Fold a perturbed unit value back into [0, 1] instead of piling it onto a bound."""
    unit = abs(unit) % 2
    return 2 - unit if unit > 1 else unit


class _Density:
    """Product of per-dimension Parzen estimators over a set of configurations.

    Ordered dimensions use one truncated Gaussian per observation whose width is the
    larger gap to its neighbours, so clustered observations get narrow kernels.
    """

    def __init__(self, dims, points, floor=.01, prior=1.0):
        self.dims, self.points, self.prior = dims, points, prior
        self.kernels, self.counts = {}, {}
        for dimension in dims:
            if not dimension.ordered:
                self.counts[dimension.name] = Counter(encode(point[dimension.name]) for point in points)
                continue
            centers = sorted(dimension.to_unit(point[dimension.name]) for point in points)
            edges = [0.0] + centers + [1.0]
            kernels = []
            for index, center in enumerate(centers, 1):
                sigma = min(1.0, max(floor, edges[index] - edges[index - 1], edges[index + 1] - edges[index]))
                mass = _normal_cdf((1 - center) / sigma) - _normal_cdf(-center / sigma)
                kernels.append((center, sigma, mass))
            self.kernels[dimension.name] = kernels

    def log_pdf(self, params):
        total, count = 0.0, len(self.points)
        for dimension in self.dims:
            value = params[dimension.name]
            if dimension.ordered:
                unit = dimension.to_unit(value)
                mixture = sum(math.exp(-.5 * ((unit - center) / sigma) ** 2) / (sigma * mass)
                              for center, sigma, mass in self.kernels[dimension.name]) / math.sqrt(2 * math.pi)
                density = (self.prior + mixture) / (self.prior + count)
            else:
                density = (self.prior + self.counts[dimension.name][encode(value)]) / (
                    self.prior * dimension.count() + count)
            total += math.log(max(density, 1e-300))
        return total

    def sample(self, rng):
        params = {}
        count = len(self.points)
        for dimension in self.dims:
            if count == 0 or rng.random() < self.prior / (self.prior + count):
                params[dimension.name] = dimension.sample(rng)
            elif dimension.ordered:
                center, sigma, _ = rng.choice(self.kernels[dimension.name])
                params[dimension.name] = dimension.from_unit(_reflect(center + rng.gauss(0, sigma)))
            else:
                params[dimension.name] = rng.choice(self.points)[dimension.name]
        return params


def tpe(campaign, attempts, phase, available, tried, rng):
    """Tree-structured Parzen Estimator with failure awareness and pending-trial repulsion."""
    options = campaign.get("search", {})
    dims = dimensions(campaign)
    startup = options.get("startup", max(6, min(16, 2 * len(dims))))
    explore = options.get("explore", .05)
    gamma = options.get("gamma", .25)
    rows = [row for row in attempts if row["phase"] == phase]
    passed, scores, vectors, bad = [], [], [], []
    for row in rows:
        if row["status"] == "passed":
            try:
                vectors.append(vector(campaign, row["metrics"]))
                scores.append(score(campaign, row["metrics"]))
                passed.append(row["params"])
                continue
            except (ValueError, AttributeError):
                pass
        # Failed, infeasible and pending trials all count against their neighbourhood.
        bad.append(row["params"])
    finished = sum(row["status"] not in ("queued", "running") for row in rows)
    if len(passed) < 2 or finished < startup or rng.random() < explore:
        return _space_filling(campaign, dims, attempts, available, tried, phase, rng)
    if len(vectors[0]) > 1 and len(vectors) <= 400:
        ranks = pareto_ranks(vectors)
        order = sorted(range(len(passed)), key=lambda index: (ranks[index], scores[index]))
    else:
        order = sorted(range(len(passed)), key=lambda index: scores[index])
    keep = max(1, math.ceil(gamma * len(passed)))
    good = [passed[index] for index in order[:keep]]
    bad = [passed[index] for index in order[keep:]] + bad
    # The narrowest kernel shrinks as evidence accumulates, from wide exploration to fine refinement.
    floor = 1 / min(100, len(passed) + 1)
    # Bound the model's cost on long campaigns: the best 100 and a sample of 300 others.
    bad = bad if len(bad) <= 300 else rng.sample(bad, 300)
    good_density, bad_density = _Density(dims, good[:100], floor), _Density(dims, bad, floor)
    local = rng.random() < options.get("local", .6)
    if local:
        # Trust-region step around the best configuration. The region halves after every few
        # trials without improvement and reopens once it is exhausted.
        best_index = min(range(len(scores)), key=scores.__getitem__)
        finished_rows = [row for row in rows if row["status"] not in ("queued", "running")]
        position = next((index for index, row in enumerate(finished_rows) if row["params"] == passed[best_index]), 0)
        stall = len(finished_rows) - 1 - position
        halvings = (stall // max(2, len(dims))) % 6
        radius = .25 * .5 ** halvings
        pool = [_perturb(dims, passed[best_index], radius, rng) for _ in range(96)]
        if available is not None:
            allowed = {key for key, _ in available}
            pool = [params for params in pool if fingerprint(params) in allowed]
    elif available is not None:
        pool = [params for _, params in (available if len(available) <= 512 else rng.sample(available, 512))]
    else:
        pool = [good_density.sample(rng) for _ in range(192)] + [sample(campaign, rng) for _ in range(64)]
    pool = [params for params in pool if (fingerprint(params), phase) not in tried]
    if not pool:
        if available:
            pool = [params for _, params in rng.sample(available, min(1024, len(available)))]
        else:
            return _random(campaign, None, tried, phase, rng)
    def acquisition(params):
        return good_density.log_pdf(params) - bad_density.log_pdf(params)

    if local:
        # The model only vetoes: drop the half it rates worst (near failures and poor trials),
        # then move randomly inside the trust region. Greedy picks stall in higher dimensions.
        ranked = sorted(pool, key=acquisition, reverse=True)
        return rng.choice(ranked[:max(1, len(ranked) // 2)])
    return max(pool, key=acquisition)


def _perturb(dims, params, radius, rng):
    """A local move around the incumbent: nudge ordered values, sometimes switch a choice."""
    moved = dict(params)
    rate = min(1.0, 2 / len(dims))
    for dimension in dims:
        if rng.random() >= rate:
            continue
        if dimension.ordered:
            moved[dimension.name] = dimension.from_unit(_reflect(dimension.to_unit(params[dimension.name]) +
                                                                 rng.gauss(0, radius)))
        elif dimension.count() > 1:
            moved[dimension.name] = rng.choice(dimension.values)
    return moved


def _space_filling(campaign, dims, attempts, available, tried, phase, rng):
    """Pick the candidate farthest from everything tried so far (maximin sampling)."""
    if available is not None:
        pool = [params for _, params in rng.sample(available, min(64, len(available)))]
    else:
        pool = [params for params in (sample(campaign, rng) for _ in range(64))
                if (fingerprint(params), phase) not in tried]
        if not pool:
            return _random(campaign, None, tried, phase, rng)
    previous = [row["params"] for row in attempts]
    if not previous:
        return pool[0]
    return max(pool, key=lambda params: min(_distance(dims, params, other) for other in previous))
