import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from desktop_updates import Update, open_url, release_candidate
from release_keys import generate_key_pair, sign_release
from runtime_config import validate_timing
from search import load_campaign
from store import Store
from update_install import (INSTALL_INVENTORY, launch_installed, rename_installation, run_update, stage_package,
                            swap_installation, wait_for_old_app)
from worker import stamp

ROOT = Path(__file__).resolve().parents[1]


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.key = self.root / "private.pem"
        self.public = self.root / "public.pem"
        generate_key_pair(self.key, self.public)
        # Windows "Extract All" names the folder after the archive; updates must still work.
        self.installation = self.root / "trialfleet-worker-0.3.0-windows-x64"
        self.installation.mkdir()
        (self.installation / "old.txt").write_text("old app")
        (self.installation / "trialfleet-worker.exe").write_bytes(b"old executable")
        (self.installation / "_internal").mkdir()
        # The shared signed archive fixture uses both launcher names on either test host.
        (self.installation / INSTALL_INVENTORY).write_text(
            json.dumps(["trialfleet-worker.exe", "trialfleet-worker", "_internal"]), encoding="utf-8")
        self.site = self.root / "site"
        self.site.mkdir()
        self.user_state = self.root / "workers.sqlite"
        self.user_state.write_bytes(b"persistent worker credentials")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0),
                                         partial(SimpleHTTPRequestHandler, directory=str(self.site)))
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"

    def publish(self, version, bad_path=False):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("trialfleet-worker/trialfleet-worker.exe", b"new application")
            archive.writestr("trialfleet-worker/trialfleet-worker", b"new application")
            archive.writestr("trialfleet-worker/_internal/VERSION", version)
            if bad_path:
                archive.writestr("trialfleet-worker/../../workers.sqlite", b"danger")
        payload = buffer.getvalue()
        (self.site / "package.zip").write_bytes(payload)
        record = {"version": version, "downloads": [{"app": "worker", "platform": "windows-x64",
                  "size": len(payload), "sha256": hashlib.sha256(payload).hexdigest(), "url": "package.zip"}]}
        manifest = json.dumps(record).encode()
        (self.site / "releases.json").write_bytes(manifest)
        (self.site / "releases.json.sig").write_bytes(base64.b64encode(sign_release(self.key, manifest)))
        return self.origin + "/releases.json"

    def test_signed_update_swaps_app_and_leaves_worker_state(self):
        url = self.publish("0.3.0")
        release = release_candidate(url, "worker", "0.2.0", "windows-x64", self.public)
        events = []
        report = lambda *event: events.append(event)
        stage = stage_package(release, "worker", self.installation, open_url, windows=True, progress=report)
        self.assertEqual([(event[1], event[2]) for event in events if len(event) == 3],
                         [(0, release.size), (release.size, release.size)])
        self.assertEqual([event[0] for event in events[-2:]], ["Verifying downloaded package…", "Extracting update…"])

        def started(executable, ready):
            self.assertEqual(executable.read_bytes(), b"new application")
            ready.touch()

        swap_installation(stage, "worker", launch=started, progress=report)
        self.assertEqual([event[0] for event in events[-4:]], [
            "Backing up the installed app…", "Installing the update…", "Restoring Worker data…",
            "Starting the updated app…"])
        self.assertEqual((stage / "previous" / "old.txt").read_text(), "old app")
        self.assertTrue((stage / "result.json").is_file())
        self.assertEqual(self.user_state.read_bytes(), b"persistent worker credentials")

    def test_linux_relaunch_keeps_host_library_paths_and_drops_frozen_paths(self):
        host_library = self.root / "host-library"
        previous_app = self.root / "trialfleet-worker"
        previous_app.mkdir()
        (previous_app / "trialfleet-worker").touch()
        old_helper = self.root / ".trialfleet-worker-update-old" / "helper" / "_internal"
        active_helper = self.root / ".trialfleet-worker-update-new" / "helper" / "_internal"
        previous_bundle = previous_app / "_internal"
        original = os.pathsep.join(map(str, (old_helper, host_library, previous_bundle)))
        adjusted = os.pathsep.join((str(active_helper), original))
        with (patch("update_install.FROZEN", True), patch.object(sys, "platform", "linux"),
              patch.dict(os.environ, {"LD_LIBRARY_PATH": adjusted, "LD_LIBRARY_PATH_ORIG": original}),
              patch("update_install.subprocess.Popen") as launch):
            launch_installed(previous_app / "trialfleet-worker")
            env = launch.call_args.kwargs["env"]
            self.assertEqual(env["LD_LIBRARY_PATH"], str(host_library))
            self.assertNotIn("LD_LIBRARY_PATH_ORIG", env)
            self.assertEqual(env["PYINSTALLER_RESET_ENVIRONMENT"], "1")
            self.assertEqual(os.environ["LD_LIBRARY_PATH"], adjusted)

    def test_incoming_folder_locked_by_reader(self):
        release = release_candidate(self.publish("0.3.0"), "worker", "0.2.0", "windows-x64", self.public)
        stage = stage_package(release, "worker", self.installation, open_url, windows=True)
        incoming = stage / "incoming" / "trialfleet-worker"
        denied = PermissionError("Windows access denied")
        denied.winerror = 5

        def rename(source, target):
            if source == incoming:
                raise denied
            source.rename(target)

        def started(executable, ready):
            self.assertEqual(executable.read_bytes(), b"new application")
            self.assertEqual((executable.parent / "_internal" / "VERSION").read_text(), "0.3.0")
            ready.touch()

        with patch("update_install.rename_installation", side_effect=rename):
            swap_installation(stage, "worker", launch=started)
        self.assertTrue((stage / "result.json").is_file())
        self.assertTrue((stage / "previous" / "old.txt").is_file())
        self.assertEqual(self.user_state.read_bytes(), b"persistent worker credentials")

    def test_worker_update_restores_non_package_files_before_launch(self):
        release = release_candidate(self.publish("0.3.0"), "worker", "0.2.0", "windows-x64", self.public)
        (self.installation / "_internal" / "obsolete.py").write_text("old dependency")
        (self.installation / INSTALL_INVENTORY).write_text(json.dumps([
            "old.txt", "trialfleet-worker.exe", "_internal", "_internal/obsolete.py"]))
        data = {
            "worker.json": b"evaluator config",
            "evaluator.py": b"configured evaluator",
            "runs/abc/artifact.tar.gz": b"saved artifact",
            "runs/abc/artifact-offset.json": b"10",
            "_internal/user-notes.txt": b"user file alongside bundled dependencies",
        }
        for name, content in data.items():
            path = self.installation / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        (self.installation / "empty").mkdir()
        stage = stage_package(release, "worker", self.installation, open_url, windows=True)

        def started(executable, ready):
            current = executable.parent
            self.assertEqual(executable.read_bytes(), b"new application")
            for name, content in data.items():
                self.assertEqual((current / name).read_bytes(), content)
            self.assertTrue((current / "empty").is_dir())
            self.assertFalse((current / "old.txt").exists())
            self.assertFalse((current / "_internal" / "obsolete.py").exists())
            ready.touch()

        swap_installation(stage / ".." / stage.name, "worker", launch=started)
        self.assertTrue((stage / "result.json").is_file())
        self.assertEqual((stage / "previous" / "runs" / "abc" / "artifact.tar.gz").read_bytes(), b"saved artifact")

    def test_worker_update_rolls_back_if_new_package_conflicts_with_user_file(self):
        release = release_candidate(self.publish("0.3.0"), "worker", "0.2.0", "windows-x64", self.public)
        (self.installation / "trialfleet-worker").write_bytes(b"old executable")
        user_file = self.installation / "_internal" / "VERSION"
        user_file.write_bytes(b"user file at new package path")
        (self.installation / INSTALL_INVENTORY).write_text(json.dumps([
            "trialfleet-worker.exe", "trialfleet-worker", "_internal"]))
        stage = stage_package(release, "worker", self.installation, open_url, windows=True)

        def rollback(executable, *, failure):
            self.assertIn("conflicts with your file", failure)
            self.assertEqual(executable.read_bytes(), b"old executable")
            self.assertEqual(user_file.read_bytes(), b"user file at new package path")

        with self.assertRaisesRegex(ValueError, "conflicts with your file"):
            swap_installation(stage, "worker", launch=rollback)
        self.assertFalse((stage / "result.json").exists())

    @unittest.skipUnless(os.name == "nt", "Windows retains a process object while a handle is open")
    def test_update_installs_when_old_windows_app_exits_with_an_open_handle(self):
        release = release_candidate(self.publish("0.3.0"), "worker", "0.2.0", "windows-x64", self.public)
        stage = stage_package(release, "worker", self.installation, open_url, windows=True)
        with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read(1)"],
                              stdin=subprocess.PIPE) as old:
            identity = stamp(old.pid)
            self.assertIsNotNone(identity)
            wait_for_old_app(old.pid, identity + "-different", timeout=.02)
            with self.assertRaisesRegex(RuntimeError, "The old app is still running"):
                wait_for_old_app(old.pid, identity, timeout=.02)
            self.assertIsNone(old.poll())
            old.stdin.close()
            self.assertEqual(old.wait(timeout=5), 0)
            # Popen still holds its process handle even after wait() has confirmed exit.
            self.assertEqual(stamp(old.pid), identity)

            def launched(executable, ready):
                self.assertEqual(executable.read_bytes(), b"new application")
                ready.touch()

            with patch("update_install.swap_installation",
                       side_effect=partial(swap_installation, launch=launched)):
                run_update(stage, "worker", old.pid, identity)

        self.assertTrue((stage / "result.json").is_file())
        self.assertTrue((stage / "previous" / "old.txt").is_file())
        self.assertEqual(self.user_state.read_bytes(), b"persistent worker credentials")

    def test_feed_behind_redirects_like_github_releases(self):
        self.publish("0.3.0")
        storage = self.site / "storage"
        storage.mkdir()
        hidden = {"releases.json": "a1", "releases.json.sig": "b2", "package.zip": "c3"}
        for name, blob in hidden.items():
            (self.site / name).replace(storage / blob)

        class Redirects(SimpleHTTPRequestHandler):
            def do_GET(self):
                name = self.path.removeprefix("/latest/download/")
                if name in hidden:
                    self.send_response(302)
                    self.send_header("Location", f"/storage/{hidden[name]}?token=signed")
                    self.end_headers()
                    return
                super().do_GET()

        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Redirects, directory=str(self.site)))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        feed = f"http://127.0.0.1:{server.server_port}/latest/download/releases.json"
        release = release_candidate(feed, "worker", "0.2.0", "windows-x64", self.public)
        self.assertEqual(release.url, f"http://127.0.0.1:{server.server_port}/latest/download/package.zip")
        stage = stage_package(release, "worker", self.installation, open_url, windows=True)
        self.assertTrue(stage.is_dir())

    def test_tampering_and_path_traversal_cannot_replace_app(self):
        url = self.publish("0.3.0")
        file = self.site / "releases.json"
        file.write_bytes(file.read_bytes() + b" ")
        with self.assertRaisesRegex(ValueError, "signing key"):
            release_candidate(url, "worker", "0.2.0", "windows-x64", self.public)
        url = self.publish("0.3.0")
        release = release_candidate(url, "worker", "0.2.0", "windows-x64", self.public)
        with (self.site / "package.zip").open("ab") as file:
            file.write(b"corruption")
        with self.assertRaisesRegex(ValueError, "signed size"):
            stage_package(release, "worker", self.installation, open_url, windows=True)
        url = self.publish("0.3.0", bad_path=True)
        release = release_candidate(url, "worker", "0.2.0", "windows-x64", self.public)
        with self.assertRaisesRegex(ValueError, "archive path"):
            stage_package(release, "worker", self.installation, open_url, windows=True)
        self.assertEqual(self.user_state.read_bytes(), b"persistent worker credentials")
        self.assertTrue((self.installation / "old.txt").is_file())

    def test_failed_launch_restores_previous_app(self):
        url = self.publish("0.3.0")
        release = release_candidate(url, "worker", "0.2.0", "windows-x64", self.public)
        stage = stage_package(release, "worker", self.installation, open_url, windows=True)
        exe = "trialfleet-worker.exe" if os.name == "nt" else "trialfleet-worker"
        (self.installation / exe).write_bytes(b"old executable")

        class Failed:
            def poll(self):
                return 1

        def launch(executable, ready=None, *, failure=None):
            if ready:
                return Failed()
            self.assertEqual(executable.read_bytes(), b"old executable")
            self.assertIn("The updated app did not start", failure)

        with self.assertRaisesRegex(RuntimeError, "did not start"):
            swap_installation(stage, "worker", launch=launch)
        self.assertEqual((self.installation / "old.txt").read_text(), "old app")


