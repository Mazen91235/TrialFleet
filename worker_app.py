"""Worker setup and live local monitoring for Windows, Linux and WSL2."""
import contextlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import uuid
from pathlib import Path
from tkinter import messagebox, ttk
from urllib.parse import urlsplit

from desktop_fields import add_field, launch_window, scrollable
from desktop_geometry import size_window
from desktop_tour import Step, Tour, offer, tour_button, walk_tour
from join import read_code, save_code
from desktop_runtime import (FROZEN, ROOT, SleepGuard, hidden_window, kill_tree, restore_linux_library_path,
                             spawn_child, state_home, worker_command)
from desktop_theme import dark_theme
from desktop_updates import VERSION, configure_feed, configure_key, require_latest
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


def wsl_host_volume(distro):
    """Find the Windows volume containing the selected distribution's virtual disk."""
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Lxss") as root:
            for index in range(winreg.QueryInfoKey(root)[0]):
                with winreg.OpenKey(root, winreg.EnumKey(root, index)) as key:
                    try:
                        name = winreg.QueryValueEx(key, "DistributionName")[0]
                        if name.casefold() == distro.casefold():
                            base = winreg.QueryValueEx(key, "BasePath")[0].removeprefix("\\\\?\\")
                            drive = Path(base).drive
                            return drive + "\\" if len(drive) == 2 else None
                    except FileNotFoundError:
                        continue
    except OSError:
        return None
    return None


