"""Best effort host and process telemetry. Missing measurements stay unavailable."""
import csv
import contextlib
import ctypes
import os
import platform
import shutil
import subprocess
import time
from pathlib import Path

try:
    import psutil
except ImportError:
    psutil = None


def memory():
    if psutil:
        stats = psutil.virtual_memory()
        return stats.total, stats.available
    if os.name == "nt":
        class Memory(ctypes.Structure):
            _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [
                (key, ctypes.c_uint64) for key in
                ("total", "available", "page", "free_page", "virtual", "free_virtual", "extended")]
        stats = Memory()
        stats.length = ctypes.sizeof(stats)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stats)):
            return stats.total, stats.available
    proc = Path("/proc/meminfo")
    if proc.exists():
        values = dict(line.split(":", 1) for line in proc.read_text().splitlines())
        return tuple(int(values[key].split()[0]) * 1024 for key in ("MemTotal", "MemAvailable"))
    return 0, 0


def nvidia_query(query):
    executable = shutil.which("nvidia-smi")
    wsl = Path("/usr/lib/wsl/lib/nvidia-smi")
    if not executable and wsl.is_file():
        executable = str(wsl)
    if not executable:
        return None
    try:
        output = subprocess.check_output(
            [executable, query, "--format=csv,noheader,nounits"],
            text=True, timeout=2, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    except (OSError, subprocess.SubprocessError):
        return None
    return list(csv.reader(output.splitlines()))


def nvidia():
    rows = nvidia_query("--query-gpu=name,utilization.gpu,memory.used,memory.total") or []
    keys = ("usage_pct", "used_mb", "total_mb")
    return [{"name": row[0].strip(), **{key: int(value) if value.strip().isdigit() else None
             for key, value in zip(keys, row[1:])}} for row in rows if len(row) == 4]


class Sampler:
    def __init__(self):
        self.previous = {}
        self.trees = {}
        self.host_ticks = None
        self.cpu_count = os.cpu_count() or 1

    def cpu(self):
        if psutil:
            return psutil.cpu_percent()
        proc = Path("/proc/stat")
        if proc.is_file():
            values = tuple(map(int, proc.read_text().splitlines()[0].split()[1:9]))
            ticks = sum(values), values[3] + values[4]
        elif os.name == "nt":
            idle, kernel, user = (ctypes.c_uint64() for _ in range(3))
            if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel),
                                                         ctypes.byref(user)):
                return None
            ticks = kernel.value + user.value, idle.value
        else:
            return None
        old, self.host_ticks = self.host_ticks, ticks
        if old and ticks[0] > old[0]:
            return round(100 * (1 - (ticks[1] - old[1]) / (ticks[0] - old[0])), 1)
        return None

    def process(self, pid):
        if pid is None:
            return {}
        if not psutil:
            if Path(f"/proc/{pid}/stat").is_file():
                return self.linux_process(pid)
            return {}
        try:
            main = psutil.Process(pid)
            processes = [main, *main.children(recursive=True)]
        except psutil.Error:
            return {}
        self.trees[pid] = {process.pid for process in processes}
        samples = {}
        rss = read = written = count = 0
        for process in processes:
            try:
                tick = process.cpu_times()
                samples[(process.pid, process.create_time())] = tick.user + tick.system
                rss += process.memory_info().rss
                io = process.io_counters()
                read += io.read_bytes
                written += io.write_bytes
                count += 1
            except (psutil.Error, AttributeError):
                continue
        return self.process_summary(pid, samples, rss, read if count else None,
                                    written if count else None, len(processes))

    def linux_process(self, pid):
        pending, visited = [pid], set()
        samples = {}
        rss = read = written = io_count = count = 0
        while pending:
            current = pending.pop()
            if current in visited:
                continue
            visited.add(current)
            root = Path(f"/proc/{current}")
            try:
                stat = root.joinpath("stat").read_text().rsplit(")", 1)[1].split()
                samples[(current, stat[19])] = (int(stat[11]) + int(stat[12])) / os.sysconf("SC_CLK_TCK")
                rss += int(stat[21]) * os.sysconf("SC_PAGE_SIZE")
                count += 1
            except (OSError, ValueError, IndexError):
                continue
            for child_file in root.glob("task/*/children"):
                try:
                    pending.extend(map(int, child_file.read_text().split()))
                except (OSError, ValueError):
                    continue
            try:
                io = dict(line.split(":") for line in root.joinpath("io").read_text().splitlines())
                read += int(io["read_bytes"])
                written += int(io["write_bytes"])
                io_count += 1
            except (OSError, KeyError, ValueError):
                continue
        self.trees[pid] = visited
        return self.process_summary(pid, samples, rss, read if io_count else None,
                                    written if io_count else None, count)

    def process_summary(self, pid, samples, rss, read, written, count):
        now = time.monotonic()
        before = self.previous.get(pid)
        self.previous[pid] = now, samples
        cpu = None
        if before and now > before[0]:
            elapsed_cpu = sum(max(0, value - before[1][key]) for key, value in samples.items() if key in before[1])
            cpu = round(min(100, 100 * elapsed_cpu / ((now - before[0]) * self.cpu_count)), 1)
        return {"cpu_pct_capacity": cpu, "rss_mb_sum": round(rss / 1024**2, 1),
                "read_bytes_observed": read,
                "written_bytes_observed": written, "processes": count}

    def sample(self, root, pids, adapters, limit, threads, *, host_storage=None):
        total, free = memory()
        cpu_count = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
        cgroup = Path("/sys/fs/cgroup")
        group = Path("/proc/self/cgroup")
        if group.is_file():
            scope = next((line[3:] for line in group.read_text().splitlines() if line.startswith("0::")), "")
            scoped = cgroup / scope.lstrip("/")
            if scoped.is_dir():
                cgroup = scoped
        hierarchy = Path("/sys/fs/cgroup")
        for scope in (cgroup, *cgroup.parents):
            if not scope.is_relative_to(hierarchy):
                break
            with contextlib.suppress(OSError, ValueError):
                cap = (scope / "memory.max").read_text().strip()
                if cap.isdigit():
                    total = min(total, int(cap))
                    free = min(free, int(cap) - int((scope / "memory.current").read_text()))
            with contextlib.suppress(OSError, ValueError):
                budget, period = (scope / "cpu.max").read_text().split()
                if budget.isdigit():
                    cpu_count = min(cpu_count, max(1, int(budget) // int(period)))
        self.cpu_count = cpu_count
        free = max(0, min(free, total))
        disk = shutil.disk_usage(root)
        host_free = None
        if host_storage:
            with contextlib.suppress(OSError):
                host_free = shutil.disk_usage(host_storage).free // 1024**2
        guest_free = disk.free // 1024**2
        gpu = nvidia()
        self.trees.clear()
        processes = {lease: self.process(pid) for lease, pid in pids.items()}
        if gpu and pids:
            allocations = nvidia_query("--query-compute-apps=pid,used_gpu_memory")
            if allocations is not None:
                for lease, pid in pids.items():
                    tree = self.trees.get(pid, set())
                    matching = [used.strip() for row in allocations if len(row) == 2 for process, used in [row]
                                if process.strip().isdigit() and int(process) in tree]
                    if matching and all(value.isdigit() for value in matching):
                        processes[lease]["observed_gpu_vram_mb"] = sum(map(int, matching))
        self.previous = {pid: info for pid, info in self.previous.items() if pid in pids.values()}
        cpu = self.cpu()
        environment = "WSL" if "microsoft" in platform.release().lower() else platform.system()
        return {"host": platform.node(), "platform": platform.platform(), "environment": environment,
                "disk_path": str(root), "cpus": cpu_count,
                "cpu_pct": max(0, min(100, cpu)) if cpu is not None else None, "memory_total_mb": total // 1024**2,
                "memory_free_mb": free // 1024**2, "disk_total_mb": disk.total // 1024**2,
                "disk_free_mb": min(guest_free, host_free) if host_free is not None else guest_free,
                "disk_guest_free_mb": guest_free, "disk_host_free_mb": host_free, "gpus": gpu,
                "gpu_free_mb": max((item["total_mb"] - item["used_mb"] for item in gpu
                                    if None not in (item["total_mb"], item["used_mb"])), default=0),
                "processes": processes, "adapters": adapters, "limit": limit,
                "threads": min(threads, max(1, cpu_count // limit))}
