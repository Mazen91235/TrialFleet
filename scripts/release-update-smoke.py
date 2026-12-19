import contextlib
import ctypes
import tkinter as tk
from tkinter import ttk
from types import SimpleNamespace
from unittest.mock import patch
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import desktop_updates as updates
from desktop_updates import open_url, platform_id, release_candidate
from update_install import executable_name, extract_update, stage_package

assets = Path(".build/previous").resolve()
target = platform_id()
windows = os.name == "nt"
extension = "zip" if windows else "tar.gz"
requested = "0.3.21"
handoff_code = (
    "import sys, update_install as u; from pathlib import Path; "
    "u.FROZEN=True; u.worker_command=lambda:[sys.argv[3]]; "
    "u.handoff(Path(sys.argv[1]),sys.argv[2])"
)

for app in ("coordinator", "worker"):
    name = f"trialfleet-{app}"
    with tempfile.TemporaryDirectory(prefix="trialfleet-update-proof-", ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        extract_update(assets / f"{name}-0.3.20-{target}.{extension}", root, name, windows)
        installation = root / name
        private_home = root / "app-state"
        private_home.mkdir()
        marker = private_home / "existing-state-marker"
        marker.write_text("preserved")
        env = dict(os.environ, TRIALFLEET_HOME=str(private_home))
        internal = installation / "_internal"
        version = (internal / "VERSION").read_text().strip()
        assert version == "0.3.20"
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
                host_path = root / "system-libraries"
                host_path.mkdir()
                relaunch_env = dict(env)
                if not windows:
                    stale = root / ".trialfleet-worker-update-legacy/helper/_internal"
                    stale.mkdir(parents=True)
                    (stale / "libcrypto.so.3").write_text("incompatible library")
                    relaunch_env["TRIALFLEET_SMOKE_LEGACY_LD"] = f"{stale}:{host_path}"
                gui_handoff = (
                    "import os, sys, time, update_install as u; from pathlib import Path; "
                    "u.FROZEN=True; u.worker_command=lambda:[sys.argv[3]]; "
                    "legacy=os.environ.pop('TRIALFLEET_SMOKE_LEGACY_LD',None); "
                    "os.environ.update(LD_LIBRARY_PATH=legacy, LD_LIBRARY_PATH_ORIG=legacy) if legacy else None; "
                    "u.restore_linux_library_path=lambda env: None; "
                    "u.handoff(Path(sys.argv[1]),sys.argv[2],show_progress=True); time.sleep(6)"
                )
                with subprocess.Popen([sys.executable, "-c", gui_handoff, str(restore_stage), app, str(engine)],
                                      env=relaunch_env) as sender:
                    visible = False
                    deadline = time.monotonic() + 5
                    while not visible and time.monotonic() < deadline:
                        if windows:
                            visible = bool(ctypes.windll.user32.FindWindowW(None, "Updating TrialFleet"))
                        else:
                            view = subprocess.check_output(["xwininfo", "-root", "-tree"], text=True)
                            visible = "Updating TrialFleet" in view
                        if not visible:
                            time.sleep(.2)
                    assert sender.wait(timeout=12) == 0
                assert visible, "The packaged helper did not open its install progress window"
                print(f"{target} worker: packaged install progress window opened.", flush=True)
                deadline = time.monotonic() + 45
                while not (restore_stage / "result.json").is_file() and time.monotonic() < deadline:
                    time.sleep(.2)
                assert (restore_stage / "result.json").is_file(), (private_home / "last-update.log").read_text()
                for name, content in samples.items():
                    assert (installation / name).read_text(encoding="utf-8") == content, name
                assert (restore_stage / "previous" / "runs/attempt/artifact-offset.json").read_text() == "12345"
                if not windows:
                    launched = next(proc for proc in psutil.process_iter(["exe"])
                                    if proc.info["exe"] and Path(proc.info["exe"]).resolve() == executable.resolve())
                    inherited = launched.environ()
                    adjusted = inherited.get("LD_LIBRARY_PATH", "").split(os.pathsep)
                    original = inherited.get("LD_LIBRARY_PATH_ORIG")
                    assert str(stale) not in adjusted and str(stale) not in (original or ""), (adjusted, original)
                    assert adjusted in ([str(host_path)], [str(internal), str(host_path)]), adjusted
                    if original is not None:
                        assert original == str(host_path), original
                        from runpy import run_path
                        runtime = run_path(str(internal / "worker-source/desktop_runtime.py"))
                        runtime["restore_linux_library_path"](inherited)
                    assert inherited.get("LD_LIBRARY_PATH") == str(host_path), inherited.get("LD_LIBRARY_PATH")
                    subprocess.run(["/usr/bin/python3", "-c", "import ssl; print(ssl.OPENSSL_VERSION)"],
                                   env=inherited, check=True, timeout=8)
                    print("Linux Worker relaunch kept the host library path and system Python loaded OpenSSL.", flush=True)
                print(f"{target} worker: packaged updater restored evaluator, run data, and checkpoint in place.",
                      flush=True)
            finally:
                for process in psutil.process_iter(["exe"]):
                    with contextlib.suppress(psutil.Error, OSError):
                        if process.info["exe"] and Path(process.info["exe"]).resolve() == executable.resolve():
                            process.terminate()
                            process.wait(timeout=4)

# Exercise the real Tk download dialog with a deliberately paced transfer.
root = tk.Tk()
root.withdraw()
observed = []
def staged(*args, progress):
    progress("Downloading updateâ€¦", 50, 100)
    time.sleep(.60)
    progress("Verifying downloaded packageâ€¦")
    time.sleep(.65)
    return Path("test-staging")
def observe():
    dialog = root.winfo_children()[0]
    bar = next(widget for widget in dialog.winfo_children() if isinstance(widget, ttk.Progressbar))
    observed.append((str(bar["mode"]), float(bar["value"])))
def observe_verification():
    dialog = root.winfo_children()[0]
    label = next(widget for widget in dialog.winfo_children() if isinstance(widget, ttk.Label))
    observed.append(label.cget("text"))
with patch.object(updates, "stage_package", side_effect=staged), patch.object(updates, "handoff") as handoff:
    updates.install_update(root, "worker", SimpleNamespace(version=requested))
    root.after(300, observe)
    root.after(900, observe_verification)
    root.mainloop()
    assert handoff.call_args.kwargs == {"show_progress": True}
assert observed == [("determinate", 50.0), "Verifying downloaded packageâ€¦"], observed
print(f"{target}: download dialog displayed 50% and the verification stage.", flush=True)
