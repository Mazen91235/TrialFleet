"""Stage a verified archive and hand off an installation to the external helper."""
import hashlib
import json
import os
import posixpath
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path, PurePosixPath, PureWindowsPath

from desktop_runtime import FROZEN, restore_linux_library_path, state_home, worker_command
from worker import stamp, windows_process_stamp

MAX_ARCHIVE = 1_073_741_824
MAX_EXTRACTED = 2_147_483_648
MAX_FILES = 20000
WINDOWS_RENAME_DENIED = {5, 32, 33}
INSTALL_INVENTORY = ".trialfleet-installed.json"


def native_name(app):
    if app not in {"coordinator", "worker"}:
        raise ValueError("Unknown update product")
    return f"trialfleet-{app}"


def executable_name(name):
    return name + (".exe" if os.name == "nt" else "")


def checked_path(name, root):
    raw = name.rstrip("/")
    path = PurePosixPath(raw)
    if (not raw or path.is_absolute() or not path.parts or path.parts[0] != root or
            any(part in {"", ".", ".."} for part in raw.split("/")) or "\\" in raw or
            any(":" in part or part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved()
                for part in path.parts)):
        raise ValueError(f"Invalid update archive path: {name}")
    return path


def extract_update(archive, destination, root, windows):
    total = 0
    seen = set()

    def account(name, size):
        nonlocal total
        path = checked_path(name, root)
        key = str(path).casefold() if windows else str(path)
        total += size
        if total > MAX_EXTRACTED or len(seen) >= MAX_FILES or key in seen:
            raise ValueError("Update archive exceeds its limits or contains a duplicate path")
        seen.add(key)
        return path

    if windows:
        with zipfile.ZipFile(archive) as package:
            for member in package.infolist():
                path = account(member.filename, member.file_size)
                mode = member.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise ValueError("Windows update archives cannot contain symlinks")
                target = destination.joinpath(*path.parts)
                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with package.open(member) as source, target.open("xb") as file:
                        shutil.copyfileobj(source, file)
    else:
        with tarfile.open(archive, "r:gz") as package:
            for member in package:
                path = account(member.name, member.size)
                if member.issym():
                    checked_path(posixpath.normpath(posixpath.join(str(path.parent), member.linkname)), root)
                elif not (member.isreg() or member.isdir()):
                    raise ValueError("Unsupported archive member")
                package.extract(member, destination, filter="data")


def download_package(update, archive, open_url, progress=lambda *_: None):
    if update.size is None or not 0 < update.size <= MAX_ARCHIVE:
        raise ValueError("The signed update must declare a valid archive size")
    digest = hashlib.sha256()
    total = 0
    progress("Downloading update…", total, update.size)
    with open_url(update.url, timeout=30) as response, archive.open("xb") as file:
        if "text/html" in response.headers.get("Content-Type", "").lower():
            raise ValueError("The download link returned a preview, sign-in, or confirmation page")
        for chunk in iter(lambda: response.read(1024 * 1024), b""):
            total += len(chunk)
            if total > update.size:
                raise ValueError("The downloaded package is larger than its signed size")
            file.write(chunk)
            digest.update(chunk)
            progress("Downloading update…", total, update.size)
    progress("Verifying downloaded package…")
    if total != update.size or digest.hexdigest() != update.digest.lower():
        raise ValueError("The downloaded package did not match the signed size and SHA-256")


def stage_package(update, app, installation, open_url, windows, progress=lambda *_: None):
    root = native_name(app)
    # Any folder name works ("trialfleet-worker", or "trialfleet-worker-0.3.0-windows-x64" from Extract All);
    # it only has to hold the complete app.
    if not (installation / (root + (".exe" if windows else ""))).is_file() or not (installation / "_internal").is_dir():
        raise ValueError(f"The app folder {installation} is incomplete. Extract the whole {root} archive again, "
                         "then reopen the app.")
    stage = Path(tempfile.mkdtemp(prefix=f".{root}-update-", dir=installation.parent))
    try:
        (stage / "target").write_text(installation.name, encoding="utf-8")
        archive = stage / "package"
        download_package(update, archive, open_url, progress)
        progress("Extracting update…")
        extract_update(archive, stage / "incoming", root, windows)
        package = stage / "incoming" / root
        exe = package / (root + (".exe" if windows else ""))
        if not exe.is_file() or (package / "_internal" / "VERSION").read_text(encoding="utf-8").strip() != update.version:
            raise ValueError("This archive is not the expected app and version")
        archive.unlink()
        return stage
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def handoff(stage, app, show_progress=False):
    if not FROZEN:
        raise RuntimeError("Install updates from the packaged desktop app")
    identity = stamp(os.getpid())
    if not identity:
        raise RuntimeError("Could not identify the running app to shut down safely")
    helper_source = Path(worker_command()[0]).parent
    helper_dir = stage / "helper"
    shutil.copytree(helper_source, helper_dir, symlinks=True)
    helper = helper_dir / executable_name("worker-engine")
    options = detached()
    home = state_home().resolve()
    installation = Path(sys.executable).resolve().parent
    log = (stage if home.is_relative_to(installation) else home) / "last-update.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    command = [str(helper), "update", str(stage), app, str(os.getpid()), identity]
    if show_progress:
        command.append("gui")
    with log.open("w", encoding="utf-8") as file:
        subprocess.Popen(command, cwd=stage, stdout=file, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                         **options)