class RenameTests(unittest.TestCase):
    def test_retries_windows_access_denied(self):
        denied = PermissionError("Windows access denied")
        denied.winerror = 5
        with patch.object(Path, "rename", side_effect=[denied, None]) as rename, patch("update_install.time.sleep"):
            rename_installation(Path("incoming"), Path("current"))
        self.assertEqual(rename.call_count, 2)


class GenericSetupTests(unittest.TestCase):
    def test_test_file_override_and_settings(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            root = Path(directory)
            source = ROOT / "examples/quickstart"
            manifest = json.loads((source / "campaign.json").read_text())
            manifest["qualification"] = "missing-file.json"
            campaign_path = root / "campaign.json"
            campaign_path.write_text(json.dumps(manifest))
            campaign = load_campaign(campaign_path, source / "worker-test.json")
            timing = validate_timing({"lease_seconds": 45, "poll_seconds": 2, "offline_seconds": 8,
                                      "backoff_seconds": [4, 8, 16]})
            store = Store(root / "test.sqlite", campaign, workers_path=root / "workers.sqlite", timing=timing)
            worker, _ = store.enroll("generic")
            store.queue_qualification(worker)
            health = dict(adapters=["example"], memory_free_mb=512, disk_free_mb=512)
            reply = store.poll(worker, health, [])
            self.assertEqual(reply["lease_seconds"], 45)
            self.assertEqual(reply["timing"], timing)
            offer = reply["offer"]
            self.assertEqual(offer["timeout"], 10)
            self.assertTrue(offer["qualification"])
            result = dict(status="passed", validated=True, fixture="square-v1", metrics={"squared": 25, "error": 2})
            self.assertEqual(store.finish(worker, offer["lease"], result)["status"], "passed")
            store.queue_qualification(worker)
            offer = store.poll(worker, health, [])["offer"]
            result["metrics"]["error"] = 4
            self.assertEqual(store.finish(worker, offer["lease"], result)["status"], "failed")
            self.assertIn("error", store.outcome(offer["lease"])["result"]["reason"])
            with self.assertRaises(ValueError):
                validate_timing({"lease_seconds": 21, "poll_seconds": 20})


if __name__ == "__main__":
    unittest.main()
