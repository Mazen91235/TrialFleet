"""Worker setup and live local monitoring for Windows, Linux and WSL2."""
import contextlib
import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
import uuid
from pathlib import Path
from tkinter import messagebox, ttk

from desktop_fields import add_field, launch_window
from desktop_runtime import FROZEN, ROOT, hidden_window, state_home, worker_command
from desktop_theme import dark_theme
from desktop_updates import VERSION, check_updates, configure_feed, configure_key, data_outside_installation, watch_updates
from search import score
from worker import read, write
from update_install import mark_ready


def safe_read(path):
    try:
        return read(path)
    except (OSError, ValueError):
        return {}


def tail(path, size=36000):
    try:
        with path.open("rb") as file:
            file.seek(max(0, path.stat().st_size - size))
            return file.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def wsl_base(distro):
    return ["wsl.exe", "--distribution", distro, "--exec"]


def wsl_output(distro, *argv):
    result = subprocess.run([*wsl_base(distro), *argv], capture_output=True, timeout=15,
                            creationflags=hidden_window())
    output = result.stdout
    decoded = output.decode("utf-16-le" if b"\0" in output else "utf-8", errors="replace").strip()
    if result.returncode or not decoded:
        raise ValueError(f"Could not access WSL distribution {distro}. Check it with wsl.exe -l -v.")
    return decoded


def launch_worker(values, home, session):
    env = dict(os.environ)
    mode = values["mode"]
    adapter = "mock" if mode == "Mock" else "ppa"
    custom = None
    if mode == "Custom":
        custom = read(Path(values["evaluator"]).expanduser())
        adapter = custom["adapter"]
        if (not isinstance(adapter, str) or not adapter.strip() or
                not isinstance(custom["argv"], list) or not custom["argv"] or
                not all(isinstance(arg, str) and arg for arg in custom["argv"])):
            raise ValueError("The evaluator file must specify an adapter name and a nonempty argv list")
    slots, threads = int(values["slots"]), int(values["threads"])
    credential = Path(values["credential"]).expanduser().resolve()
    endpoint = values["endpoint"]
    if not credential.is_file() or not endpoint or min(slots, threads) < 1:
        raise ValueError("Supply a coordinator endpoint, credential file and positive resource limits")
    ca = Path(values["ca"]).expanduser().resolve() if values["ca"] else None
    if ca and not ca.is_file():
        raise ValueError("The selected CA file does not exist")
    argv = ["--endpoint", endpoint, "--adapter", "mock" if custom else adapter,
            "--slots", str(slots), "--threads", str(threads)]
    filename = f"desktop-{session}"

    if mode == "PPA (WSL2)":
        distro = values["distro"]
        if not distro:
            raise ValueError("Enter the WSL distribution name")

        def linux_path(value):
            return value if value.startswith("/") else wsl_output(distro, "wslpath", "-a", "-u", value)

        remote_root = (linux_path(values["state"]) if values["state"] else
                       wsl_output(distro, "sh", "-c", 'printf "%s" "$HOME/.local/state/ppa-coordinator/worker"'))
        local_root = Path(wsl_output(distro, "wslpath", "-a", "-w", remote_root))
        source = ROOT / "worker-source" if FROZEN else ROOT
        if values["repo"]:
            env_override = ["AGENT_PPA_REPO=" + linux_path(values["repo"])]
        else:
            env_override = []
        command = [*wsl_base(distro), "bash", "-lc", 'exec "$@"', "trialfleet-worker",
                   "env", *env_override, "python3", linux_path(str(source / "worker.py")), *argv,
                   "--credential-file", linux_path(str(credential)), "--state", remote_root,
                   "--status-file", f"{remote_root}/{filename}.json", "--stop-file", f"{remote_root}/{filename}.stop"]
        if ca:
            command += ["--ca", linux_path(str(ca))]
        if values["bridge"]:
            command += (["--windows-relay", linux_path(worker_command()[0])] if FROZEN
                        else ["--windows-python", linux_path(sys.executable)])
    else:
        if mode == "PPA" and os.name == "nt":
            raise ValueError("Choose PPA (WSL2) on Windows")
        local_root = Path(values["state"]).expanduser().resolve() if values["state"] else home / "worker"
        if values["repo"]:
            env["AGENT_PPA_REPO"] = str(Path(values["repo"]).expanduser().resolve())
        command = [*worker_command(), *argv, "--credential-file", str(credential),
                   "--state", str(local_root), "--status-file", str(local_root / (filename + ".json")),
                   "--stop-file", str(local_root / (filename + ".stop"))]
        if ca:
            command += ["--ca", str(ca)]
    local_root.mkdir(parents=True, exist_ok=True)
    log = home / f"{filename}.log"
    if custom:
        command += ["--adapter-name", adapter, "--adapter-command", *custom["argv"]]
    with log.open("wb", buffering=0) as handle:
        process = subprocess.Popen(command, env=env, stdout=handle, stderr=subprocess.STDOUT,
                                   stdin=subprocess.DEVNULL, creationflags=hidden_window())
    return process, local_root, log, filename