def detached():
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
    if FROZEN and sys.platform.startswith("linux"):
        restore_linux_library_path(env)
    if os.name == "nt":
        from desktop_runtime import outlive_app_flags
        return {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP |
                outlive_app_flags(), "env": env}
    return {"start_new_session": True, "env": env}


def mark_ready():
    if ready := os.environ.pop("TRIALFLEET_UPDATE_READY", None):
        Path(ready).touch()


def launch_installed(executable, ready=None, *, failure=None):
    options = detached()
    if ready is not None:
        options["env"]["TRIALFLEET_UPDATE_READY"] = str(ready)
    if failure:
        options["env"]["TRIALFLEET_UPDATE_FAILURE"] = failure
    return subprocess.Popen([str(executable)], cwd=executable.parent, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options)


def rename_installation(source, target):
    # On Windows a scanner or another process can briefly hold a just-extracted file open.
    deadline = time.monotonic() + 5
    while True:
        try:
            source.rename(target)
            return
        except OSError as exc:
            if getattr(exc, "winerror", None) not in WINDOWS_RENAME_DENIED or time.monotonic() >= deadline:
                raise
            time.sleep(.25)


def activate_incoming(incoming, installation, executable):
    try:
        rename_installation(incoming, installation)
        return
    except OSError as exc:
        if getattr(exc, "winerror", None) not in WINDOWS_RENAME_DENIED:
            raise
        print(f"Incoming folder rename blocked (WinError {exc.winerror}). Copying the verified update.")

    # A watcher can read files in the incoming bundle while preventing its directory rename.
    # The old installation is already backed up. Publish the executable after all dependencies.
    installation.mkdir()
    try:
        def skip_entry_point(folder, _names):
            return {executable.name} if Path(folder) == incoming else set()

        shutil.copytree(incoming, installation, symlinks=True, dirs_exist_ok=True, ignore=skip_entry_point)
        temporary_exe = installation / (executable.name + ".incoming")
        shutil.copy2(incoming / executable.name, temporary_exe)
        temporary_exe.rename(executable)
    except Exception:
        # This directory only contains copies of the incoming release.
        shutil.rmtree(installation)
        raise


def restore_worker_files(previous, installation, name):
    """Restore files that were not installed by the previous Worker package."""
    # The temp directory path can use a Windows short name or a redirected parent.
    installation = installation.resolve()
    inventory = previous / INSTALL_INVENTORY
    tracked = inventory.is_file()
    if tracked:
        packaged = set(json.loads(inventory.read_text(encoding="utf-8")))
    else:
        # Packages built before the inventory kept all bundled dependencies in these directories.
        packaged = {executable_name(name)}
    packaged.add(INSTALL_INVENTORY)

    def restore(folder):
        for source in folder.iterdir():
            relative = source.relative_to(previous)
            if not tracked and relative.parts[0] in {"_internal", "engine"}:
                continue
            target = installation / relative
            managed = relative.as_posix() in packaged
            if os.name == "nt" and source.is_junction():
                if not managed:
                    raise ValueError(f"Cannot preserve directory junction {relative}. Move it out before updating.")
            elif source.is_dir() and not source.is_symlink():
                if not managed:
                    if target.is_symlink() or (target.exists() and not target.is_dir()):
                        raise ValueError(f"The update conflicts with your folder {relative}.")
                    if target.parent.resolve() != target.parent:
                        raise ValueError(f"Cannot restore {relative} through a redirected folder.")
                    target.mkdir(parents=True, exist_ok=True)
                restore(source)
            elif not managed:
                if target.exists() or target.is_symlink():
                    raise ValueError(f"The update conflicts with your file {relative}.")
                if target.parent.resolve() != target.parent:
                    raise ValueError(f"Cannot restore {relative} through a redirected folder.")
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target, follow_symlinks=False)

    restore(previous)


