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

from desktop_fields import add_field, launch_window, scrollable
from desktop_tour import Step, Tour, offer, tour_button, walk_tour
from join import read_code, save_code
from desktop_runtime import FROZEN, ROOT, hidden_window, kill_tree, spawn_child, state_home, worker_command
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
    window.geometry(f"1020x{min(840, window.winfo_screenheight() - 90)}")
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
    modes = ["Mock", "PPA (WSL2)" if os.name == "nt" else "PPA", "Custom"]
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
        elif mode.startswith("PPA"):
            add_field(mode_rows, 0, "Accelerator checkout", variables["repo"], "folder")
            if os.name == "nt":
                add_field(mode_rows, 1, "WSL distribution", variables["distro"])
                ttk.Checkbutton(mode_rows, variable=bridge,
                                text="Coordinator runs on this same Windows computer").grid(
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
    buttons = ttk.Frame(outer)
    buttons.pack(side="bottom", fill="x", pady=(10, 0), before=notebook)
    status_label = ttk.Label(outer, textvariable=status, style="Muted.TLabel", wraplength=850)
    status_label.pack(side="bottom", anchor="w", pady=(8, 0), before=buttons)
    replies = queue.Queue()
    running = None
    starting = False
    closing = False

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
            "- **PPA" + (" (WSL2)" if os.name == "nt" else "") + "**: the VLSI flow. Enter the accelerator "
            "checkout" + (" and your WSL distribution (usually Ubuntu)" if os.name == "nt" else "") + ".\n"
            "- **Custom**: any project. Choose its **evaluator JSON**, which says which command runs one trial.\n\n"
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
             target=lambda: [history, log_frame], side="above", body=(
            "Every trial this computer ran. Click one to see its log below; with nothing selected, the log "
            "follows the current trial.")),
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
        window.after(100, lambda: walk_tour(worker_tour))
        window.after(300, window.destroy)
    else:
        require_latest(window, "worker", lambda: (variables["state"].get(), variables["credential"].get(),
                                                  variables["evaluator"].get()),
                       then=lambda: offer(window, worker_tour))
    refresh()
    mark_ready()
    window.mainloop()


if __name__ == "__main__":
    main()
