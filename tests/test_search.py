"""Search spaces, proposal policies, constraints, GPU pinning and the evaluator SDK."""
import hashlib
import json
import math
import random
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from benchmark import objectives as two_basin  # noqa: E402
from search import (baseline_score, contains, dimensions, fingerprint, load_campaign, propose, sample, score, space_size,  # noqa: E402
                    validate_campaign)
from store import Store  # noqa: E402
from trialfleet_sdk import run  # noqa: E402
from worker import Worker  # noqa: E402

BASE = {"adapter": "test", "objectives": {"loss": {"direction": "min", "scale": 1}},
        "seconds": 1, "memory_mb": 1, "disk_mb": 1, "budget": 30}


def campaign(**changes):
    return validate_campaign(json.loads(json.dumps(BASE | changes)))


class BaselineTests(unittest.TestCase):
    def test_reference_can_be_outside_the_search_space(self):
        probe = load_campaign(ROOT / "campaigns/ppa-clock-probe.json")
        self.assertNotIn(25, probe["space"]["CLOCK_PERIOD"])
        self.assertEqual(baseline_score(probe), 1)
        measured = {"time_ms": .25661, "area_mm2": .96161, "energy_uJ": 7.3533}
        self.assertAlmostEqual(score(probe, measured), .9201, places=4)
        probe["baseline_metrics"] = measured
        self.assertAlmostEqual(baseline_score(probe), .9201, places=4)

    def test_missing_reference_uses_a_verified_first_seed(self):
        config = campaign(space={"value": [1, 2]}, seeds=[{"value": 1}])
        self.assertIsNone(baseline_score(config, [{"params": {"value": 2}, "metrics": {"loss": 1}}]))
        self.assertEqual(baseline_score(config, [{"params": {"value": 1}, "metrics": {"loss": 3}}]), 3)


def optimise(config, evaluate, budget):
    attempts = []
    for _ in range(budget):
        proposal = propose(config, attempts, 0)
        if proposal is None:
            break
        params, phase = proposal
        status, metrics = evaluate(params)
        attempts.append({"params": params, "phase": phase, "status": status, "metrics": metrics})
    return attempts


class SpaceTests(unittest.TestCase):
    def test_mixed_dimensions_sample_inside_their_bounds(self):
        config = campaign(space={
            "lr": {"type": "float", "low": 1e-5, "high": 1e-1, "log": True},
            "layers": {"type": "int", "low": 2, "high": 10, "step": 2},
            "act": ["relu", "gelu"], "batch": [32, 64, 128]})
        self.assertEqual(space_size(config), math.inf)
        rng = random.Random(3)
        draws = [sample(config, rng) for _ in range(400)]
        self.assertTrue(all(contains(config, params) for params in draws))
        self.assertEqual({params["layers"] for params in draws}, {2, 4, 6, 8, 10})
        # Log sampling spreads evenly across decades instead of crowding the top one.
        decades = {math.floor(math.log10(params["lr"])) for params in draws}
        self.assertEqual(decades, {-5, -4, -3, -2})
        self.assertFalse(contains(config, dict(draws[0], layers=3)))
        self.assertFalse(contains(config, dict(draws[0], act="tanh")))
        self.assertFalse(contains(config, {"lr": .01}))

    def test_invalid_campaigns_are_rejected_with_a_reason(self):
        cases = [({"space": {"x": {"type": "float", "low": 0, "high": 0}}}, "low < high"),
                 ({"space": {"x": {"type": "float", "low": 0, "high": 1, "log": True}}}, "low > 0"),
                 ({"space": {"x": [1, 1]}}, "distinct"),
                 ({"space": {"x": {"type": "float", "low": 0, "high": 1}}, "policy": "grid"}, "Grid"),
                 ({"space": {"x": [1, 2]}, "policy": "bayes"}, "Unknown policy"),
                 ({"space": {"x": [1, 2]}, "seeds": [{"x": 3}]}, "seed"),
                 ({"space": {"x": [1, 2]}, "constraints": {"loss": {}}}, "Constraint"),
                 ({"space": {"x": [1, 2]}, "objectives": {"loss": {"direction": "min", "scale": 1,
                                                                    "weight": 0}}}, "weight"),
                 ({"space": {"x": [1, 2]}, "score_label": ""}, "score_label")]
        for changes, message in cases:
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                campaign(**changes)

    def test_weighted_score_and_existing_campaigns_still_load(self):
        config = campaign(space={"x": [1]}, objectives={
            "accuracy": {"direction": "max", "scale": .1, "weight": 3},
            "seconds": {"direction": "min", "scale": 10, "weight": 1}})
        self.assertAlmostEqual(score(config, {"accuracy": .9, "seconds": 20}), (3 * -9 + 2) / 4)
        from search import load_campaign
        manifests = [path for path in [*ROOT.glob("campaigns/*.json"), *ROOT.glob("examples/*/campaign*.json")]
                     if "space" in json.loads(path.read_text())]
        self.assertGreaterEqual(len(manifests), 6)
        for path in manifests:
            with self.subTest(path.name):
                self.assertTrue(dimensions(load_campaign(path)))