def swap_installation(stage, app, launch=launch_installed, startup_timeout=20, progress=lambda *_: None):
    name = native_name(app)
    target = (stage / "target").read_text(encoding="utf-8").strip() if (stage / "target").is_file() else name
    if not target or Path(target).name != target or target.startswith("."):
        raise ValueError("Invalid installation folder name")
    current = stage.parent / target
    incoming = stage / "incoming" / name
    previous = stage / "previous"
    executable = current / executable_name(name)
    ready = stage / "started"
    started = None
    moved = False
    try:
        progress("Backing up the installed app…")
        rename_installation(current, previous)
        moved = True
        progress("Installing the update…")
        activate_incoming(incoming, current, executable)
        if app == "worker":
            progress("Restoring Worker data…")
            restore_worker_files(previous, current, name)
        progress("Starting the updated app…")
        started = launch(executable, ready)
        until = time.monotonic() + startup_timeout
        while not ready.exists():
            if started.poll() is not None or time.monotonic() >= until:
                raise RuntimeError("The updated app did not start")
            time.sleep(.1)
    except Exception as exc:
        progress("Restoring the previous version…")
        if started is not None and started.poll() is None:
            started.terminate()
            started.wait(timeout=8)
        if moved:
            if current.exists():
                rename_installation(current, stage / "failed")
            rename_installation(previous, current)
        if executable.is_file():
            if getattr(exc, "winerror", None) in WINDOWS_RENAME_DENIED:
                reason = "Windows blocked the installer from replacing the app folder."
            else:
                reason = str(exc)
            launch(executable, failure=f"The last update failed. The previous version was restored. {reason}")
        raise
    # The helper itself remains in staging on Windows. Keep the prior release for recovery.
    (stage / "result.json").write_text(json.dumps({"installed": True, "previous": str(previous)}),
                                       encoding="utf-8")


def wait_for_old_app(pid, identity, timeout=40):
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
        handle = kernel.OpenProcess(0x00101000, False, pid)
        if not handle:
            error = ctypes.get_last_error()
            if error == 87:  # ERROR_INVALID_PARAMETER: the old PID is no longer present.
                return
            raise ctypes.WinError(error)
        try:
            current = windows_process_stamp(kernel, handle)
            if current is None:
                raise ctypes.WinError(ctypes.get_last_error())
            if current != identity:  # Windows reused the PID for a different process.
                return
            # A retained handle can keep the creation time readable after the process exits.
            # Wait on the verified process object itself to distinguish exit from handle release.
            result = kernel.WaitForSingleObject(handle, int(timeout * 1000))
            if result == 0:  # WAIT_OBJECT_0
                return
            if result == 258:  # WAIT_TIMEOUT
                raise RuntimeError("The old app is still running")
            raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel.CloseHandle(handle)

    until = time.monotonic() + timeout
    while stamp(pid) == identity:
        if time.monotonic() >= until:
            raise RuntimeError("The old app is still running")
        time.sleep(.15)


def install_progress_window(install):
    from queue import Empty, SimpleQueue
    from threading import Thread

    try:
        import tkinter as tk
        from tkinter import messagebox, ttk
    except ImportError:
        install()
        return
    try:
        window = tk.Tk()
    except tk.TclError:
        install()
        return
    window.title("Updating TrialFleet")
    window.resizable(False, False)
    window.protocol("WM_DELETE_WINDOW", lambda: None)
    message = tk.StringVar(value="Waiting for the old app to close…")
    ttk.Label(window, padding=18, textvariable=message, width=43).pack()
    bar = ttk.Progressbar(window, mode="indeterminate", length=320)
    bar.pack(padx=18, pady=(0, 18))
    bar.start(100)
    stages = SimpleQueue()
    result = SimpleQueue()
    failure = None

    def perform():
        try:
            install(stages.put)
        except Exception as exc:
            result.put(exc)
        else:
            result.put(None)

    def refresh():
        nonlocal failure
        while not stages.empty():
            message.set(stages.get_nowait())
        try:
            failure = result.get_nowait()
        except Empty:
            window.after(100, refresh)
            return
        if failure:
            messagebox.showerror("Update failed", str(failure), parent=window)
        window.quit()

    Thread(target=perform, daemon=True).start()
    window.after(100, refresh)
    window.mainloop()
    bar.stop()
    window.destroy()
    if failure:
        raise failure


def run_update(stage, app, pid, identity, presentation=""):
    stage = Path(stage).resolve()
    if not stage.name.startswith(f".{native_name(app)}-update-"):
        raise ValueError("Invalid staging directory")
    def install(progress=lambda *_: None):
        wait_for_old_app(int(pid), identity)
        swap_installation(stage, app, progress=progress)
        print(f"Update installed. Previous files are in {stage / 'previous'}.")

    if presentation == "gui":
        install_progress_window(install)
    else:
        install()