def describe_health(health):
    def mib(key):
        value = health.get(key)
        return f"{value / 1024:.1f} GiB" if value is not None else "—"

    cpu = health.get("cpu_pct")
    cpu = f"{cpu:.0f}% / {health.get('cpus', '—')} logical CPUs" if cpu is not None else "—"
    gpu = []
    for device in health.get("gpus", []):
        utilization = device.get("usage_pct")
        used, total = device.get("used_mb"), device.get("total_mb")
        gpu.append(f"{device['name']}  {str(utilization) + '%' if utilization is not None else '—'}  "
                   f"{f'{used}/{total} MiB VRAM' if used is not None and total is not None else 'VRAM unavailable'}")
    return (f"CPU  {cpu}\nRAM available  {mib('memory_free_mb')} / {mib('memory_total_mb')}\n"
            f"Disk free  {mib('disk_free_mb')} / {mib('disk_total_mb')}\n"
            f"GPU  {', '.join(gpu) or 'Unavailable'}")


def attempt_rows(root, active):
    rows = []
    for path in root.glob("*/request.json"):
        request = safe_read(path)
        if not request:
            continue
        lease = path.parent.name
        result = safe_read(path.parent / "result.json")
        ack = safe_read(path.parent / "ack.json")
        if result:
            outcome = ack.get("status", result.get("status", "Recorded")) if ack else "Reporting"
            if ack and not ack.get("accepted"):
                outcome = "Lease closed"
        else:
            outcome = "Running" if lease in active else "Interrupted"
        rows.append((path, outcome, request, result))
    return sorted(rows, key=lambda row: (row[2]["lease"] not in active, -row[2].get("assigned_at", 0)))


def best_local(rows):
    latest = next((request.get("campaign") for _, _, request, _ in rows
                   if request.get("campaign") and not request.get("qualification")), None)
    contenders = []
    for _, outcome, request, result in rows:
        if (outcome != "passed" or result.get("validated") is not True or request.get("qualification") or
                not request.get("objectives") or request.get("campaign") != latest):
            continue
        with contextlib.suppress(ValueError):
            contenders.append((score(request, result["metrics"]), request, result["metrics"]))
    if not contenders:
        return "No verified optimization results yet"
    _, request, metrics = min(contenders, key=lambda row: row[0])
    values = "  •  ".join(f"{name} {metrics[name]:.5g}" for name in request["objectives"])
    return f"Trial {request['id']}  •  {values}"


