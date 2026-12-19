"""Lease polling and resumable evidence upload for locally configured evaluators."""
import argparse
import contextlib
import ctypes
import errno
import fnmatch
import glob
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
from pathlib import Path

from protocol import Client
from runtime_config import DEFAULT_TIMING, validate_timing
from reporting import evidence_sizes
from legacy_workloads import LEGACY_ADAPTER, LEGACY_EVIDENCE
from telemetry import Sampler
from desktop_runtime import FROZEN, SleepGuard, hidden_window, restore_linux_library_path

ROOT = Path(__file__).resolve().parent
BACKOFF = tuple(DEFAULT_TIMING["backoff_seconds"])


def write(path, data):
    pending = path.with_suffix(".tmp")
    with pending.open("w", encoding="utf-8") as file:
        json.dump(data, file, allow_nan=False, indent=2)
        file.flush()
        os.fsync(file.fileno())
    pending.replace(path)


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def windows_process_stamp(kernel, handle):
    """Return the creation time of an already-open Windows process object."""
    from ctypes import wintypes

    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE, *([ctypes.POINTER(ctypes.c_uint64)] * 4))
    times = [ctypes.c_uint64() for _ in range(4)]
    if kernel.GetProcessTimes(handle, *(ctypes.byref(value) for value in times)):
        return str(times[0].value)
    return None


def stamp(pid):
    if os.name != "nt":
        try:
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            start = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
            return boot + ":" + start
        except (OSError, IndexError):
            return None
    from ctypes import wintypes
    kernel = ctypes.windll.kernel32
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        return windows_process_stamp(kernel, handle)
    finally:
        kernel.CloseHandle(handle)
    return None


def kill(process):
    pid = process.get("pid")
    identity = process.get("stamp")
    if not pid or not identity or stamp(pid) != identity:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True,
                       timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pid, signal.SIGKILL)


def execute(folder, command):
    """The evaluator waits for the supervisor to persist its process identity."""
    for _ in range(100):
        if (folder / "process.json").exists():
            break
        time.sleep(0.05)
    else:
        return 125
    with external_environment(command) as env:
        return subprocess.call([*command, str(folder / "request.json")], cwd=folder, env=env)


@contextlib.contextmanager
def external_environment(command):
    if not FROZEN or Path(command[0]).resolve() == Path(sys.executable).resolve():
        yield None
        return
    env = dict(os.environ)
    if os.name == "nt":
        ctypes.windll.kernel32.SetDllDirectoryW(None)
    elif sys.platform.startswith("linux"):
        restore_linux_library_path(env)
    try:
        yield env
    finally:
        if os.name == "nt":
            ctypes.windll.kernel32.SetDllDirectoryW(str(sys._MEIPASS))


@contextlib.contextmanager
def locked(root, filename="worker.lock"):
    with (root / filename).open("a+b") as file:
        file.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def cleanup_matches(path, parts):
    """Enumerate configured globs without swallowing unreadable directory errors."""
    if not parts:
        yield path
        return
    if not path.is_dir() or path.resolve() != path:
        return
    name, *rest = parts
    if name == "**":
        yield from cleanup_matches(path, rest)
        for child in path.iterdir():
            if child.is_dir():
                yield from cleanup_matches(child, parts)
    elif glob.has_magic(name):
        for child in path.iterdir():
            if fnmatch.fnmatch(child.name, name):
                yield from cleanup_matches(child, rest)
    else:
        yield from cleanup_matches(path / name, rest)


def cleanup_run(folder, patterns):
    protected = {"request.json", "result.json", "ack.json", "process.json", "artifact.tar.gz", LEGACY_EVIDENCE,
                 "cleanup-done.json"}

    def preserved(path):
        name = path.name.casefold()
        return name in protected or name.endswith((".log", "-offset.json", "-closed.json"))

    def raise_walk_error(error):
        raise error

    for pattern in patterns:
        matches = cleanup_matches(folder, Path(pattern).parts)
        for path in sorted(set(matches), key=lambda item: len(item.parts), reverse=True):
            if (path == folder or not path.exists() or path.resolve() != path or preserved(path)
                    or (pattern.endswith("/") and not path.is_dir())):
                continue
            if path.is_dir():
                visited = []
                for current, directories, files in os.walk(path, followlinks=False, onerror=raise_walk_error):
                    directory = Path(current)
                    directories[:] = [name for name in directories if (directory / name).resolve() == directory / name]
                    visited.append(directory)
                    for name in files:
                        item = directory / name
                        if not preserved(item):
                            item.unlink(missing_ok=True)
                for directory in reversed(visited):
                    try:
                        directory.rmdir()
                    except OSError as exc:
                        if exc.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
                            raise
            else:
                path.unlink(missing_ok=True)


