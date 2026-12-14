import hashlib
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import worker_app
from desktop_updates import available_update
from protocol import server
from search import load_campaign
from store import Store
from worker_app import attempt_rows, best_local, launch_worker, safe_read, tail

ROOT = Path(__file__).resolve().parents[1]


class DesktopTests(unittest.TestCase):
    def test_local_policy_uses_configured_candidates_and_cannot_repeat_a_trial(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            config = load_campaign(ROOT / "campaigns/mock.json")
            config["screen"] = False
            store = Store(Path(directory) / "campaign.sqlite", config,
                          policy=lambda campaign, trials, now, candidates: (candidates[-1][1], "verify"))
            first, _ = store.enroll("first worker")
            second, _ = store.enroll("second worker")
            store.setting("paused", False)
            health = dict(adapters=["mock"], memory_free_mb=512, disk_free_mb=512)
            offer = store.poll(first, health, [])["offer"]
            self.assertEqual(offer["params"], {"x": 3, "y": 2})
            with self.assertRaisesRegex(ValueError, "already been tried"):
                store.poll(second, health, [])

    def test_release_feed_selects_app_and_platform(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            checksum = hashlib.sha256(b"package").hexdigest()
            (folder / "releases.json").write_text(json.dumps({
                "version": "0.2.0",
                "downloads": [{"app": "worker", "platform": "linux-x64",
                               "url": "downloads/worker.tar.gz", "sha256": checksum}],
            }))

            class QuietHandler(SimpleHTTPRequestHandler):
                def log_message(self, *_args):
                    pass

            with ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=directory)) as http:
                thread = threading.Thread(target=http.serve_forever, daemon=True)
                thread.start()
                try:
                    origin = f"http://127.0.0.1:{http.server_port}"
                    feed = origin + "/releases.json"
                    self.assertEqual(available_update(feed, "worker", "0.1.0", "linux-x64"),
                                     ("0.2.0", origin + "/downloads/worker.tar.gz", checksum))
                    self.assertIsNone(available_update(feed, "worker", "0.2.0", "linux-x64"))
                    with self.assertRaisesRegex(ValueError, "no package"):
                        available_update(feed, "coordinator", "0.1.0", "linux-x64")
                finally:
                    http.shutdown()
                    thread.join()

    def test_worker_launch_status_logs_and_verified_best(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            folder = Path(directory)
            config = load_campaign(ROOT / "campaigns/mock.json")
            config.update(screen=False, budget=1)
            store = Store(folder / "campaign.sqlite", config, workers_path=folder / "workers.sqlite")
            device, token = store.enroll("Desktop worker")
            credential = folder / "device.token"
            credential.write_text(f"{device}.{token}\n")
            store.setting("paused", False)
            with server(store, port=0) as http:
                thread = threading.Thread(target=http.serve_forever, daemon=True)
                thread.start()
                settings = {
                    "mode": "Mock", "slots": "1", "threads": "2", "ca": "", "repo": "", "state": "",
                    "credential": str(credential), "endpoint": f"http://127.0.0.1:{http.server_port}",
                }
                engine = os.environ.get("TRIALFLEET_TEST_WORKER_ENGINE")
                command = [str(Path(engine).resolve()), "worker"] if engine else worker_app.worker_command()
                with patch("worker_app.worker_command", return_value=command):
                    process, root, service_log, key = launch_worker(settings, folder, "fixture")
                try:
                    until = time.monotonic() + 15
                    rows = []
                    while time.monotonic() < until and process.poll() is None:
                        status = safe_read(root / (key + ".json"))
                        rows = attempt_rows(root, status.get("active", []))
                        if rows and rows[0][1] == "passed":
                            break
                        time.sleep(.1)
                    self.assertTrue(rows and rows[0][1] == "passed", tail(service_log))
                    self.assertEqual(status["state"], "Online")
                    self.assertGreater(status["health"]["cpus"], 0)
                    self.assertIn("Evaluated", tail(rows[0][0].parent / "output.log"))
                    self.assertIn("Trial 1", best_local(rows))
                finally:
                    (root / (key + ".stop")).touch()
                    try:
                        process.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                    http.shutdown()
                    thread.join()


if __name__ == "__main__":
    unittest.main()