def main():
    home = state_home()
    home.mkdir(parents=True, exist_ok=True)
    settings = home / "worker-settings.json"
    saved = safe_read(settings)
    window, outer = launch_window("TrialFleet Worker", "Connect this machine and monitor the trials it runs.")
    window.geometry("1020x840")
    notebook = ttk.Notebook(outer)
    notebook.pack(fill="both", expand=True)
    setup = ttk.Frame(notebook, padding=12)
    monitor = ttk.Frame(notebook, padding=12)
    notebook.add(setup, text="Connection")
    notebook.add(monitor, text="Monitor")
    setup.columnconfigure(1, weight=1)
    defaults = {"endpoint": "http://127.0.0.1:8765", "credential": "", "ca": "", "state": "",
                "mode": "Mock", "slots": "1", "threads": "4", "repo": "", "distro": "Ubuntu", "evaluator": ""}
    variables = {key: tk.StringVar(value=saved.get(key, value)) for key, value in defaults.items()}
    modes = ["Mock", "PPA (WSL2)" if os.name == "nt" else "PPA", "Custom"]
    ttk.Label(setup, text="Evaluator").grid(row=0, column=0, sticky="w", pady=5)
    ttk.Combobox(setup, values=modes, textvariable=variables["mode"], state="readonly").grid(
        row=0, column=1, sticky="ew", pady=5)
    options = [("endpoint", "Coordinator endpoint", None), ("credential", "Device credential file", "open"),
               ("ca", "Private CA (optional)", "open"), ("repo", "Accelerator checkout (PPA)", "folder"),
               ("state", "Worker state folder (optional)", "folder"), ("slots", "Slots", None),
               ("threads", "Threads per trial", None), ("evaluator", "Custom evaluator JSON", "open")]
    if os.name == "nt":
        options.append(("distro", "WSL distribution (PPA)", None))
    for index, (key, label, mode) in enumerate(options, 1):
        add_field(setup, index, label, variables[key], mode)
    bridge = tk.BooleanVar(value=saved.get("bridge", False))
    next_row = len(options) + 1
    if os.name == "nt":
        ttk.Checkbutton(setup, variable=bridge, text="Use Windows loopback bridge for a local WSL worker").grid(
            row=next_row, column=1, sticky="w", pady=6)
        next_row += 1

    def view_credential():
        try:
            token = Path(variables["credential"].get()).read_text(encoding="utf-8").strip()
        except OSError as exc:
            messagebox.showerror("Credential", str(exc), parent=window)
            return
        dialog = tk.Toplevel(window)
        dialog.title("Device credential")
        panel = ttk.Frame(dialog, padding=18)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, text=f"Device ID  {token.partition('.')[0]}").pack(anchor="w", pady=(0, 8))
        value = tk.StringVar(master=dialog, value=token)
        entry = ttk.Entry(panel, textvariable=value, width=60, show="*", state="readonly")
        entry.pack(fill="x")
        reveal = tk.BooleanVar(master=dialog)
        ttk.Checkbutton(panel, text="Reveal credential", variable=reveal,
                        command=lambda: entry.configure(show="" if reveal.get() else "*")).pack(anchor="w", pady=8)
        dialog.credential = value

    ttk.Button(setup, text="View credential", command=view_credential).grid(row=next_row, column=1, sticky="w", pady=7)
    ttk.Button(setup, text="Trusted update key", command=lambda: configure_key(window)).grid(
        row=next_row + 1, column=1, sticky="w", pady=7)
    _, make_text, *_ = dark_theme(window)
    health = tk.StringVar(value="No worker sample yet")
    best = tk.StringVar(value="No verified optimization results yet")
    current = tk.StringVar(value="No active trial")
    ttk.Label(monitor, textvariable=health).pack(anchor="w")
    ttk.Label(monitor, textvariable=current).pack(anchor="w", pady=(8, 0))
    ttk.Label(monitor, textvariable=best, style="Muted.TLabel").pack(anchor="w", pady=(2, 10))
    history = ttk.Treeview(monitor, columns=("trial", "phase", "status", "parameters"), show="headings", height=6)
    for name, width in (("trial", 80), ("phase", 120), ("status", 125), ("parameters", 480)):
        history.heading(name, text=name.title())
        history.column(name, width=width)
    history.pack(fill="x", pady=(0, 8))
    log_frame = ttk.Frame(monitor)
    log_frame.pack(fill="both", expand=True)
    log = make_text(log_frame, height=10, wrap="word", font=("Consolas", 10), padx=8, pady=8)
    scroll = ttk.Scrollbar(log_frame, command=log.yview)
    log.configure(yscrollcommand=scroll.set)
    scroll.pack(side="right", fill="y")
    log.pack(side="left", fill="both", expand=True)
    log.configure(state="disabled")
    status = tk.StringVar(value="Stopped")
    ttk.Label(outer, textvariable=status, style="Muted.TLabel", wraplength=850).pack(anchor="w", pady=(8, 0))
    buttons = ttk.Frame(outer)
    buttons.pack(fill="x", pady=(10, 0))
    replies = queue.Queue()
    running = None
    starting = False
    closing = False

    def start():
        nonlocal starting
        if starting or (running and running[0].poll() is None):
            return
        values = {key: value.get().strip() for key, value in variables.items()}
        values["bridge"] = bridge.get()
        if values["mode"] == "Custom" and not messagebox.askyesno(
                "Run local evaluator", "Run the command configured in this evaluator file on this machine?",
                parent=window):
            return
        starting = True
        status.set("Starting worker…")
        start_button.state(["disabled"])

        def launch():
            try:
                write(settings, values)
                replies.put((launch_worker(values, home, uuid.uuid4().hex[:12]), None))
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
                replies.put((None, str(exc)))

        threading.Thread(target=launch, daemon=True).start()

    def stop():
        if running and running[0].poll() is None:
            try:
                (running[1] / (running[3] + ".stop")).touch()
            except OSError as exc:
                status.set(str(exc))
                return False
            status.set("Stopping worker…")
        return True

    def close():
        nonlocal closing
        if starting or (running and running[0].poll() is None):
            if messagebox.askyesno("Close worker", "Stop the worker and close this window?", parent=window):
                closing = stop()
            return
        window.destroy()

    start_button = ttk.Button(buttons, text="Start worker", command=start, style="Primary.TButton")
    start_button.pack(side="left")
    ttk.Button(buttons, text="Stop worker", command=stop).pack(side="left", padx=8)
    update = ttk.Button(buttons, text="Check for updates",
                        command=lambda: check_updates(window, "worker", lambda: not starting and
                                                      (not running or running[0].poll() is not None) and
                                                      data_outside_installation(variables["state"].get(),
                                                                               variables["credential"].get(),
                                                                               variables["evaluator"].get())))
    update.pack(side="left")
    watch_updates(window, "worker", update)
    ttk.Button(buttons, text="Release feed", command=lambda: configure_feed(window)).pack(side="left", padx=8)
    ttk.Label(buttons, text=f"v{VERSION}", style="Muted.TLabel").pack(side="right")

    def refresh():
        nonlocal running, starting
        if not replies.empty():
            result, error = replies.get_nowait()
            starting = False
            if error:
                status.set(error)
                start_button.state(["!disabled"])
            else:
                running = result
                notebook.select(monitor)
                if closing:
                    stop()
        if running:
            process, root, service_log, name = running
            data = safe_read(root / (name + ".json"))
            active = data.get("active", [])
            health.set(describe_health(data.get("health", {})))
            rows = attempt_rows(root, active)
            process_stats = data.get("health", {}).get("processes", {})
            active_labels = []
            for path, _, request, _ in rows:
                if path.parent.name in active:
                    resource = process_stats.get(path.parent.name, {})
                    cpu, rss = resource.get("cpu_pct_one_core"), resource.get("rss_mb_sum")
                    parts = [f"Trial {request['id']}"]
                    if cpu is not None:
                        parts.append(f"CPU {cpu:.0f}%")
                    if rss is not None:
                        parts.append(f"RSS {rss:.0f} MiB")
                    active_labels.append("  ".join(parts))
            current.set("\n".join(active_labels) if active_labels else "No active trial")
            best.set(best_local(rows))
            for child in set(history.get_children()) - {path.parent.name for path, *_ in rows}:
                history.delete(child)
            for index, (path, outcome, request, _) in enumerate(rows):
                lease = path.parent.name
                entries = (request["id"], "Worker test" if request.get("qualification") else request["phase"],
                           outcome, json.dumps(request["params"], sort_keys=True))
                if history.exists(lease):
                    history.item(lease, values=entries)
                    history.move(lease, "", index)
                else:
                    history.insert("", index, iid=lease, values=entries)
            selected = next(iter(history.selection()), None)
            log_path = root / (selected or active[0]) / "output.log" if selected or active else service_log
            text = tail(log_path)
            if text != log.get("1.0", "end-1c"):
                scroll = log.yview()
                log.configure(state="normal")
                log.delete("1.0", "end")
                log.insert("1.0", text)
                log.configure(state="disabled")
                log.yview_moveto(1 if scroll[1] >= .98 else scroll[0])
            if process.poll() is None:
                mode = data.get("state", "Connecting")
                if data.get("retry_at"):
                    mode += f"  •  retry in {max(0, round(data['retry_at'] - time.time()))}s"
                status.set(mode)
            else:
                status.set(f"Worker stopped (exit {process.returncode})")
                start_button.state(["!disabled"])
        if closing and not starting and (not running or running[0].poll() is not None):
            window.destroy()
        else:
            window.after(1200, refresh)

    window.protocol("WM_DELETE_WINDOW", close)
    if "--gui-smoke" in sys.argv:
        assert len(notebook.tabs()) == 2
        format_test = describe_health({"cpu_pct": 20, "cpus": 8})
        assert "20%" in format_test
        window.after(300, window.destroy)
    refresh()
    mark_ready()
    window.mainloop()


if __name__ == "__main__":
    main()
