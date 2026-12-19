import hashlib
import io
import json
import os
import sys
import tarfile
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import runpy
from protocol import Client, server
from search import load_campaign
from store import Store
from telemetry import Sampler
from worker import Worker


ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples/vlsi-ppa/evaluator.py"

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


FIXTURE_EVALUATOR = """
import json
import os
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

example, source, flow, request = map(Path, sys.argv[1:])
entry = runpy.run_path(str(example))["main"]

def reference_cycles(need_sim, overlapped):
    assert not need_sim and not overlapped
    assert (source / "gls-passed").is_file(), "PPA read before gate-level simulation"
    return [20, 30]

course = SimpleNamespace(
    TESTS=["tests/public", "tests/regress", "tests/ppa"],
    clock_period=lambda run: json.loads((run / "resolved.json").read_text())["CLOCK_PERIOD"],
    flow_checks=lambda metrics: ({"drc": 0}, metrics["clean"]),
    ref_cycles=reference_cycles,
    ppa=lambda metrics, cycles: {"time_ms": metrics["CLOCK_PERIOD"] * sum(cycles)},
)
tooling = (source, source, dict(os.environ), lambda argv: [sys.executable, str(flow), *argv],
           {"fixture": "yes"})
entry.__globals__.update(preflight=lambda *_: tooling, stage_source=lambda *_: (source, course),
                         oom_counter=lambda: None)
entry([str(request)])
"""


class EvaluatorTests(unittest.TestCase):
    def test_reference_cycles_accept_legacy_and_reject_unknown_signatures(self):
        reader = runpy.run_path(str(EXAMPLE))["reference_cycle_reader"]
        calls = []

        def legacy(need_sim):
            calls.append(need_sim)
            return [3511, 17182]

        self.assertEqual(reader(SimpleNamespace(ref_cycles=legacy))(), [3511, 17182])
        self.assertEqual(calls, [False])
        with self.assertRaisesRegex(RuntimeError, "Unsupported accelerator reference-cycle API"):
            reader(SimpleNamespace(ref_cycles=lambda first, second: None))

    def test_verified_ppa_result_handoff_reaches_coordinator(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            folder = Path(temp)
            source = folder / "source"
            for child in ("scripts", "config"):
                (source / child).mkdir(parents=True, exist_ok=True)
            (source / "config/config.json").write_text('{"CLOCK_PERIOD": 25, "design": "fixture"}')
            for child in ("fix_sram_lib", "run_unit"):
                (source / "scripts" / (child + ".py")).write_text("pass\n")
            (source / "scripts/sim.py").write_text(
                "import sys\nfrom pathlib import Path\n"
                "if '--gls' in sys.argv:\n"
                "    assert Path(sys.argv[sys.argv.index('--gls') + 1]).is_file()\n"
                "    Path('gls-passed').touch()\n")
            stub = folder / "flow.py"
            stub.write_text(FAKE_FLOW)
            wrapper = folder / "fixture_evaluator.py"
            wrapper.write_text(FIXTURE_EVALUATOR)
            campaign = load_campaign(ROOT / "campaigns/mock.json")
            campaign.update(adapter="ppa", screen=False, budget=1, settings={"revision": "fixture-revision"},
                            space={"CLOCK_PERIOD": [21], "geometry": ["compact"]}, seeds=[],
                            objectives={"time_ms": {"direction": "min", "scale": 1}})
            store = Store(folder / "campaign.sqlite", campaign)
            device, token = store.enroll("fixture worker")
            store.setting("paused", False)
            health = {"adapters": ["ppa"], "threads": 2, "memory_free_mb": 256, "disk_free_mb": 256}
            with server(store, port=0) as http:
                listener = threading.Thread(target=http.serve_forever)
                listener.start()
                try:
                    client = Client(f"http://127.0.0.1:{http.server_port}", f"{device}.{token}")
                    worker = Worker(client, folder / "spool", {
                        "ppa": [sys.executable, str(wrapper), str(EXAMPLE), str(source), str(stub)]})
                    offer = client.call("poll", health=health, leases=[], pending_reports=[], saved_tests=[])["offer"]
                    lease = offer["lease"]
                    worker.launch(offer)
                    process, _, _ = worker.jobs[lease]
                    attempt = worker.root / lease
                    try:
                        code = process.wait(timeout=15)
                        self.assertEqual(code, 0, (attempt / "output.log").read_text(errors="replace"))
                    finally:
                        if process.poll() is None:
                            worker.interrupt(lease, "interrupted", "test cleanup")
                    self.assertTrue((attempt / "result.json").is_file())
                    worker.reap()
                    worker.report(attempt)
                finally:
                    http.shutdown()
                    listener.join()
            outcome = json.loads((attempt / "result.json").read_bytes())
            self.assertEqual(outcome["status"], "passed")
            self.assertTrue(outcome["validated"])
            self.assertEqual(outcome["metrics"], {"time_ms": 1050})
            self.assertEqual(json.loads((attempt / "ack.json").read_bytes()), {"accepted": True, "status": "passed"})
            self.assertEqual(store.snapshot()[3]["attempt"], lease)
            archive = attempt / "artifact.tar.gz"
            self.assertEqual(hashlib.sha256(archive.read_bytes()).hexdigest(), outcome["artifact_sha"])
            received = io.BytesIO()
            store.evidence(lease, "artifact", received)
            self.assertEqual(received.getvalue(), archive.read_bytes())
            received.seek(0)
            with tarfile.open(fileobj=received) as bundle:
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
