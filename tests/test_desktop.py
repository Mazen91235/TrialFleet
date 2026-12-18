import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

import worker_app
from desktop_updates import available_update
from internet_tunnel import InternetTunnel, QUICK_URL, ready as internet_origin_ready
from protocol import server
from reporting import coordinator_reporting
from search import load_campaign
from store import Store
from worker_app import attempt_rows, best_local, launch_worker, local_attempt, safe_read, tail
from worker import Worker, cleanup_run

ROOT = Path(__file__).resolve().parents[1]


class DesktopTests(unittest.TestCase):
    def test_evidence_transfer_retries_with_a_smaller_chunk_from_the_acknowledged_offset(self):
        client = Mock()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            worker = Worker(client, root, {})
            lease = root / "attempt"
            lease.mkdir()
            archive = lease / "artifact.tar.gz"
            archive.write_bytes(b"x" * (1024**2 + 10))
            (lease / "artifact-offset.json").write_text("10")
            client.chunk.side_effect = [TimeoutError(), {"offset": 524298, "closed": False}]
            with self.assertRaises(TimeoutError):
                worker.upload(lease, "artifact", archive, cap=1)
            self.assertEqual((lease / "artifact-offset.json").read_text(), "10")
            self.assertFalse(worker.upload(lease, "artifact", archive, cap=1))
            self.assertEqual([(call.args[2], len(call.args[3])) for call in client.chunk.call_args_list],
                             [(10, 1024**2), (10, 512 * 1024)])
            self.assertEqual((lease / "artifact-offset.json").read_text(), "524298")

    def test_discovered_address_resets_chunk_tuning_and_keeps_upload_offset(self):
        client, discovery = Mock(), Mock()
        client.endpoint = "https://bridge.app.lhr.life"
        discovery.lookup.return_value = "https://primary.trycloudflare.com"
        client.chunk.return_value = {"offset": 1048586, "closed": False}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            worker = Worker(client, root, {}, discovery=discovery)
            folder = root / "lease"
            folder.mkdir()
            archive = folder / "artifact.tar.gz"
            archive.write_bytes(b"x" * (2 * 1024**2))
            (folder / "artifact-offset.json").write_text("10")
            worker.evidence_chunk_sizes[(folder.name, "artifact")] = 8192
            self.assertTrue(worker.discover_endpoint())
            self.assertFalse(worker.upload(folder, "artifact", archive, cap=1))
            self.assertEqual((client.chunk.call_args.args[2], len(client.chunk.call_args.args[3])), (10, 1024**2))

    def test_local_attempt_shows_live_details_then_late_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / "request.json").write_text(json.dumps({
                "id": "Q-3", "phase": "verify", "qualification": True, "assigned_at": time.time(),
                "threads": 4, "params": {"clock": 17}, "objectives": {"latency": {"direction": "min"}},
            }))
            (folder / "output.log").write_bytes(b"log\n")
            running, timeline = local_attempt(folder, active=True)
            self.assertEqual((running["status"], running["phase"], running["threads"], running["log_bytes"]),
                             ("running", "qualify", 4, 4))
            self.assertIsNone(running["slots"])
            self.assertEqual([event["message"] for event in timeline], ["Attempt assigned"])
            (folder / "artifact.tar.gz").write_bytes(b"e" * 1024)
            (folder / "result.json").write_text(json.dumps({
                "status": "passed", "metrics": {"latency": 9, "cycles": 60}, "artifact_sha": "fixture-sha",
            }))
            reporting, _ = local_attempt(folder, active=False)
            self.assertEqual(reporting["status"], "reporting (0%)")
            (folder / "ack.json").write_text('{"accepted": false, "evidence_received": true, "status": "expired"}')
            finished, timeline = local_attempt(folder, active=False)
            self.assertEqual(finished["status"], "late evidence")
            self.assertEqual(finished["params"], {"clock": 17})
            self.assertEqual(finished["metrics"], {"latency": 9, "cycles": 60})
            self.assertEqual((finished["artifact"], finished["artifact_sha"]), ("1.0 KiB", "fixture-sha"))
            self.assertEqual([event["message"] for event in timeline],
                             ["Attempt assigned", "Local result saved", "Coordinator retained late evidence"])

    def test_reporting_uses_acknowledged_evidence_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory) / "lease"
            folder.mkdir()
            (folder / "request.json").write_text(json.dumps({"id": 8, "lease": folder.name}))
            (folder / "result.json").write_text('{"status":"passed"}')
            (folder / "output.log").write_bytes(b"l" * 100)
            (folder / "artifact.tar.gz").write_bytes(b"a" * 900)
            (folder / "log-offset.json").write_text("100")
            (folder / "artifact-offset.json").write_text("50")
            self.assertEqual(local_attempt(folder, False)[0]["status"], "reporting (15%)")
            self.assertEqual(attempt_rows(folder.parent, ())[0][1], "Reporting (15%)")
            attempt = {"id": "lease", "status": "running", "log_bytes": 100, "artifact_bytes": 300}
            health = {"reporting": {"lease": {"log": 100, "artifact": 900}}}
            self.assertEqual(coordinator_reporting(attempt, health), "Reporting (40%)")
            self.assertIsNone(coordinator_reporting(attempt, {}))
            self.assertIsNone(coordinator_reporting(dict(attempt, status="passed"), health))

    def test_configured_cleanup_keeps_logs_result_and_artifact(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            generated = root / "build" / "run"
            generated.mkdir(parents=True)
            (generated / "flow.log").touch()
            (generated / "temporary.gds").touch()
            for name in ("request.json", "result.json", "artifact.tar.gz", "output.log"):
                (root / name).touch()
            cleanup_run(root, ["*"])
            self.assertFalse((generated / "temporary.gds").exists())
            self.assertTrue((generated / "flow.log").exists())
            self.assertTrue(all((root / name).is_file() for name in
                                ("request.json", "result.json", "artifact.tar.gz", "output.log")))

    def test_managed_tunnel_uses_saved_hostname_after_restart(self):
        with tempfile.TemporaryDirectory() as directory, patch("internet_tunnel.threading.Thread"):
            root = Path(directory)
            config = root / "internet"
            config.mkdir()
            origin = "https://coordinator.example.invalid"
            (config / "managed.json").write_text(json.dumps({"url": origin, "token": "fixture-token"}))
            with patch.dict(os.environ, {"TRIALFLEET_TUNNEL_URL": "", "TRIALFLEET_TUNNEL_TOKEN": ""}), \
                 patch("internet_tunnel.installed_helper", return_value=root / "cloudflared"), \
                 patch("internet_tunnel.spawn_child") as spawn, patch("internet_tunnel.ready", return_value=True), \
                 patch("internet_tunnel.stop_child"):
                spawn.return_value.poll.return_value = None
                for _ in range(2):
                    tunnel = InternetTunnel(8765, root)
                    tunnel.start()
                    self.assertEqual(tunnel.endpoint, origin)
                    self.assertEqual(spawn.call_args.args[0][-1], "run")
                    self.assertEqual(spawn.call_args.kwargs["env"]["TUNNEL_TOKEN"], "fixture-token")
                    tunnel.close()

    @unittest.skipUnless(os.name == "nt", "Windows WSL launcher")
    def test_custom_worker_runs_entire_engine_in_selected_wsl_distribution(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            credential = root / "device.token"
            credential.touch()
            evaluator = root / "worker.json"
            evaluator.write_text(json.dumps({"adapter": "example", "argv": ["python3", "/home/team/evaluate.py"],
                                             "wsl_distribution": "Ubuntu-24.04",
                                             "env": {"DATASET": "/home/team/dataset"}, "cleanup": ["build/*"]}))
            settings = dict(mode="Custom", evaluator=str(evaluator), slots="1", threads="2", ca="",
                            repo="", state="/home/team/spool", bridge=False, credential=str(credential),
                            endpoint="http://127.0.0.1:8765")
            with patch("worker_app.wsl_host_volume", return_value=None), \
                 patch("worker_app.wsl_output", side_effect=lambda distro, app, flag, direction, path:
                       str(root / "spool") if direction == "-w" else "/mnt/c/files/" + Path(path).name), \
                 patch("worker_app.spawn_child") as spawn:
                launch_worker(settings, root, "wsl")
            argv = spawn.call_args.args[0]
            self.assertEqual(argv[:4], ["wsl.exe", "--distribution", "Ubuntu-24.04", "--exec"])
            self.assertIn("/mnt/c/files/worker.py", argv)
            self.assertIn("DATASET=/home/team/dataset", argv)
            self.assertEqual(argv[-5:], ["--adapter-name", "example", "--adapter-command",
                                          "python3", "/home/team/evaluate.py"])

    def test_custom_worker_rejects_bad_script_before_polling(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "worker.log"
            status = root / "status.json"
            credential = root / "device.token"
            credential.write_text("device.token")
            evaluator = root / "evaluator.py"
            evaluator.write_text("import fixture_dependency_missing_test\n", encoding="utf-8")
            command = [sys.executable, str(ROOT / "worker.py"), "--credential-file", str(credential),
                       "--endpoint", "http://127.0.0.1:1", "--state", directory, "--status-file", str(status),
                       "--adapter-name", "fixture", "--adapter-command", sys.executable, str(evaluator)]
            result = subprocess.run(command, capture_output=True, text=True, timeout=20)
            log.write_text(result.stdout + result.stderr, encoding="utf-8")
            self.assertEqual(result.returncode, 2, log.read_text())
            self.assertEqual(safe_read(status)["state"], "Evaluator setup failed")
            self.assertIn("fixture_dependency_missing_test", safe_read(status)["error"])
            self.assertNotIn("Coordinator unavailable", log.read_text())

    def test_standalone_course_evaluator_has_no_worker_imports(self):
        from shutil import copy2
        from worker_preflight import check_evaluator

        with tempfile.TemporaryDirectory() as directory:
            evaluator = Path(directory) / "evaluator.py"
            copy2(ROOT / "examples" / "vlsi-ppa" / evaluator.name, evaluator)
            with patch.dict(os.environ, {"PYTHONPATH": ""}):
                check_evaluator([sys.executable, str(evaluator)], [])
                result = subprocess.run([sys.executable, str(evaluator), "check-config"],
                                        env=dict(os.environ, AGENT_PDK_ROOT=directory),
                                        capture_output=True, text=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Use Linux" if os.name == "nt" else "Set AGENT_PDK_ROOT", result.stderr)
            self.assertNotIn("ModuleNotFoundError", result.stderr)

    def test_auto_cleanup_retries_with_saved_receipt_while_offline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            lease = "a" * 32
            folder = root / lease
            run = folder / "source" / "config" / "runs" / ("ppa_" + lease[:12])
            run.mkdir(parents=True)
            (run / "flow-output").write_text("working files")
            (folder / "output.log").write_text("log")
            (folder / "flow.log").write_text("flow log")
            (folder / "artifact.tar.gz").write_bytes(b"artifact")
            (folder / "request.json").write_text(json.dumps({"lease": lease, "adapter": "ppa"}))
            (folder / "result.json").write_text('{"status": "passed"}')
            ack = folder / "ack.json"
            worker = Worker(None, root, {"ppa": []}, cleanup=["source/config/runs/ppa_*"])
            worker.report_ready(online=False)
            self.assertFalse(worker.reports)
            self.assertTrue(run.is_dir())
            ack.write_text('{"accepted": false, "evidence_received": true, "status": "superseded"}')
            iterdir = Path.iterdir

            def locked_directory(path):
                if path == run.parent.resolve():
                    raise PermissionError("temporarily locked")
                return iterdir(path)

            with patch.object(Path, "iterdir", autospec=True, side_effect=locked_directory):
                worker.report_ready(online=False)
                worker.reports[lease].join(timeout=5)
            self.assertTrue(run.is_dir())
            self.assertFalse((folder / "cleanup-done.json").exists())
            self.assertIn(lease, worker.cleanup_retry)
            restarted = Worker(None, root, {"ppa": []}, cleanup=worker.cleanup)
            restarted.report_ready(online=False)
            restarted.reports[lease].join(timeout=5)
            self.assertFalse(run.exists())
            self.assertEqual({p.name for p in folder.iterdir()},
                             {"source", "output.log", "flow.log", "artifact.tar.gz",
                              "request.json", "result.json", "ack.json", "cleanup-done.json"})

    def test_packaged_linux_worker_engine_inherits_host_library_path(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            credential = folder / "device.token"
            credential.write_text("fixture")
            settings = dict(mode="Mock", slots="1", threads="4", ca="", repo="", state="",
                            credential=str(credential), endpoint="http://127.0.0.1:8765")
            for original in (None, "/host/lib"):
                env = {"LD_LIBRARY_PATH": "/trialfleet-worker/_internal"}
                if original is not None:
                    env["LD_LIBRARY_PATH_ORIG"] = original
                with self.subTest(original=original), patch.dict(os.environ, env, clear=True), \
                     patch.object(worker_app, "FROZEN", True), patch.object(worker_app.sys, "platform", "linux"), \
                     patch("worker_app.spawn_child") as spawn:
                    launch_worker(settings, folder, "test-library-path")
                child = spawn.call_args.kwargs["env"]
                self.assertEqual(child.get("LD_LIBRARY_PATH"), original)
                self.assertNotIn("LD_LIBRARY_PATH_ORIG", child)
                self.assertEqual(child["PYINSTALLER_RESET_ENVIRONMENT"], "1")

    def test_internet_tunnel_keeps_checking_an_allocated_address(self):
        endpoint = "https://slow-tunnel.trycloudflare.com"
        process = Mock()
        process.poll.return_value = None

        def launch(_command, *, stdout, **_kwargs):
            stdout.write((endpoint + "\n").encode())
            stdout.flush()
            return process

        with tempfile.TemporaryDirectory() as directory, patch("internet_tunnel.threading.Thread"):
            folder = Path(directory)
            with patch.dict(os.environ, {"TRIALFLEET_TUNNEL_URL": "", "TRIALFLEET_TUNNEL_TOKEN": ""}):
                tunnel = InternetTunnel(8765, home=folder)
                with patch("internet_tunnel.installed_helper", return_value=folder/"cloudflared"), \
                     patch("internet_tunnel.spawn_child", side_effect=launch), \
                     patch("internet_tunnel.ready", side_effect=[False, False, True]) as probe, \
                     patch.object(tunnel.stop, "wait"):
                    tunnel.run_provider("Cloudflare", folder, {})
            self.assertEqual(tunnel.endpoint, endpoint)
            self.assertIsNone(tunnel.error)
            self.assertEqual(probe.call_count, 3)

    def test_temporary_tunnel_selects_first_reachable_provider_and_closes_losers(self):
        origins = {"Cloudflare": "https://first.trycloudflare.com",
                   "localhost.run": "https://winning.app.lhr.life"}
        helpers = {name: Mock() for name in origins}
        for child in helpers.values():
            child.poll.return_value = None
        all_probed = threading.Barrier(len(origins), timeout=5)

        def launch(command, *, stdout, **_kwargs):
            name = command[0]
            stdout.write((origins[name] + "\n").encode())
            stdout.flush()
            return helpers[name]

        def probe(origin):
            if origin != origins["localhost.run"]:
                all_probed.wait()
                return False
            all_probed.wait()
            return True

        def stop(child, **_kwargs):
            child.poll.return_value = 0

        with tempfile.TemporaryDirectory() as directory, \
             patch.dict(os.environ, {"TRIALFLEET_TUNNEL_URL": "", "TRIALFLEET_TUNNEL_TOKEN": ""}), \
             patch("internet_tunnel.installed_helper", return_value="Cloudflare"), \
             patch("internet_tunnel.localhost_command", return_value=["localhost.run"]), \
             patch("internet_tunnel.spawn_child", side_effect=launch) as spawn, \
             patch("internet_tunnel.ready", side_effect=probe), \
             patch("internet_tunnel.stop_child", side_effect=stop) as shutdown:
            tunnel = InternetTunnel(8765, Path(directory))
            try:
                tunnel.thread.join(timeout=7)
                self.assertFalse(tunnel.thread.is_alive())
                self.assertEqual(tunnel.endpoint, origins["localhost.run"])
                self.assertEqual(tunnel.provider, "localhost.run")
                self.assertCountEqual([call.args[0][0] for call in spawn.call_args_list], origins)
                shutdown.assert_called_once_with(helpers["Cloudflare"], timeout=2)
            finally:
                tunnel.close()
            self.assertIsNone(tunnel.endpoint)
            self.assertEqual(shutdown.call_args.args[0], helpers["localhost.run"])

    def test_cloudflare_takes_over_only_after_the_new_address_is_published(self):
        from internet_tunnel import LOCALHOST_URL

        bridge_url = "https://bridge.app.lhr.life"
        cloud_url = "https://primary.trycloudflare.com"
        self.assertIsNotNone(LOCALHOST_URL.fullmatch(bridge_url))
        bridge, cloud = Mock(), Mock()
        bridge.poll.return_value = cloud.poll.return_value = None
        allow_cloud = threading.Event()
        allow_publish = threading.Event()
        failed_publish = threading.Event()
        retired = threading.Event()
        announcements = []

        def start(command, *, stdout, **_kwargs):
            use_cloud = command[0] == "Cloudflare"
            stdout.write(((cloud_url if use_cloud else bridge_url) + "\n").encode())
            stdout.flush()
            return cloud if use_cloud else bridge

        def publish(url):
            if url == cloud_url and not allow_publish.is_set():
                failed_publish.set()
                raise OSError("address service temporarily unavailable")
            announcements.append(url)

        def stop(child, **_kwargs):
            child.poll.return_value = 0
            if child is bridge:
                if not tunnel.stop.is_set():
                    self.assertIn(cloud_url, announcements)
                retired.set()

        with tempfile.TemporaryDirectory() as directory, \
             patch.dict(os.environ, {"TRIALFLEET_TUNNEL_URL": "", "TRIALFLEET_TUNNEL_TOKEN": ""}), \
             patch("internet_tunnel.installed_helper", return_value="Cloudflare"), \
             patch("internet_tunnel.localhost_command", return_value=["localhost.run"]), \
             patch("internet_tunnel.spawn_child", side_effect=start), \
             patch("internet_tunnel.ready", side_effect=lambda url: url == bridge_url or allow_cloud.is_set()), \
             patch("internet_tunnel.stop_child", side_effect=stop):
            publisher = Mock()
            publisher.publish.side_effect = publish
            tunnel = InternetTunnel(8765, Path(directory), publisher)
            try:
                until = time.monotonic() + 5
                while bridge_url not in announcements and time.monotonic() < until:
                    time.sleep(.025)
                self.assertEqual(tunnel.endpoint, bridge_url)
                self.assertIn(bridge_url, announcements)
                allow_cloud.set()
                self.assertTrue(failed_publish.wait(5))
                self.assertEqual(tunnel.endpoint, bridge_url)
                self.assertFalse(retired.is_set())
                allow_publish.set()
                self.assertTrue(retired.wait(8))
                self.assertEqual(tunnel.provider, "Cloudflare")
                self.assertEqual(tunnel.endpoint, cloud_url)
                self.assertEqual(announcements[-1], cloud_url)
            finally:
                tunnel.close()
                tunnel.thread.join(6)

    def test_tunnel_close_does_not_start_a_provider_still_preparing(self):
        release = threading.Event()
        preparing = threading.Event()

        def prepare(*_):
            preparing.set()
            release.wait(timeout=5)
            return "cloudflared"

        with tempfile.TemporaryDirectory() as directory, \
             patch.dict(os.environ, {"TRIALFLEET_TUNNEL_URL": "", "TRIALFLEET_TUNNEL_TOKEN": ""}), \
             patch("internet_tunnel.localhost_command", side_effect=ValueError("OpenSSH unavailable")), \
             patch("internet_tunnel.installed_helper", side_effect=prepare), \
             patch("internet_tunnel.spawn_child") as spawn:
            tunnel = InternetTunnel(8765, Path(directory))
            try:
                self.assertTrue(preparing.wait(timeout=5))
            finally:
                tunnel.close()
                release.set()
                tunnel.thread.join(timeout=5)
            spawn.assert_not_called()
            self.assertIsNone(tunnel.endpoint)
            self.assertIsNone(tunnel.error)

    def test_internet_origin_probe_requires_the_trialfleet_worker_api(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            folder = Path(directory)
            store = Store(folder / "results.sqlite", load_campaign(ROOT / "campaigns/mock.json"),
                          workers_path=folder / "workers.sqlite")
            with server(store, port=0) as http:
                thread = threading.Thread(target=http.serve_forever, daemon=True)
                thread.start()
                try:
                    self.assertTrue(internet_origin_ready(f"http://127.0.0.1:{http.server_port}"))
                finally:
                    http.shutdown()
                    thread.join()
        url = "https://wonderful-example.trycloudflare.com"
        self.assertEqual(QUICK_URL.search(f"Your tunnel is available at {url} |").group(), url)
        self.assertIsNone(QUICK_URL.search(url + ".example.com"))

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
