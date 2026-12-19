"""Locations and process entry points shared by source and packaged builds."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FROZEN = getattr(sys, "frozen", False)

class SleepGuard:
    def __init__(self):
        self.active = False
        self.process = None

    def set(self, active):
        active = bool(active)
        if self.active == active:
            return
        self.active = active
        if os.name == "nt":
            import ctypes
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000001 if active else 0x80000000)
        elif active and shutil.which("systemd-inhibit"):
            try:
                self.process = subprocess.Popen(
                    ["systemd-inhibit", "--what=sleep", "--mode=block", "--who=TrialFleet",
                     "--why=A trial is running", "cat"], stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError:
                pass
        elif self.process:
            self.process.stdin.close()
            self.process = None


def restore_linux_library_path(env):
    """Undo the frozen executable's library path before starting another program."""
    original = env.pop("LD_LIBRARY_PATH_ORIG", None)
    env.pop("LD_LIBRARY_PATH", None)
    if not original:
        return
    host_paths = []
    bundle = getattr(sys, "_MEIPASS", None)
    for entry in original.split(os.pathsep):
        path = Path(entry)
        parent = path.parent
        update_helper = (path.name == "_internal" and parent.name == "helper"
                         and parent.parent.name.startswith(".trialfleet-")
                         and "-update-" in parent.parent.name)
        app_bundle = path.name == "_internal" and any(
            (parent / name).is_file() for name in ("trialfleet-coordinator", "trialfleet-worker", "worker-engine"))
        if not (update_helper or app_bundle or (bundle and path == Path(bundle))):
            host_paths.append(entry)
    if host_paths:
        env["LD_LIBRARY_PATH"] = os.pathsep.join(host_paths)


def state_home():
    if override := os.environ.get("TRIALFLEET_HOME") or os.environ.get("PPA_DESKTOP_HOME"):
        return Path(override).expanduser()
    if os.name == "nt":
        base, name, legacy = Path(os.environ.get("LOCALAPPDATA", Path.home())), "TrialFleet", "PPA Coordinator"
    else:
        base, name, legacy = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")), \
            "trialfleet", "ppa-coordinator"
    # Installs from before the rename keep their worker registry, settings and credentials.
    if not (base / name).exists() and (base / legacy).exists():
        return base / legacy
    return base / name


def worker_command():
    if FROZEN:
        name = "worker-engine.exe" if os.name == "nt" else "worker-engine"
        return [str(Path(sys.executable).parent / "engine" / "worker-engine" / name), "worker"]
    return [sys.executable, str(ROOT / "worker.py")]


def hidden_window():
    import subprocess
    return subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


# Child processes -----------------------------------------------------------------------------------------
# A desktop app must never leave work running after it closes. Every process an app starts goes through
# spawn_child: on Windows it joins a job object that the OS ends together with the app (even after a crash);
# everywhere it is also stopped by stop_children when the app exits normally. The app joins the job itself
# before its first child starts, so grandchildren (trials, launcher stubs) are covered from their first instant.
_children = []
_job = None


def _windows_job():
    global _job
    if _job is None:
        import ctypes
        from ctypes import wintypes

        class Basic(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class Extended(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", ctypes.c_ulonglong * 6),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        job = kernel32.CreateJobObjectW(None, None)
        info = Extended()
        info.BasicLimitInformation.LimitFlags = 0x2000 | 0x800  # KILL_ON_JOB_CLOSE | BREAKAWAY_OK (updater)
        if not job or not kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            raise OSError(ctypes.get_last_error(), "Could not create the child-process job")
        # The handle stays open for the app's whole life: when the app ends, even by a crash, Windows closes it
        # and ends every process still in the job.
        if not kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess()):
            raise OSError(ctypes.get_last_error(), "Could not join the child-process job")
        _job = (kernel32, job)
    return _job


def spawn_child(argv, **options):
    """Start a process that cannot outlive this app."""
    import atexit
    import subprocess

    if os.name == "nt":
        try:
            _windows_job()
        except OSError:
            pass  # stop_children below still ends the process tree on a normal exit
    else:
        options.setdefault("start_new_session", True)
    process = subprocess.Popen(argv, **options)
    if not _children:
        atexit.register(stop_children)
    _children.append(process)
    return process


def outlive_app_flags():
    """Creation flags for the one process that must survive the app: the update helper."""
    import subprocess
    return 0x01000000 if os.name == "nt" and _job is not None else 0  # CREATE_BREAKAWAY_FROM_JOB


def kill_tree(process):
    import signal
    import subprocess

    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True, timeout=15,
                       creationflags=hidden_window())
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=5)
        except (ProcessLookupError, PermissionError):
            return
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def stop_child(process, stop_file=None, timeout=8.0, tick=None):
    """Ask a worker to stop (it interrupts and reports its trials), then force it if it does not exit."""
    import time

    if process is None or process.poll() is not None:
        return
    if stop_file is not None:
        try:
            Path(stop_file).touch()
        except OSError:
            pass
        until = time.monotonic() + timeout
        while process.poll() is None and time.monotonic() < until:
            if tick:
                tick()
            time.sleep(0.1)
    kill_tree(process)


def stop_children():
    for process in list(_children):
        try:
            kill_tree(process)
        except (OSError, ValueError):
            pass
