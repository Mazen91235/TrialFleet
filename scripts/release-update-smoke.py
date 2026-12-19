import contextlib
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from desktop_updates import open_url, platform_id, release_candidate
from update_install import executable_name, extract_update, stage_package

assets = Path(".build/previous").resolve()
target = platform_id()
windows = os.name == "nt"
extension = "zip" if windows else "tar.gz"
requested = "0.3.20"
handoff_code = (
    "import sys, update_install as u; from pathlib import Path; "
    "u.FROZEN=True; u.worker_command=lambda:[sys.argv[3]]; "
    "u.handoff(Path(sys.argv[1]),sys.argv[2])"
)

for app in ("coordinator", "worker"):
    name = f"trialfleet-{app}"
    with tempfile.TemporaryDirectory(prefix="trialfleet-update-proof-", ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        extract_update(assets / f"{name}-0.3.19-{target}.{extension}", root, name, windows)
        installation = root / name
        private_home = root / "app-state"
        private_home.mkdir()
        marker = private_home / "existing-state-marker"
        marker.write_text("preserved")
        env = dict(os.environ, TRIALFLEET_HOME=str(private_home))
        internal = installation / "_internal"
        version = (internal / "VERSION").read_text().strip()
        assert version == "0.3.19"
        feed = (internal / "update-feed.txt").read_text().strip()
        release = release_candidate(feed, app, version, target, internal / "release-public.pem")
        assert release and release.version == requested, (app, release)
        print(f"{target} {app}: previous installation detects the signed {release.version} update.", flush=True)
        stage = stage_package(release, app, installation, open_url, windows)
        engine = installation / "engine" / "worker-engine" / executable_name("worker-engine")
        executable = installation / executable_name(name)
        try:
            subprocess.run([sys.executable, "-c", handoff_code, str(stage), app, str(engine)],
                           env=env, check=True, timeout=30)
            deadline = time.monotonic() + 45
            while not (stage / "result.json").exists() and time.monotonic() < deadline:
                time.sleep(.2)
            log_file = private_home / "last-update.log"
            assert (stage / "started").is_file() and (stage / "result.json").is_file(), (
                log_file.read_text(errors="replace") if log_file.exists() else "No updater log")
            assert (installation / "_internal" / "VERSION").read_text().strip() == requested
            assert (stage / "previous" / "_internal" / "VERSION").read_text().strip() == version
            assert release_candidate(feed, app, requested, target, internal / "release-public.pem") is None
            assert marker.read_text() == "preserved"
            print(f"{target} {app}: packaged updater installed, relaunched, and preserved state.", flush=True)
        finally:
            for process in psutil.process_iter(["exe"]):
                with contextlib.suppress(psutil.Error, OSError):
                    if process.info["exe"] and Path(process.info["exe"]).resolve() == executable.resolve():
                        process.terminate()
                        process.wait(timeout=4)

        if app == "worker":
            inventory = installation / ".trialfleet-installed.json"
            assert inventory.is_file()
            samples = {"worker.json": "local evaluator config", "runs/attempt/output.log": "completed run",
                       "runs/attempt/artifact-offset.json": "12345",
                       "_internal/local-notes.txt": "user file alongside dependencies"}
            for name, content in samples.items():
                path = installation / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            # Reinstall the verified build through its own packaged helper to exercise data restoration.
            restore_stage = stage_package(release, app, installation, open_url, windows)
            try:
                subprocess.run([sys.executable, "-c", handoff_code, str(restore_stage), app, str(engine)],
                               env=env, check=True, timeout=30)
                deadline = time.monotonic() + 45
                while not (restore_stage / "result.json").is_file() and time.monotonic() < deadline:
                    time.sleep(.2)
                assert (restore_stage / "result.json").is_file(), (private_home / "last-update.log").read_text()
                for name, content in samples.items():
                    assert (installation / name).read_text(encoding="utf-8") == content, name
                assert (restore_stage / "previous" / "runs/attempt/artifact-offset.json").read_text() == "12345"
                print(f"{target} worker: packaged updater restored evaluator, run data, and checkpoint in place.",
                      flush=True)
            finally:
                for process in psutil.process_iter(["exe"]):
                    with contextlib.suppress(psutil.Error, OSError):
                        if process.info["exe"] and Path(process.info["exe"]).resolve() == executable.resolve():
                            process.terminate()
                            process.wait(timeout=4)