class PolicyTests(unittest.TestCase):
    def two_basin_hits(self, policy, seeds=24, budget=32):
        hits = 0
        for seed in range(seeds):
            config = campaign(space={"x": list(range(16)), "y": list(range(16))}, budget=budget, policy=policy,
                              seed=seed * 1000, objectives={"loss": {"direction": "min", "scale": 1},
                                                            "latency": {"direction": "min", "scale": 2}})
            attempts = optimise(config, lambda p: ("passed", two_basin(**p)), budget)
            hits += any(row["metrics"]["loss"] == 1 for row in attempts)
        return hits

    def test_tpe_escapes_the_deceptive_basin_where_random_and_grid_do_not(self):
        tpe, random_hits = self.two_basin_hits("auto"), self.two_basin_hits("random")
        self.assertGreaterEqual(tpe, 22)
        self.assertLess(random_hits, tpe // 2)
        self.assertEqual(self.two_basin_hits("grid", seeds=1), 0)

    def test_tpe_beats_random_on_a_continuous_function(self):
        branin = (lambda p: (p["y"] - 5.1 / (4 * math.pi ** 2) * p["x"] ** 2 + 5 / math.pi * p["x"] - 6) ** 2 +
                  10 * (1 - 1 / (8 * math.pi)) * math.cos(p["x"]) + 10 - .397887)
        results = {}
        for policy in ("tpe", "random"):
            best = []
            for seed in range(8):
                config = campaign(space={"x": {"type": "float", "low": -5, "high": 10},
                                         "y": {"type": "float", "low": 0, "high": 15}},
                                  budget=40, policy=policy, seed=seed * 1000)
                attempts = optimise(config, lambda p: ("passed", {"loss": branin(p)}), 40)
                best.append(min(row["metrics"]["loss"] for row in attempts))
            results[policy] = sorted(best)[len(best) // 2]
        self.assertLess(results["tpe"], .2)
        self.assertLess(results["tpe"], results["random"] / 3)

    def test_failures_teach_tpe_to_avoid_an_infeasible_region(self):
        def evaluate(p):
            if p["x"] > .4:  # e.g. timing never closes, or training diverges
                return "failed", {}
            return "passed", {"loss": (p["x"] - .3) ** 2 + (p["y"] - .5) ** 2}

        wasted = {}
        for policy in ("tpe", "random"):
            failures = 0
            for seed in range(6):
                config = campaign(space={"x": {"type": "float", "low": 0, "high": 1},
                                         "y": {"type": "float", "low": 0, "high": 1}},
                                  budget=40, policy=policy, seed=seed * 1000)
                failures += sum(row["status"] == "failed" for row in optimise(config, evaluate, 40))
            wasted[policy] = failures
        self.assertLess(wasted["tpe"], wasted["random"] * .6)

    def test_pending_trials_spread_parallel_proposals(self):
        config = campaign(space={"x": {"type": "float", "low": 0, "high": 1}}, budget=40, policy="tpe")
        attempts = optimise(config, lambda p: ("passed", {"loss": (p["x"] - .5) ** 2}), 16)
        for _ in range(4):  # four workers ask before any result returns
            params, phase = propose(config, attempts, 0)
            attempts.append({"params": params, "phase": phase, "status": "running", "metrics": {}})
        pending = sorted(row["params"]["x"] for row in attempts[-4:])
        self.assertEqual(len(set(pending)), 4)

    def test_budget_covering_a_finite_space_evaluates_every_point(self):
        config = campaign(space={"a": [1, 2, 3], "b": ["p", "q"]}, budget=10)
        attempts = optimise(config, lambda p: ("passed", {"loss": p["a"]}), 10)
        self.assertEqual(len(attempts), 6)
        self.assertEqual(len({fingerprint(row["params"]) for row in attempts}), 6)


class ConstraintAndGpuTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_constraint_violations_fail_and_never_become_best(self):
        config = campaign(space={"x": [1, 2]}, budget=2, attempts=1, require_artifact=False,
                          objectives={"accuracy": {"direction": "max", "scale": 1}},
                          constraints={"latency_ms": {"max": 10}})
        store = Store(self.root / "c.sqlite", config, lambda: 1000)
        device, _ = store.enroll("w")
        store.setting("paused", False)
        health = {"adapters": ["test"], "limit": 2, "threads": 1, "memory_free_mb": 9, "disk_free_mb": 9}
        first = store.poll(device, health, [])["offer"]
        reply = store.finish(device, first["lease"], {"status": "passed", "validated": True,
                                                      "metrics": {"accuracy": .99, "latency_ms": 25}})
        self.assertEqual(reply["status"], "failed")
        self.assertIn("Constraint violated", store.outcome(first["lease"])["result"]["reason"])
        second = store.poll(device, health, [])["offer"]
        store.finish(device, second["lease"], {"status": "passed", "validated": True,
                                               "metrics": {"accuracy": .9, "latency_ms": 5}})
        self.assertEqual(store.snapshot()[3]["attempt"], second["lease"])

    def test_gpu_trials_wait_for_a_free_gpu_and_receive_their_own_device(self):
        config = campaign(space={"x": [1, 2, 3]}, budget=3, gpus=1, require_artifact=False)
        store = Store(self.root / "g.sqlite", config, lambda: 1000)
        device, _ = store.enroll("gpu-box")
        store.setting("paused", False)
        health = {"adapters": ["test"], "limit": 4, "threads": 4, "memory_free_mb": 9, "disk_free_mb": 9,
                  "gpus": [{"name": "A"}, {"name": "B"}], "gpu_slots_free": 0}
        self.assertIsNone(store.poll(device, health, [])["offer"])
        offer = store.poll(device, dict(health, gpu_slots_free=1), [])["offer"]
        self.assertEqual(offer["gpus"], 1)

        command = [sys.executable, "-c", (
            "import json, os, sys; from pathlib import Path; request = Path(sys.argv[-1]); "
            "data = json.loads(request.read_text()); "
            "request.with_name('result.json').write_text(json.dumps({'status': 'passed', 'validated': True, "
            "'metrics': {'loss': 1}, 'cuda': os.environ.get('CUDA_VISIBLE_DEVICES'), 'ids': data['gpu_ids']}))")]
        worker = Worker(None, self.root / "spool", {"test": command}, limit=4, gpu_ids=[0, 1])
        worker.health = {"gpus": health["gpus"]}
        launched = []
        for index in range(2):
            lease = dict(offer, lease=f"lease{index}", timeout=30)
            worker.launch(lease)
            launched.append(lease["lease"])
        self.assertEqual(worker.free_gpus(), [])
        with self.assertRaisesRegex(RuntimeError, "GPU"):
            worker.launch(dict(offer, lease="lease2", timeout=30))
        deadline = time.monotonic() + 30
        while worker.jobs and time.monotonic() < deadline:
            worker.reap()
            time.sleep(.1)
        seen = [json.loads((self.root / "spool" / lease / "result.json").read_text()) for lease in launched]
        self.assertEqual(sorted(row["cuda"] for row in seen), ["0", "1"])
        self.assertEqual(sorted(row["ids"][0] for row in seen), [0, 1])
        self.assertEqual(worker.free_gpus(), [0, 1])


class SdkTests(unittest.TestCase):
    def call(self, evaluate, phase="verify"):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(folder, ignore_errors=True))
        request = folder / "request.json"
        request.write_text(json.dumps({"params": {"x": 2}, "settings": {}, "phase": phase, "threads": 1,
                                       "gpu_ids": [], "timeout": 5}))
        run(evaluate, [str(request)])
        return folder, json.loads((folder / "result.json").read_text())

    def test_results_artifacts_and_failure_classes(self):
        def good(trial):
            (trial.folder / "model.txt").write_text("weights")
            trial.add_artifact("model.txt")
            trial.report(dataset="v1")
            return {"loss": trial.params["x"] / 4}

        folder, result = self.call(good)
        self.assertEqual((result["status"], result["metrics"], result["validated"], result["dataset"]),
                         ("passed", {"loss": .5}, True, "v1"))
        digest = hashlib.sha256((folder / "artifact.tar.gz").read_bytes()).hexdigest()
        self.assertEqual(result["artifact_sha"], digest)
        with tarfile.open(folder / "artifact.tar.gz") as bundle:
            self.assertEqual(bundle.getnames(), ["model.txt"])
        self.assertFalse(self.call(good, phase="screen")[1]["validated"])

        def oom(trial):
            raise RuntimeError("CUDA error: out of memory")

        def broken(trial):
            trial.environment("dataset missing")

        def wrong(trial):
            trial.check(False, "accuracy regression")

        def nan(trial):
            return {"loss": float("nan")}

        for evaluate, status, reason in ((oom, "oom", "out of memory"), (broken, "environment", "dataset"),
                                         (wrong, "failed", "regression"), (nan, "failed", "finite")):
            with self.subTest(status):
                result = self.call(evaluate)[1]
                self.assertEqual(result["status"], status)
                self.assertIn(reason, result["reason"])


if __name__ == "__main__":
    unittest.main()