def launch_worker(values, home, session):
    env = dict(os.environ)
    if FROZEN and sys.platform.startswith("linux"):
        # The engine has its own bundle. Start it with the host's search path, not the GUI's.
        restore_linux_library_path(env)
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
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
        variables = custom.get("env", {})
        if not isinstance(variables, dict) or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
                                                  or not isinstance(value, str) for key, value in variables.items()):
            raise ValueError("The evaluator env must map environment variable names to strings.")
        cleanup = custom.get("cleanup", [])
        if not isinstance(cleanup, list) or not all(isinstance(path, str) for path in cleanup):
            raise ValueError("Evaluator cleanup must be a list of trial-relative paths or patterns.")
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

    distro = custom.get("wsl_distribution") if custom else values["distro"] if mode == "PPA (WSL2)" else None
    custom_command = custom["argv"] if custom else []
    if distro:
        if os.name != "nt" or not isinstance(distro, str):
            raise ValueError("Select a WSL distribution only on a Windows host.")
        if not distro:
            raise ValueError("Enter the WSL distribution name")

        def linux_path(value):
            return value if value.startswith("/") else wsl_output(distro, "wslpath", "-a", "-u", value)

        remote_root = (linux_path(values["state"]) if values["state"] else
                       wsl_output(distro, "sh", "-c", 'printf "%s" "$HOME/.local/state/ppa-coordinator/worker"'))
        local_root = Path(wsl_output(distro, "wslpath", "-a", "-w", remote_root))
        source = ROOT / "worker-source" if FROZEN else ROOT
        if custom:
            env_override = [key + "=" + (linux_path(value) if Path(value).is_absolute() else value)
                            for key, value in variables.items()]
            custom_command = [linux_path(value) if Path(value).is_absolute() else value for value in custom_command]
        elif values["repo"]:
            env_override = ["AGENT_PPA_REPO=" + linux_path(values["repo"])]
        else:
            env_override = []
        command = [*wsl_base(distro), "bash", "-lc", 'exec "$@"', "trialfleet-worker",
                   "env", *env_override, "python3", linux_path(str(source / "worker.py")), *argv,
                   "--credential-file", linux_path(str(credential)), "--state", remote_root,
                   "--status-file", f"{remote_root}/{filename}.json", "--stop-file", f"{remote_root}/{filename}.stop"]
        if ca:
            command += ["--ca", linux_path(str(ca))]
        if not re.match(r"^/mnt/[a-zA-Z]/", remote_root) and (volume := wsl_host_volume(distro)):
            with contextlib.suppress(ValueError, OSError, subprocess.SubprocessError):
                command += ["--host-storage", linux_path(volume)]
        address = urlsplit(endpoint)
        if values["bridge"] and (address.scheme, address.hostname) == ("http", "127.0.0.1"):
            command += (["--windows-relay", linux_path(worker_command()[0])] if FROZEN
                        else ["--windows-python", linux_path(sys.executable)])
    else:
        if mode == "PPA" and os.name == "nt":
            raise ValueError("Choose PPA (WSL2) on Windows")
        local_root = Path(values["state"]).expanduser().resolve() if values["state"] else home / "worker"
        if custom:
            env.update(variables)
        elif values["repo"]:
            env["AGENT_PPA_REPO"] = str(Path(values["repo"]).expanduser().resolve())
        command = [*worker_command(), *argv, "--credential-file", str(credential),
                   "--state", str(local_root), "--status-file", str(local_root / (filename + ".json")),
                   "--stop-file", str(local_root / (filename + ".stop"))]
        if ca:
            command += ["--ca", str(ca)]
    local_root.mkdir(parents=True, exist_ok=True)
    log = home / f"{filename}.log"
    if custom:
        command += ["--cleanup-json", json.dumps(cleanup), "--adapter-name", adapter, "--adapter-command", *custom_command]
    with log.open("wb", buffering=0) as handle:
        process = spawn_child(command, env=env, stdout=handle, stderr=subprocess.STDOUT,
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
    environment = health.get("environment", "Worker")
    disk = (f"Trial space available  {mib('disk_free_mb')}\n"
            f"WSL filesystem free  {mib('disk_guest_free_mb')} / {mib('disk_total_mb')}\n"
            f"Windows backing volume free  {mib('disk_host_free_mb')}"
            if environment == "WSL" else f"Trial filesystem free  {mib('disk_free_mb')} / {mib('disk_total_mb')}")
    return (f"{environment} CPU  {cpu}\n{environment} RAM available  {mib('memory_free_mb')} / {mib('memory_total_mb')}\n"
            f"{disk}\n"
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


def local_ppa_run(root, lease, active):
    """Find the staged LibreLane run only after the Coordinator accepts the result."""
    if not re.fullmatch(r"[0-9a-f]{32}", lease) or lease in active:
        return None
    root = root.resolve()
    folder = root / lease
    if folder.resolve() != folder:
        return None
    request = safe_read(folder / "request.json")
    ack = safe_read(folder / "ack.json")
    if (request.get("lease") != lease or request.get("adapter") != "ppa" or ack.get("accepted") is not True
            or not (folder / "result.json").is_file()):
        return None
    run = folder / "source" / "config" / "runs" / ("ppa_" + lease[:12])
    return run if run.is_dir() and run.resolve() == run else None


def free_local_attempt_storage(root, lease, session):
    active = safe_read(root / (session + ".json")).get("active", [])
    if run := local_ppa_run(root, lease, active):
        shutil.rmtree(run)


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
    if saved.get("mode") in ("PPA", "PPA (WSL2)"):
        source = ROOT / "worker-source" if FROZEN else ROOT
        migrated = home / "ppa-worker.json"
        if not migrated.exists():
            config = {"adapter": "ppa", "argv": ["python3", str(source / "evaluate.py"), "ppa"],
                      "env": {"AGENT_PPA_REPO": saved.get("repo", "")}, "cleanup": []}
            if os.name == "nt":
                config["wsl_distribution"] = saved.get("distro") or "Ubuntu"
            write(migrated, config)
        saved.update(mode="Custom", evaluator=str(migrated))
    window, outer = launch_window("TrialFleet Worker", "Connect this machine and monitor the trials it runs.",
                                  size=(1020, 840))
    notebook = ttk.Notebook(outer)
    notebook.pack(fill="both", expand=True)
    setup = ttk.Frame(notebook, padding=12)
    monitor = ttk.Frame(notebook, padding=12)
    notebook.add(setup, text="Connection")
    notebook.add(monitor, text="Monitor")
    defaults = {"endpoint": "http://127.0.0.1:8765", "credential": "", "ca": "", "state": "",
                "mode": "Mock", "slots": "1", "threads": "4", "repo": "", "distro": "Ubuntu", "evaluator": ""}
    variables = {key: tk.StringVar(value=saved.get(key, value)) for key, value in defaults.items()}
    join_code = tk.StringVar()
    joined = tk.StringVar()
    modes = ["Mock", "Custom"]
    page = scrollable(setup, padding=(4, 4, 12, 4))
    page.columnconfigure(1, weight=1)
    page.columnconfigure(0, minsize=210)

    def section(row, text):
        ttk.Label(page, text=text.upper(), style="Eyebrow.TLabel").grid(
            row=row, column=0, columnspan=3, sticky="w", pady=(14 if row else 0, 4))

    def describe_connection():
        credential = Path(variables["credential"].get()).expanduser() if variables["credential"].get() else None
        if credential and credential.is_file():
            device = credential.read_text(encoding="utf-8").strip().partition(".")[0]
            joined.set(f"Connected to {variables['endpoint'].get()} as worker {device[:12]}. "
                       "Paste a new code only to switch coordinators.")
        else:
            joined.set("Paste the join code from the coordinator's Add device window.")

    section(0, "1  Join a coordinator")
    ttk.Label(page, text="Join code").grid(row=1, column=0, sticky="w", padx=(0, 14), pady=5)
    join_entry = ttk.Entry(page, textvariable=join_code, show="•")
    join_entry.grid(row=1, column=1, sticky="ew", pady=5)

    def paste():
        try:
            join_code.set(window.clipboard_get().strip())
        except tk.TclError:
            status.set("The clipboard is empty. Copy the join code on the coordinator first.")

    paste_button = ttk.Button(page, text="Paste", command=paste)
    paste_button.grid(row=1, column=2, padx=(8, 0))
    ttk.Label(page, textvariable=joined, style="Muted.TLabel", wraplength=640).grid(
        row=2, column=1, columnspan=2, sticky="w")

    section(3, "2  What this computer runs")
    ttk.Label(page, text="Workload").grid(row=4, column=0, sticky="w", pady=5)
    picker = ttk.Combobox(page, values=modes, textvariable=variables["mode"], state="readonly")
    picker.grid(row=4, column=1, sticky="ew", pady=5)
    add_field(page, 5, "Trials at the same time", variables["slots"])
    add_field(page, 6, "CPU threads per trial", variables["threads"])
    mode_rows = ttk.Frame(page)
    mode_rows.grid(row=7, column=0, columnspan=3, sticky="ew")
    mode_rows.columnconfigure(1, weight=1)
    mode_rows.columnconfigure(0, minsize=210)
    bridge = tk.BooleanVar(value=saved.get("bridge", False))

    def show_mode(_event=None):
        for child in mode_rows.winfo_children():
            child.destroy()
        mode = variables["mode"].get()
        if mode == "Custom":
            add_field(mode_rows, 0, "Evaluator JSON", variables["evaluator"], "open")
            if os.name == "nt":
                ttk.Checkbutton(mode_rows, variable=bridge,
                                text="Use Windows loopback bridge for WSL").grid(
                    row=2, column=1, sticky="w", pady=6)
        else:
            ttk.Label(mode_rows, text="A built-in demo workload, useful for trying TrialFleet out.",
                      style="Muted.TLabel").grid(row=0, column=1, sticky="w", pady=4)

    picker.bind("<<ComboboxSelected>>", show_mode)
    show_mode()

    advanced = ttk.Frame(page)
    advanced.columnconfigure(1, weight=1)
    advanced.columnconfigure(0, minsize=210)
    for index, (key, label, kind) in enumerate((
            ("endpoint", "Coordinator address", None), ("credential", "Credential file", "open"),
            ("ca", "Coordinator certificate", "open"), ("state", "Worker data folder", "folder"))):
        add_field(advanced, index, label, variables[key], kind)

    def toggle_advanced():
        if advanced.winfo_manager():
            advanced.grid_remove()
            more.configure(text="Show advanced settings")
        else:
            advanced.grid(row=9, column=0, columnspan=3, sticky="ew", pady=(6, 0))
            more.configure(text="Hide advanced settings")

    more = ttk.Button(page, text="Show advanced settings", command=toggle_advanced)
    more.grid(row=8, column=0, columnspan=2, sticky="w", pady=(16, 0))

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

    tools = ttk.Frame(advanced)
    tools.grid(row=4, column=1, sticky="w", pady=7)
    ttk.Button(tools, text="View credential", command=view_credential).pack(side="left")
    ttk.Button(tools, text="Trusted update key", command=lambda: configure_key(window)).pack(side="left", padx=8)
    ttk.Button(tools, text="Release feed", command=lambda: configure_feed(window)).pack(side="left")
    _, make_text, *_ = dark_theme(window)
    health = tk.StringVar(value="No worker sample yet")
    best = tk.StringVar(value="No verified optimization results yet")
    current = tk.StringVar(value="No active trial")
    health_label = ttk.Label(monitor, textvariable=health)
    health_label.pack(anchor="w")
    current_label = ttk.Label(monitor, textvariable=current)
    current_label.pack(anchor="w", pady=(8, 0))
    best_label = ttk.Label(monitor, textvariable=best, style="Muted.TLabel")
    best_label.pack(anchor="w", pady=(2, 10))
    history = ttk.Treeview(monitor, columns=("trial", "phase", "status", "parameters"), show="headings", height=6)
    for name, width in (("trial", 80), ("phase", 120), ("status", 125), ("parameters", 480)):
        history.heading(name, text=name.title())
        history.column(name, width=width)
    history.pack(fill="both", expand=True, pady=(0, 8))
    storage_row = ttk.Frame(monitor)
    storage_row.pack(fill="x", pady=(0, 8))
    storage_message = tk.StringVar()
    ttk.Label(storage_row, textvariable=storage_message, style="Muted.TLabel").pack(side="right")
    status = tk.StringVar(value="Stopped")
    buttons = ttk.Frame(outer)
    buttons.pack(side="bottom", fill="x", pady=(10, 0), before=notebook)
    status_label = ttk.Label(outer, textvariable=status, style="Muted.TLabel", wraplength=850)
    status_label.pack(side="bottom", anchor="w", pady=(8, 0), before=buttons)
    replies = queue.Queue()
    cleanup_replies = queue.Queue()
    cleaning = False
    running = None
    starting = False
    closing = False
    sleep_guard = SleepGuard()
    window.bind("<Destroy>", lambda event: sleep_guard.set(False) if event.widget == window else None, add="+")

    def start():
        nonlocal starting
        if starting or (running and running[0].poll() is None):
            return
        if join_code.get().strip():
            try:
                record = read_code(join_code.get())
                credential, ca = save_code(record, home / "connection")
            except (OSError, ValueError) as exc:
                messagebox.showerror("Join code", str(exc), parent=window)
                return
            variables["endpoint"].set(record["endpoint"])
            variables["credential"].set(str(credential))
            variables["ca"].set(str(ca) if ca else "")
            if record["endpoint"].startswith("https://"):
                bridge.set(False)
            join_code.set("")
            describe_connection()
        if not variables["credential"].get().strip():
            messagebox.showinfo("Join code", "Paste the join code from the coordinator first.", parent=window)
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
        """Closing never leaves the worker running: confirm, stop it (interrupting its trials), then exit."""
        nonlocal closing
        alive = bool(running and running[0].poll() is None)
        if closing:
            return
        if starting or alive:
            active = len(safe_read(running[1] / (running[3] + ".json")).get("active", [])) if alive else 0
            text = (f"{active} trial{'s are' if active != 1 else ' is'} running on this computer. Closing "
                    "interrupts {0}, and the coordinator hands {0} to another worker.".format(
                        "them" if active != 1 else "it")
                    if active else "Closing disconnects this computer from the coordinator.")
            if not messagebox.askyesno("Close TrialFleet Worker", text + "\n\nClose anyway?", icon="warning",
                                       default="no", parent=window):
                return
            closing = True
            stop()
            status.set("Stopping the worker…")
            window.configure(cursor="watch")
            window.after(10000, force_close)
            return
        window.destroy()

    def force_close():
        # The worker normally exits within a second of its stop file; never wait forever.
        if running:
            kill_tree(running[0])
        if window.winfo_exists():
            window.destroy()

    start_button = ttk.Button(buttons, text="Start worker", command=start, style="Primary.TButton")
    start_button.pack(side="left")
    stop_button = ttk.Button(buttons, text="Stop worker", command=stop)
    stop_button.pack(side="left", padx=8)
    ttk.Label(buttons, text=f"v{VERSION}", style="Muted.TLabel").pack(side="right")

    def cleanup_selected():
        nonlocal cleaning
        selected = history.selection()
        if cleaning or not running or not selected:
            return
        _, root, _, session = running
        lease = selected[0]
        active = safe_read(root / (session + ".json")).get("active", [])
        if not local_ppa_run(root, lease, active):
            return
        if not messagebox.askyesno(
            "Free local storage",
            "Delete this attempt’s local PPA run directory? The logs, result, and final artifact are kept.",
            icon="warning", default="no", parent=window,
        ):
            return
        cleaning = True
        cleanup_button.state(["disabled"])
        storage_message.set("Removing the local PPA run…")

        def clean():
            try:
                free_local_attempt_storage(root, lease, session)
            except OSError as exc:
                cleanup_replies.put(str(exc))
            else:
                cleanup_replies.put(None)

        threading.Thread(target=clean, daemon=True).start()

    cleanup_button = ttk.Button(storage_row, text="Free local storage", command=cleanup_selected, state="disabled")
    cleanup_button.pack(side="left")

    def show_log(lease=None):
        if not running:
            return
        _, root, service_log, _ = running
        folder = root / lease if lease else None
        path = folder / "output.log" if folder else service_log
        dialog = tk.Toplevel(window)
        dialog.title("Trial details" if folder else "Worker connection log")
        size_window(dialog, (900, 650), (540, 400))
        panes = ttk.Notebook(dialog)
        panes.pack(fill="both", expand=True, padx=14, pady=14)
        overview, panel = ttk.Frame(panes, padding=10), ttk.Frame(panes, padding=10)
        if folder:
            panes.add(overview, text="Overview")
        panes.add(panel, text="Log")

        def text_area(parent):
            widget = make_text(parent, wrap="word", padx=10, pady=10)
            scrollbar = ttk.Scrollbar(parent, command=widget.yview)
            widget.configure(yscrollcommand=scrollbar.set, state="disabled")
            scrollbar.pack(side="right", fill="y")
            widget.pack(side="left", fill="both", expand=True)
            return widget

        details = text_area(overview) if folder else None
        log = text_area(panel)

        def update(widget, text):
            if widget.get("1.0", "end-1c") == text:
                return
            position, end = widget.yview()
            widget.configure(state="normal")
            widget.delete("1.0", "end")
            widget.insert("1.0", text)
            widget.configure(state="disabled")
            widget.yview_moveto(1 if end >= .98 and widget == log else position)

        def refresh_detail():
            if details is not None:
                request = safe_read(folder / "request.json")
                result = safe_read(folder / "result.json")
                summary = {"trial": request.get("id"), "phase": "Worker test" if request.get("qualification")
                           else request.get("phase"), "parameters": request.get("params"), "result": result}
                update(details, json.dumps(summary, indent=2))
            update(log, tail(path, size=512 * 1024))
            dialog.after(1500, refresh_detail)

        refresh_detail()

    ttk.Button(storage_row, text="Connection log", command=show_log).pack(side="left", padx=8)
    history.bind("<Double-1>", lambda event: show_log(history.identify_row(event.y)) if history.identify_row(event.y) else None)
    def refresh():
        nonlocal running, starting, cleaning
        if not cleanup_replies.empty():
            error = cleanup_replies.get_nowait()
            cleaning = False
            storage_message.set("Local PPA run removed." if error is None else "The local PPA run could not be fully removed.")
            if error:
                messagebox.showerror("Free local storage", error, parent=window)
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
            if os.name == "nt":
                sleep_guard.set(active and process.poll() is None)
            health.set(describe_health(data.get("health", {})))
            rows = attempt_rows(root, active)
            process_stats = data.get("health", {}).get("processes", {})
            active_labels = []
            for path, _, request, _ in rows:
                if path.parent.name in active:
                    resource = process_stats.get(path.parent.name, {})
                    cpu, rss = resource.get("cpu_pct_capacity"), resource.get("rss_mb_sum")
                    parts = [f"Trial {request['id']}"]
                    if cpu is not None:
                        parts.append(f"CPU {cpu:.0f}% of worker capacity")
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
            can_clean = selected and not cleaning and local_ppa_run(root, selected, active)
            cleanup_button.state(["!disabled" if can_clean else "disabled"])
            if process.poll() is None:
                mode = data.get("state", "Connecting")
                if data.get("verified") is True:
                    mode += "  •  Verified"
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

    describe_connection()

    def connected():
        path = variables["credential"].get().strip()
        return bool(path) and Path(path).expanduser().is_file()

    def to_setup():
        notebook.select(setup)

    def paste_code():
        to_setup()
        paste()
        join_entry.focus_set()

    worker_steps = [
        Step(hero=True, next_label="Start the tour", title="Welcome to TrialFleet Worker", body=(
            "This app lends this computer to a **TrialFleet coordinator**. The coordinator sends trials (one "
            "setting to try each), this computer runs them, and the results flow back automatically.\n\n"
            "The tour shows what you need, what to enter in each field, and what you'll see once it runs. "
            "About a minute. Use ← → to move and Esc to leave.")),
        Step(title="What you need", before=to_setup, body=lambda: (
            ("You're already connected to a coordinator, so you can skip straight to **Start worker**.\n\n"
             if connected() else
             "- **A join code** from whoever runs the coordinator (Devices → Add device → Create join code).\n")
            + "- **For the demo (Mock):** nothing else.\n"
            "- **For your own project (Custom):** the project's evaluator JSON, e.g. "
            "`examples/ml-pytorch/worker.json`, and its tools installed (Python, PyTorch…).\n"
            "- **For VLSI PPA:** " + ("WSL2 Ubuntu" if os.name == "nt" else "Linux") +
            " with the course tools and the accelerator checkout (see the PPA guide).")),
        Step(section="1 · Connect", title="Paste the join code", before=to_setup,
             target=lambda: [join_entry, paste_button], side="below", body=(
            "Click **Paste** after copying the code on the coordinator. It holds the coordinator's address, this "
            "computer's own password and the coordinator's security certificate, so there's nothing else to type.\n\n"
            "Treat it like a password. You paste it **once**; the worker remembers the connection.")),
        Step(section="2 · Workload", title="What this computer runs", before=to_setup,
             target=lambda: [picker, mode_rows], side="below", body=(
            "- **Mock**: a built-in demo that needs no setup.\n"
            "- **Custom**: choose a **worker JSON** with the evaluator command. On Windows the file can "
            "also name a WSL distribution so the worker and evaluator both run there.\n\n"
            "It must match the coordinator's campaign, or no trials arrive.")),
        Step(section="2 · Workload", title="How much work at once", before=to_setup,
             target=lambda: page.grid_slaves(row=5) + page.grid_slaves(row=6), side="below", body=(
            "- **Trials at the same time**: start with 1. Use the number of GPUs for GPU work, or more on a "
            "big CPU machine.\n"
            "- **CPU threads per trial**: cores each trial may use. Trials at once × threads should not exceed "
            "this computer's cores.\n\n"
            "If a trial runs out of memory, the worker lowers this automatically and retries.")),
        Step(section="Advanced", title="Rarely needed settings", before=to_setup, target=lambda: more,
             side="right", body=(
            "The address, credential and certificate the join code filled in, the worker's data folder, the "
            "trusted update key and the release feed. You normally never touch these.")),
        Step(section="Run", title="Start the worker", target=lambda: start_button, side="above", body=(
            "The worker connects and the line below shows what it's doing: **connecting**, **waiting for work** "
            "or **running**. On the coordinator it appears as **Online**.\n\n"
            "If the campaign has a worker test, the coordinator first sends one known case to check this "
            "computer's setup.")),
        Step(section="Watch", title="The Monitor tab", before=lambda: notebook.select(monitor),
             target=lambda: [health_label, current_label, best_label], side="below", body=(
            "Live CPU, memory, disk and GPU use, the trials running right now and the best verified result this "
            "computer has produced.")),
        Step(section="Watch", title="History and logs", before=lambda: notebook.select(monitor),
             target=lambda: [history, storage_row], side="above", body=(
            "Double-click a trial for its details and live log. For PPA, **Free local storage** removes the completed run directory "
            "after the coordinator accepts the result.")),
        Step(section="Run", title="Stopping", before=to_setup, target=lambda: [stop_button, status_label],
             side="above", body=(
            "**Stop worker** lets the current trial finish and report first. Closing the window asks before "
            "stopping. You can start again any time; the coordinator resumes where it left off.")),
        Step(title="You're ready", next_label="Close", before=to_setup,
             action=None if connected() else ("Paste my join code", paste_code), body=(
            ("Start the worker when you're ready." if connected() else
             "Copy a join code on the coordinator, then click **Paste my join code**, pick the workload and "
             "press **Start worker**.")
            + "\n\nReplay this tour any time with **? Take the tour**.")),
    ]
    worker_tour = Tour(window, worker_steps, "worker")
    tour_button(window.header_bar, lambda: worker_tour.start()).pack(side="right")
    window.protocol("WM_DELETE_WINDOW", close)
    if "--gui-smoke" in sys.argv:
        assert len(notebook.tabs()) == 2
        format_test = describe_health({"cpu_pct": 20, "cpus": 8})
        assert "20%" in format_test
        walk_tour(worker_tour)
        window.after(100, window.destroy)
    else:
        require_latest(window, "worker", lambda: (variables["state"].get(), variables["credential"].get(),
                                                  variables["evaluator"].get()),
                       then=lambda: offer(window, worker_tour))
    refresh()
    mark_ready()
    window.mainloop()


if __name__ == "__main__":
    main()