class Worker:
    def __init__(self, client, root, commands, *, limit=1, threads=4, interval=3, backoff=BACKOFF,
                 status_file=None, stop_file=None, gpu_ids=None, cleanup=(), host_storage=None, discovery=None):
        self.client = client
        self.discovery = discovery
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.commands = commands
        self.limit = limit
        self.threads = threads
        self.interval = interval
        self.backoff = backoff
        self.stop = threading.Event()
        self.jobs = {}
        self.sampler = Sampler()
        self.reports = {}
        self.reportable = None
        self.parked_reports = set()
        self.evidence_chunk_sizes = {}
        self.status_file = status_file
        self.stop_file = stop_file
        self.health = {}
        self.timing = None
        self.verified = None
        self.timing_path = self.root / "connection-policy.json"
        self.gpu_ids = gpu_ids
        self.gpu_jobs = {}
        self.cleanup = cleanup
        self.cleanup_retry = {}
        self.cleanup_thread = None
        self.host_storage = host_storage

    def apply_timing(self, settings, persist=True):
        timing = validate_timing(settings)
        if timing != self.timing:
            self.timing = timing
            self.interval = timing["poll_seconds"]
            self.backoff = timing["backoff_seconds"]
            if persist:
                write(self.timing_path, timing)

    def publish_status(self, state, message="", retry_at=None):
        if self.status_file:
            write(self.status_file, {"state": state, "message": message, "retry_at": retry_at,
                                     "updated": time.time(), "health": self.health, "active": list(self.jobs),
                                     "verified": self.verified, "parked_reports": sorted(self.parked_reports)})

    def sample_health(self, pids):
        self.health = self.sampler.sample(self.root, pids, list(self.commands), self.limit, self.threads,
                                          host_storage=self.host_storage)
        self.health["gpu_slots_free"] = len(self.free_gpus())
        return self.health

    def reporting_sizes(self, pending):
        totals = {}
        for file in pending:
            if file.parent.name in self.jobs:
                continue
            with contextlib.suppress(OSError, ValueError):
                result = read(file)
                if isinstance(result, dict):
                    totals[file.parent.name] = evidence_sizes(file.parent, result)
        return totals

    def free_gpus(self):
        detected = range(len(self.health.get("gpus") or []))
        usable = self.gpu_ids if self.gpu_ids is not None else list(detected)
        taken = {index for indices in self.gpu_jobs.values() for index in indices}
        return [index for index in usable if index not in taken]

    def launch(self, offer):
        lease = offer["lease"]
        wanted = offer.get("gpus", 0)
        gpus = self.free_gpus()[:wanted]
        if len(gpus) < wanted:
            raise RuntimeError(f"Trial needs {wanted} GPU(s) but {len(gpus)} are free")
        env = None
        if wanted:
            # Each trial only sees its own devices, so parallel GPU trials never share one.
            visible = ",".join(map(str, gpus))
            env = dict(os.environ, CUDA_VISIBLE_DEVICES=visible, HIP_VISIBLE_DEVICES=visible,
                       TRIALFLEET_GPUS=visible)
        folder = self.root / lease
        folder.mkdir(exist_ok=False)
        write(folder / "request.json", dict(offer, gpu_ids=gpus))
        wrapper = [sys.executable, "worker", "_exec"] if FROZEN else [sys.executable, str(ROOT / "worker.py"), "_exec"]
        with (folder / "output.log").open("ab", buffering=0) as log:
            process = subprocess.Popen([*wrapper, str(folder), *self.commands[offer["adapter"]]], cwd=folder, stdout=log,
                                       stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env,
                                       start_new_session=os.name != "nt",
                                       creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP |
                                                      subprocess.CREATE_NO_WINDOW) if os.name == "nt" else 0)
        identity = {"pid": process.pid, "stamp": stamp(process.pid)}
        if not identity["stamp"]:
            process.kill()
            raise RuntimeError("Could not identify evaluator process")
        write(folder / "process.json", identity)
        self.jobs[lease] = (process, identity, time.monotonic() + offer["timeout"])
        self.gpu_jobs[lease] = gpus

    def interrupt(self, lease, status, reason):
        process, identity, _ = self.jobs.pop(lease)
        self.gpu_jobs.pop(lease, None)
        kill(identity)
        process.wait(timeout=10)
        folder = self.root / lease
        if not (folder / "result.json").exists():
            write(folder / "result.json", {"status": status, "reason": reason})

    def recover(self):
        for request in self.root.glob("*/request.json"):
            folder = request.parent
            if (folder / "ack.json").exists():
                continue
            record = folder / "process.json"
            if record.exists():
                kill(read(record))
            if not (folder / "result.json").exists():
                write(folder / "result.json", {"status": "interrupted", "reason": "worker restarted"})

    def upload(self, folder, kind, path, cap=4):
        if not path.exists():
            return True
        checkpoint = folder / (kind + "-offset.json")
        if (folder / (kind + "-closed.json")).exists():
            return True
        offset = read(checkpoint) if checkpoint.exists() else 0
        stream = (folder.name, kind)
        max_chunk = 1024 * 1024
        min_chunk = 8 * 1024
        chunk_size = self.evidence_chunk_sizes.get(stream, max_chunk)
        with path.open("rb") as file:
            for _ in range(cap):
                file.seek(offset)
                data = file.read(chunk_size)
                if not data:
                    if not offset or folder.name in self.jobs:
                        return True
                    # A restored Coordinator database can be behind the last local receipt.
                    reply = self.client.chunk(folder.name, kind, offset, b"")
                    if reply.get("unavailable"):
                        return False
                    if reply["closed"] or reply["offset"] == offset:
                        return True
                    offset = reply["offset"]
                    write(checkpoint, offset)
                    continue
                start = time.monotonic()
                endpoint = self.client.endpoint
                try:
                    reply = self.client.chunk(folder.name, kind, offset, data)
                except OSError as exc:
                    if endpoint == self.client.endpoint and (
                            not isinstance(exc, urllib.error.HTTPError) or exc.code in (408, 429, 500, 502, 503, 504)):
                        self.evidence_chunk_sizes[stream] = max(min_chunk, chunk_size // 2)
                        if chunk_size > min_chunk:
                            print(f"{kind.capitalize()} upload for {folder.name[:12]} interrupted at {offset} bytes "
                                  f"({type(exc).__name__}); retrying with smaller chunks.", flush=True)
                    raise
                if reply.get("unavailable"):
                    return False
                if self.client.endpoint != endpoint:
                    chunk_size = max_chunk
                elif reply["offset"] == offset + len(data) and time.monotonic() - start < 2:
                    chunk_size = min(max_chunk, 2 * chunk_size)
                    self.evidence_chunk_sizes[stream] = chunk_size
                offset = reply["offset"]
                write(checkpoint, offset)
                if reply["closed"]:
                    write(folder / (kind + "-closed.json"), True)
                    return True
        return offset >= path.stat().st_size

    def report(self, folder):
        try:
            log_done = self.upload(folder, "log", folder / "output.log")
            result_file = folder / "result.json"
            if result_file.exists() and not (folder / "ack.json").exists():
                result = read(result_file)
                if result.get("status") == "passed":
                    if not self.upload(folder, "artifact", folder / "artifact.tar.gz"):
                        return
                if log_done:
                    reply = self.client.call("finish", lease=folder.name, result=result)
                    if not (reply.get("accepted") or reply.get("evidence_received")):
                        return
                    write(folder / "ack.json", reply)
                    for kind in ("log", "artifact"):
                        self.evidence_chunk_sizes.pop((folder.name, kind), None)
                    if self.cleanup:
                        self.clean_acknowledged(folder)
        except (OSError, urllib.error.URLError) as exc:
            if isinstance(exc, urllib.error.HTTPError) and exc.code == 400:
                print(f"Evidence rejected for {folder.name}: {exc.read().decode()}", flush=True)

    def clean_acknowledged(self, folder):
        try:
            receipt = read(folder / "ack.json")
            request = read(folder / "request.json")
            if (folder.resolve() != folder or request.get("adapter") not in self.commands
                    or not (receipt.get("accepted") or receipt.get("evidence_received"))):
                self.cleanup_retry[folder.name] = time.monotonic() + 30
                return
            cleanup_run(folder, self.cleanup)
            write(folder / "cleanup-done.json", True)
        except (OSError, ValueError) as exc:
            self.cleanup_retry[folder.name] = time.monotonic() + 30
            print(f"Local cleanup for {folder.name} will retry: {exc}", flush=True)
        else:
            self.cleanup_retry.pop(folder.name, None)

    def report_ready(self, online=True):
        for lease, thread in list(self.reports.items()):
            if not thread.is_alive():
                del self.reports[lease]
        for request in self.root.glob("*/request.json"):
            folder = request.parent
            if folder.name in self.reports:
                continue
            if (folder / "ack.json").exists():
                if (not self.cleanup or folder.name in self.jobs or (folder / "cleanup-done.json").exists()
                        or time.monotonic() < self.cleanup_retry.get(folder.name, 0)
                        or (self.cleanup_thread and self.cleanup_thread.is_alive())):
                    continue
                target = self.clean_acknowledged
            elif online and (folder.name in self.jobs or self.reportable is None or folder.name in self.reportable):
                # An evaluator may write result.json shortly before exiting. Publish after reaping it.
                target = self.upload_running if folder.name in self.jobs else self.report
            else:
                continue
            thread = threading.Thread(target=target, args=(folder,), daemon=True)
            if target == self.clean_acknowledged:
                self.cleanup_thread = thread
            self.reports[folder.name] = thread
            thread.start()

    def pending_reports(self):
        for file in self.root.glob("*/result.json"):
            if file.parent.name in self.jobs:
                continue
            receipt = file.parent / "ack.json"
            if not receipt.exists():
                yield file
            else:
                with contextlib.suppress(OSError, ValueError):
                    if read(receipt) == {"accepted": False}:
                        yield file

    def resume_reports(self, reply, pending):
        reportable = reply.get("reportable")
        self.reportable = None if reportable is None else set(reportable)
        self.parked_reports = ({file.parent.name for file in pending} - self.reportable
                               if self.reportable is not None else set())
        for file in pending:
            if file.parent.name not in (self.reportable or ()):
                continue
            folder = file.parent
            receipt = folder / "ack.json"
            if receipt.is_file() and read(receipt) == {"accepted": False}:
                # Older Workers acknowledged unknown attempts. Retry once the owning database recognizes it.
                for name in ("log-closed.json", "artifact-closed.json", "ack.json"):
                    (folder / name).unlink(missing_ok=True)

    def saved_tests(self):
        candidates = []
        for file in self.root.glob("*/result.json"):
            folder = file.parent
            try:
                if (read(folder / "request.json").get("qualification") is True
                        and read(file).get("status") == "passed" and (folder / "artifact.tar.gz").is_file()
                        and (not (folder / "ack.json").exists()
                             or read(folder / "ack.json").get("accepted") is not True)):
                    candidates.append((file.stat().st_mtime, folder.name))
            except (OSError, ValueError):
                continue
        return [lease for _, lease in sorted(candidates, reverse=True)[:64]]

    def upload_running(self, folder):
        with contextlib.suppress(OSError, urllib.error.URLError):
            self.upload(folder, "log", folder / "output.log")

    def reap(self):
        for lease, (process, _, deadline) in list(self.jobs.items()):
            code = process.poll()
            folder = self.root / lease
            if code is not None:
                del self.jobs[lease]
                self.gpu_jobs.pop(lease, None)
                if not (folder / "result.json").exists():
                    status = "interrupted"
                    reason = f"Evaluator exited {code} without a result"
                    with contextlib.suppress(OSError):
                        with (folder / "output.log").open("rb") as log:
                            log.seek(max(0, os.fstat(log.fileno()).st_size - 8192))
                            output = log.read().decode("utf-8", errors="replace")
                        if code and (dependency := re.search(r"(?m)^(?:ModuleNotFoundError|ImportError): .+$", output)):
                            status, reason = "environment", dependency.group(0)
                    write(folder / "result.json", {"status": status, "reason": reason})
            elif time.monotonic() >= deadline:
                self.interrupt(lease, "timeout", "Trial exceeded its duration budget")

    def run(self):
        failures, poll_at = 0, 0
        sleep_guard = SleepGuard()
        check_reconnect_at = 0
        with locked(self.root):
            self.recover()
            if self.timing_path.exists():
                with contextlib.suppress(OSError, ValueError, TypeError):
                    self.apply_timing(read(self.timing_path), persist=False)
            self.publish_status("Connecting")
            if self.discovery:
                self.discover_endpoint()
            try:
                while not self.stop.is_set() and not (self.stop_file and self.stop_file.exists()):
                    now = time.monotonic()
                    self.reap()
                    sleep_guard.set(self.jobs)
                    if failures and check_reconnect_at <= now < poll_at:
                        # This read-only check leaves leases and dispatch alone until a full poll.
                        with contextlib.suppress(OSError):
                            if self.client.call("reconnect")["retry"]:
                                poll_at = now
                        if self.status_file:
                            self.sample_health({lease: identity["pid"] for lease, (_, identity, _) in self.jobs.items()})
                            self.publish_status("Backoff", retry_at=time.time() + max(0, poll_at - time.monotonic()))
                        now = time.monotonic()
                        check_reconnect_at = now + self.interval
                    if now >= poll_at:
                        try:
                            pids = {lease: identity["pid"] for lease, (_, identity, _) in self.jobs.items()}
                            health = self.sample_health(pids)
                            # A finished attempt also needs its lease renewed while its archive uploads.
                            pending = list(self.pending_reports())
                            health["reporting"] = self.reporting_sizes(pending)
                            reports = [file.parent.name for file in pending]
                            leases = set(pids) | set(reports)
                            reply = self.client.call("poll", health=health, leases=list(leases),
                                                     saved_tests=self.saved_tests(), pending_reports=reports)
                            self.resume_reports(reply, pending)
                            if (recovery := reply.get("qualification_lease")) and re.fullmatch(r"[0-9a-f]{32}", recovery):
                                folder = self.root / recovery
                                ack = folder / "ack.json"
                                (folder / "artifact-closed.json").unlink(missing_ok=True)
                                if ack.exists() and read(ack).get("accepted") is not True:
                                    ack.unlink(missing_ok=True)
                            if reply.get("verified") and not self.verified:
                                print("Coordinator verified this worker.", flush=True)
                            self.verified = reply.get("verified")
                            if reply.get("timing"):
                                self.apply_timing(reply["timing"])
                            for lease in reply["cancel"]:
                                if lease in self.jobs:
                                    self.interrupt(lease, "interrupted", "Coordinator cancelled the lease")
                            if reply.get("revoked"):
                                for report in self.reports.values():
                                    report.join(timeout=15)
                                for file in self.root.glob("*/result.json"):
                                    if not (file.parent / "ack.json").exists():
                                        self.report(file.parent)
                                return
                            failures, poll_at = 0, now + self.interval
                            if reply["offer"]:
                                try:
                                    offer = reply["offer"]
                                    folder = self.root / offer["lease"]
                                    if (folder / "result.json").is_file():
                                        for name in ("ack.json", "log-closed.json", "artifact-closed.json"):
                                            (folder / name).unlink(missing_ok=True)
                                    elif offer["lease"] not in self.jobs:
                                        self.launch(offer)
                                except (OSError, RuntimeError) as exc:
                                    self.client.call("finish", lease=reply["offer"]["lease"],
                                                     result={"status": "environment", "reason": str(exc)})
                            self.publish_status("Online")
                        except (OSError, urllib.error.URLError) as exc:
                            if self.discover_endpoint():
                                poll_at = time.monotonic()
                                check_reconnect_at = poll_at
                                continue
                            if self.discovery is None and isinstance(exc, urllib.error.HTTPError) and exc.code == 401:
                                raise ValueError("Coordinator rejected the worker credential") from exc
                            delay = self.backoff[min(failures, len(self.backoff) - 1)]
                            if self.discovery:
                                delay = min(delay, 10)
                            failures += 1
                            poll_at = now + delay
                            check_reconnect_at = now + self.interval
                            self.publish_status("Backoff", str(exc), time.time() + delay)
                            print(f"Coordinator unavailable ({exc}); reconnecting in {delay}s", flush=True)
                    self.report_ready(online=failures == 0)
                    self.stop.wait(min(self.interval, 0.5))
            finally:
                sleep_guard.set(False)
                stopped = list(self.jobs)
                for lease in stopped:
                    self.interrupt(lease, "interrupted", "Worker stopped")
                # Tell the coordinator now, so it can hand the trials out again at once instead of waiting for
                # their leases to expire. Bounded: an unreachable coordinator must not hold the app open.
                reports = [threading.Thread(target=self.report, args=(self.root / lease,), daemon=True)
                           for lease in stopped]
                for thread in reports:
                    thread.start()
                until = time.monotonic() + 5
                for thread in reports:
                    thread.join(max(0, until - time.monotonic()))
                self.publish_status("Stopped")

    def discover_endpoint(self):
        if self.discovery is None:
            return False
        try:
            endpoint = self.discovery.lookup()
        except (OSError, ValueError):
            return False
        if endpoint == self.client.endpoint:
            return False
        self.client.endpoint = endpoint
        self.reportable = set()
        self.evidence_chunk_sizes.clear()
        print("Found the Coordinator's updated public address.", flush=True)
        return True


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["_exec"]:
        raise SystemExit(execute(Path(argv[1]), argv[2:]))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", default="http://127.0.0.1:8765")
    parser.add_argument("--credential-file", required=True, type=Path)
    parser.add_argument("--ca")
    parser.add_argument("--windows-python", help="WSL interop path to Windows python.exe for host loopback")
    parser.add_argument("--windows-relay", help=argparse.SUPPRESS)
    parser.add_argument("--status-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--stop-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--host-storage", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--state", default="worker-state")
    parser.add_argument("--adapter", choices=("mock", LEGACY_ADAPTER), default="mock", help=argparse.SUPPRESS)
    parser.add_argument("--adapter-command", nargs=argparse.REMAINDER,
                        help="Trusted evaluator argv on this worker, including flags. Put this option last.")
    parser.add_argument("--adapter-name", help="Name advertised for --adapter-command")
    parser.add_argument("--preflight-json", default="[]", help="Arguments to check the evaluator before connecting")
    parser.add_argument("--cleanup-json", default="[]", help="JSON list of disposable trial-relative paths or globs")
    parser.add_argument("--slots", type=int, default=1)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--gpus", help="Comma-separated GPU indices this worker may use, such as 0,1. "
                                       "Default: every detected NVIDIA GPU")
    args = parser.parse_args(argv)
    if args.slots < 1 or args.threads < 1 or bool(args.adapter_command) != bool(args.adapter_name):
        parser.error("Provide positive threads/slots and both custom adapter arguments together")
    try:
        preflight = json.loads(args.preflight_json)
        if not isinstance(preflight, list) or any(not isinstance(arg, str) or not arg for arg in preflight):
            raise ValueError()
    except ValueError:
        parser.error("Preflight arguments must be a JSON list of nonempty strings")
    try:
        cleanup = json.loads(args.cleanup_json)
        if not isinstance(cleanup, list) or any(not isinstance(pattern, str) or not pattern
            or any(part in ("", ".", "..") for part in pattern.split("/"))
            or ":" in pattern or "\\" in pattern for pattern in cleanup):
            raise ValueError()
    except ValueError:
        parser.error("Cleanup must be a list of safe trial-relative paths or glob patterns")
    try:
        gpu_ids = None if args.gpus is None else [int(item) for item in args.gpus.split(",") if item.strip()]
    except ValueError:
        parser.error("--gpus takes comma-separated GPU indices, such as 0,1")
    command = args.adapter_command or ([sys.executable, "evaluate", args.adapter] if FROZEN
                                       else [sys.executable, str(ROOT / "evaluate.py"), args.adapter])
    from rendezvous import Discovery, load_settings
    discovery = None
    if settings := load_settings(args.credential_file):
        try:
            discovery = Discovery(settings, Path(args.state) / "discovery-endpoint.json")
        except ImportError as exc:
            parser.error(f"Install the cryptography dependency in the Worker Python environment: {exc}")
        if args.ca or args.windows_python or args.windows_relay:
            parser.error("Internet address discovery requires public HTTPS and the default certificate store.")
    if args.adapter_command:
        from worker_preflight import check_evaluator

        try:
            with external_environment(command) as env:
                check_evaluator(command, preflight, env, hidden_window())
        except (OSError, ValueError) as exc:
            message = f"Evaluator setup failed. {exc}"
            print(message, file=sys.stderr, flush=True)
            if args.status_file:
                args.status_file.parent.mkdir(parents=True, exist_ok=True)
                write(args.status_file, {"state": "Evaluator setup failed", "error": message})
            raise SystemExit(2) from None
        print("Evaluator configuration check passed.", flush=True)
    worker = Worker(Client(args.endpoint, args.credential_file.read_text().strip(), args.ca,
                           args.windows_python, args.windows_relay),
                    args.state, {args.adapter_name or args.adapter: command},
                    limit=args.slots, threads=args.threads, status_file=args.status_file, stop_file=args.stop_file,
                    gpu_ids=gpu_ids, cleanup=cleanup, host_storage=args.host_storage, discovery=discovery)
    signal.signal(signal.SIGTERM, lambda *_: worker.stop.set())
    try:
        worker.run()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
