import hashlib
import json
import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import runpy
from telemetry import Sampler


EXAMPLE = Path(__file__).resolve().parents[1] / 'examples/vlsi-ppa/evaluator.py'

FAKE_FLOW = """
import json
import sys
from pathlib import Path

config = json.loads(Path(sys.argv[1]).read_text())
tag = sys.argv[sys.argv.index('--run-tag') + 1]
run = Path('config/runs') / tag
netlist = run / 'final/nl/conv_accel.nl.v'
netlist.parent.mkdir(parents=True)
netlist.write_text('test netlist')
(run / 'resolved.json').write_text(json.dumps(config))
(run / 'final/metrics.json').write_text(json.dumps({'clean': True}))
"""


class EvaluatorTests(unittest.TestCase):
    def test_verified_ppa_worker_packages_exact_config_signoff_and_netlist(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            folder = Path(temp)
            source = folder / "source"
            for child in ("scripts", "config"):
                (source / child).mkdir(parents=True, exist_ok=True)
            (source / "config/config.json").write_text('{"CLOCK_PERIOD": 25, "design": "fixture"}')
            for child in ("fix_sram_lib", "run_unit", "sim"):
                (source / "scripts" / (child + ".py")).write_text("pass\n")
            stub = folder / "flow.py"
            stub.write_text(FAKE_FLOW)
            course = SimpleNamespace(TESTS=["tests/public", "tests/regress", "tests/ppa"],
                                     clock_period=lambda path: json.loads((path / "resolved.json").read_text())
                                     ["CLOCK_PERIOD"], flow_checks=lambda metrics: ({"drc": 0}, metrics["clean"]),
                                     ref_cycles=lambda _: [20, 30],
                                     ppa=lambda metrics, cycles: {"time_ms": metrics["CLOCK_PERIOD"] * sum(cycles)})
            request = {"settings": {"revision": "123"}, "params": {"CLOCK_PERIOD": 21, "geometry": "compact"},
                       "phase": "verify", "lease": "mock-fixture", "threads": 2}
            tooling = (folder, folder, dict(os.environ), lambda argv: [sys.executable, str(stub), *argv],
                       {"fixture": "yes"})
            evaluate = runpy.run_path(str(EXAMPLE))["ppa"]
            with patch.dict(evaluate.__globals__, {"preflight": lambda *_: tooling,
                                                    "stage_source": lambda *_: (source, course),
                                                    "oom_counter": lambda: None}):
                outcome = evaluate(request, folder)
            self.assertEqual(outcome["status"], "passed")
            self.assertTrue(outcome["validated"])
            self.assertEqual(outcome["metrics"], {"time_ms": 1050})
            archive = folder / "artifact.tar.gz"
            self.assertEqual(hashlib.sha256(archive.read_bytes()).hexdigest(), outcome["artifact_sha"])
            with tarfile.open(archive) as bundle:
                self.assertIn("final/nl/conv_accel.nl.v", bundle.getnames())
                config = json.load(bundle.extractfile("config/config.json"))
            self.assertEqual(config["CLOCK_PERIOD"], 21)
            self.assertEqual(config["DIE_AREA"], [0, 0, 1170, 1316])

    def test_resource_sample_handles_absent_gpu_and_optional_process_counters(self):
        with tempfile.TemporaryDirectory() as temp, patch("telemetry.nvidia_query", return_value=None):
            result = Sampler().sample(temp, {"local": os.getpid()}, ["ppa"], 1, 2)
        self.assertGreater(result["cpus"], 0)
        self.assertGreater(result["memory_total_mb"], 0)
        self.assertGreater(result["disk_total_mb"], 0)
        self.assertEqual(result["gpus"], [])
        self.assertIn("local", result["processes"])


if __name__ == "__main__":
    unittest.main()
