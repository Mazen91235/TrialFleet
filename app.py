"""TrialFleet coordinator: desktop and headless entry points."""
import argparse
import contextlib
import csv
import hashlib
import io
import json
import os
import sqlite3
import queue
import runpy
import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path

from protocol import server
from desktop_runtime import hidden_window, spawn_child, state_home, stop_child, worker_command
from rendezvous import Publisher
from records import export, journal
from reporting import coordinator_reporting
from internet_tunnel import InternetTunnel
from runtime_config import validate_timing
from join import make_code, read_code, self_signed_pem, worker_endpoint
from search import baseline_score, fingerprint, frontier, load_campaign, score, vector
from store import REPEATABLE_TRIAL_STATES, Store, WAITING_FOR_WORKER
from worker import locked

ROOT = Path(__file__).resolve().parent

SETUP = """Command-line workers (Linux, WSL2, servers, Codespaces)
Copy this repository to the machine and install Python 3.12+ and the evaluator's tools. Save the credential below in a private device.token file. For a custom workload, use the evaluator command and environment from your Worker JSON."""


def campaign_label(path):
    path = Path(path)
    return path.parent.name if path.stem.startswith("campaign") else path.stem


def start_service(store, args):
    coordinator = server(store, args.bind, args.port, args.cert, args.key)
    coordinator.daemon_threads = False
    threading.Thread(target=coordinator.serve_forever, daemon=True).start()
    return coordinator


def maintenance(store, errors, stop):
    while not stop.is_set():
        try:
            journal(store)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            message = getattr(exc, "stderr", None) or str(exc)
            if errors.empty():
                errors.put(message.strip())
        stop.wait(2)


def desktop(store, args, coordinator, errors, tunnel=None):
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    from desktop_attempt import detail_window, duration, heading, number, open_attempt, status_text, when
    from desktop_fields import scrollable
    from desktop_geometry import size_window
    from desktop_tour import Step, Tour, offer, tour_button, walk_tour
    from desktop_theme import dark_theme, stat_card

    window = tk.Tk()
    window.title("TrialFleet Coordinator")
    size_window(window, (1240, 820), (800, 500))
    style, text_widget, navy, field, ink = dark_theme(window)
    outer = ttk.Frame(window, padding=(22, 18))
    outer.pack(fill="both", expand=True)
    bar = ttk.Frame(outer)
    bar.pack(fill="x")
    brand = ttk.Frame(bar)
    brand.pack(side="left")
    title_row = ttk.Frame(brand)
    title_row.pack(anchor="w")
    ttk.Label(title_row, text="◆", style="Brand.TLabel").pack(side="left", padx=(0, 8))
    ttk.Label(title_row, text="TrialFleet", style="Title.TLabel").pack(side="left")
    policy_name = ("custom policy" if args.policy else "ordered sweep" if store.ordered_sweep
                   else store.campaign.get("policy", "auto").replace("auto", "TPE"))
    ttk.Label(brand, style="Muted.TLabel",
              text=f"{campaign_label(args.campaign)} · adapter {store.campaign['adapter']} · {policy_name} search · "
                   f"listening on {args.bind}:{args.port}").pack(anchor="w", pady=(2, 0))
    state = tk.StringVar()
    kpi = {key: tk.StringVar(value="—") for key in ("best", "trials", "running", "workers")}
    summary = tk.StringVar(value="Waiting for a verified result")
    progress = tk.StringVar()
    status = tk.StringVar()
    journal_state = tk.BooleanVar(value=store.setting("journal"))
    notifications = queue.Queue()
    model = {"trials": {}, "devices": {}, "attempts": {}, "best": None}

    def set_status(text):
        status.set(text)

    def toggle():
        paused = store.setting("paused", not store.setting("paused"))
        set_status("Dispatch paused. Active work can finish." if paused else "Dispatch enabled.")
        refresh_state()

    def refresh_state():
        paused = store.setting("paused")
        state.set("● PAUSED" if paused else "● DISPATCHING")
        state_pill.configure(style="Pill.TLabel" if paused else "Live.Pill.TLabel")
        pause.configure(text="Start dispatch" if paused else "Pause dispatch")

    pause = ttk.Button(bar, command=toggle, style="Primary.TButton")
    pause.pack(side="right")
    state_pill = ttk.Label(bar, textvariable=state, style="Pill.TLabel")
    state_pill.pack(side="right", padx=12)
    cards = ttk.Frame(outer)
    cards.pack(fill="x", pady=(16, 12))
    objectives = store.campaign["objectives"]
    # The headline card shows the best trial's "score_metric" under "score_label".
    # Without them it shows the single heaviest objective, or the combined score when objectives tie.
    weights = {name: spec.get("weight", 1) if isinstance(spec, dict) else 1 for name, spec in objectives.items()}
    heaviest = [name for name, weight in weights.items() if weight == max(weights.values())]
    primary = store.campaign.get("score_metric") or (heaviest[0] if len(heaviest) == 1 else None)
    label_override = store.campaign.get("score_label")
    best_label = label_override or ("Best score" if primary else "Combined score")
    best_caption = tk.StringVar(value=best_label.upper())
    for column, (key, label) in enumerate(((("best", best_label)), ("trials", "Trials passed"),
                                           ("running", "Running now"), ("workers", "Workers online"))):
        cards.columnconfigure(column, weight=1, uniform="kpi")
        stat_card(cards, best_caption if key == "best" else label, kpi[key], accent=key == "best").grid(
            row=0, column=column, sticky="nsew", padx=(0 if column == 0 else 10, 0))
    best_box = ttk.Frame(outer, style="Card.TFrame", padding=(16, 12))
    best_box.pack(fill="x", pady=(0, 10))
    ttk.Label(best_box, text="BEST VERIFIED RESULT", style="Eyebrow.Panel.TLabel").pack(anchor="w")
    ttk.Label(best_box, textvariable=summary, font=("Segoe UI", 12, "bold"), style="Panel.TLabel",
              wraplength=1100).pack(anchor="w", pady=(4, 0))
    ttk.Label(best_box, textvariable=progress, style="Muted.Panel.TLabel").pack(anchor="w", pady=(6, 0))
    options = ttk.Frame(best_box, style="Panel.TFrame")
    options.pack(fill="x", pady=(8, 0))
    ttk.Checkbutton(options, text="Commit verified improvements to local Git journal",
                    variable=journal_state, command=lambda: store.setting("journal", journal_state.get()
                    )).pack(side="left")

    def submit(task, label):
        def run():
            try:
                notifications.put(str(task()))
            except (ValueError, OSError, subprocess.SubprocessError) as exc:
                notifications.put(f"{label} failed: {exc}")
        threading.Thread(target=run, daemon=True).start()

    def export_result(lease):
        if not lease:
            set_status("Select a verified passing attempt to export.")
            return
        folder = filedialog.askdirectory(parent=window, title="Export verified results")
        if folder:
            set_status("Exporting verified result and checking its archive.")
            submit(lambda: f"Exported to {export(store, lease, folder)}", "Export")

    ttk.Button(options, text="Export best",
               command=lambda: export_result((model["best"] or {}).get("attempt"))).pack(side="right")

    notebooks = ttk.Notebook(outer)
    notebooks.pack(fill="both", expand=True)

    def tab(name):
        frame = ttk.Frame(notebooks, padding=8)
        notebooks.add(frame, text=name)
        return frame

    def table(parent, columns, height=10):
        panel = ttk.Frame(parent)
        panel.pack(fill="both", expand=True)
        widget = ttk.Treeview(panel, columns=[name for name, _ in columns], show="headings",
                              height=height, selectmode="browse")
        for name, width in columns:
            widget.heading(name, text=name)
            widget.column(name, width=width, minwidth=70)
        scroll = ttk.Scrollbar(panel, command=widget.yview)
        widget.configure(yscrollcommand=scroll.set)
        widget.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        return widget

    history = tab("Trials and attempts")
    pool = tab("Trial pool")
    pool_tools = ttk.Frame(pool)
    pool_tools.pack(fill="x", pady=(0, 8))
    pool_view = table(pool, [("Trial", 120), ("Phase", 80), ("State", 120), ("Parameters", 230), ("Reason", 370)])
    devices = tab("Devices")
    pareto = tab("Trade-offs")
    tools = ttk.Frame(history)
    tools.pack(fill="x", pady=(0, 8))
    device_tools = ttk.Frame(devices)
    device_tools.pack(fill="x", pady=(0, 8))
    history_view = table(history, [("Trial", 66), ("Phase", 80), ("Device", 145), ("Status", 126),
                                   ("Started", 145), ("Objectives", 300), ("Attempt", 120)])
    has_qualification = "qualification" in store.campaign
    device_columns = [("Device", 170), ("State", 130)]
    if has_qualification:
        device_columns.append(("Qualification", 150))
    device_columns.extend([("CPU / logical CPUs", 148), ("RAM", 130), ("Free disk", 110), ("GPU", 200),
                           ("Slots / max", 90)])
    device_view = table(devices, device_columns)
    pareto_view = table(pareto, [("Trial", 70), ("Device", 160), ("Objectives", 380), ("Attempt", 160)])
    ttk.Label(outer, textvariable=status, wraplength=1100, padding=(0, 8),
              style="Muted.TLabel").pack(anchor="w")

    def selected(widget):
        return next(iter(widget.selection()), None)

    def show_attempt(widget=history_view, lease=None):
        lease = lease or selected(widget)
        if not lease:
            return

        def fetch():
            attempt = store.outcome(lease)
            data = {name: attempt[name] for name in ("trial", "phase", "status", "started", "ended",
                                                     "metrics", "params", "threads", "slots", "log_bytes",
                                                     "artifact_sha")}
            device = attempt["device"]
            machine = model["devices"].get(device, {})
            data["status"] = coordinator_reporting(attempt, machine.get("health", {})) or data["status"]
            data["device"] = machine.get("name", device[:12])
            data["objectives"] = objectives
            data["artifact"] = (f"{attempt['artifact_bytes'] / 1024:.1f} KiB"
                                if attempt["artifact_sha"] else "None")
            result = attempt["result"]
            data["problem"] = result.get("error") or result.get("message") or result.get("reason")
            if data["status"] == "passed" and data["phase"] == "verify" and all(
                    name in data["metrics"] for name in objectives):
                passed = (model["trials"][row["trial"]]["metrics"] for row in model["attempts"].values()
                          if row["status"] == "passed" and model["trials"][row["trial"]]["phase"] == "verify")
                scores = [score(store.campaign, metrics) for metrics in passed
                          if all(name in metrics for name in objectives)]
                mine = score(store.campaign, data["metrics"])
                data["rank"] = f"#{sum(value < mine for value in scores) + 1} of {len(scores)}"
            return data, store.attempt_events(lease)

        def read_log():
            stream = io.BytesIO()
            store.evidence(lease, "log", stream, tail_bytes=28000)
            return stream.getvalue().decode("utf-8", errors="replace")

        return open_attempt(window, lease, fetch, read_log, text_widget, set_status)

    def show_device():
        device = selected(device_view)
        if not device:
            return
        dialog, holder = detail_window(window, "Device details", (1040, 760))
        title = tk.StringVar(master=dialog)
        subtitle = tk.StringVar(master=dialog)
        ttk.Label(holder, textvariable=title, style="Title.TLabel").pack(anchor="w")
        ttk.Label(holder, textvariable=subtitle, style="Muted.TLabel").pack(anchor="w", pady=(2, 0))
        page = scrollable(holder, padding=(0, 0, 14, 10))
        summary = tk.StringVar(master=dialog)
        ttk.Label(page, textvariable=summary, justify="left").pack(anchor="w", pady=(8, 12))
        heading(page, "Attempts  (double-click to open)")
        attempts_table = table(page, [("Trial", 70), ("Phase", 105), ("Status", 105),
                                     ("Started", 155), ("Took", 85), ("Objectives", 300)])
        attempts_table.bind("<Double-1>", lambda _event: show_attempt(lease=selected(attempts_table)))

        def draw():
            if not dialog.winfo_exists():
                return
            machine = model["devices"].get(device)
            if not machine:
                dialog.destroy()
                return
            seen = machine.get("seen")
            online = bool(machine.get("enabled") and seen and time.time() - seen < store.offline_seconds)
            health = machine.get("health", {})
            title.set(f"{machine.get('name', device[:12])}  ·  {'Online' if online else 'Offline'}")
            subtitle.set(f"Worker {device[:12]}  ·  last seen {when(seen)}  ·  {machine.get('slots', '—')} trial slot(s)")
            from worker_app import describe_health
            qualification = machine.get("qualification")
            summary.set(describe_health(health) + (f"\nWorker test: {status_text(qualification['status'])}"
                                                  if qualification else ""))
            rows = sorted((store.outcome(lease) for lease, row in model["attempts"].items()
                           if row["device"] == device), key=lambda row: row["started"], reverse=True)
            values = {}
            for row in rows:
                objectives = ", ".join(f"{name} {number(row['metrics'][name])}" for name in store.campaign["objectives"]
                                       if name in row["metrics"])
                values[row["id"]] = (row["trial"], "Worker test" if row["phase"] == "qualify" else row["phase"],
                                     coordinator_reporting(row, health) or status_text(row["status"]), when(row["started"]),
                                     duration(row["started"], row["ended"]), objectives)
            sync(attempts_table, values)
            dialog.after(1500, draw)

        draw()
        return dialog

    def device_dialog(device=None):
        dialog = tk.Toplevel(window, bg=navy)
        title = "Reconfigure device" if device else "Add a worker"
        dialog.title(title)
        size_window(dialog, (720, 560), (540, 420))
        panel = ttk.Frame(dialog, padding=18)
        panel.pack(fill="both", expand=True)
        remote = bool(args.cert) or tunnel is not None
        ttk.Label(panel, text=title if device else "Add a worker in 3 steps",
                  style="Title.TLabel").pack(anchor="w")
        steps = ("Generate a join code with the current Coordinator address. On the same Worker, "
                 "paste it into Join code and start the Worker with its existing data folder."
                 if device else
                 "1.  Install TrialFleet Worker on the computer that will run trials.\n"
                 "2.  Name that computer below and click Create join code.\n"
                 "3.  In the Worker app, paste the code into Join code and click Start worker.")
        ttk.Label(panel, text=steps, justify="left", wraplength=620).pack(anchor="w", pady=(8, 10))
        if not remote:
            ttk.Label(panel, wraplength=660, style="Muted.TLabel", text=(
                "To connect workers on another computer, reopen the campaign with Local network or Internet "
                "in Worker connections.")
                ).pack(anchor="w", pady=(0, 8))
        form = ttk.Frame(panel)
        form.pack(fill="x")
        form.columnconfigure(1, weight=1)
        name = tk.StringVar(value=model["devices"][device]["name"] if device else "")
        address = tk.StringVar(value="" if tunnel else worker_endpoint(args.bind, args.port, args.cert))
        ttk.Label(form, text="Worker name").grid(row=0, column=0, sticky="w", padx=(0, 12), pady=4)
        entry = ttk.Entry(form, textvariable=name, state="readonly" if device else "normal")
        entry.grid(row=0, column=1, sticky="ew", pady=4)
        entry.focus_set()
        ttk.Label(form, text="Coordinator address").grid(row=1, column=0, sticky="w", padx=(0, 12), pady=4)
        ttk.Entry(form, textvariable=address, state="readonly" if tunnel else "normal").grid(
            row=1, column=1, sticky="ew", pady=4)
        result = ttk.Frame(panel)
        output = text_widget(result, height=4, wrap="char", font=("Consolas", 9), padx=6, pady=6)
        output.pack(fill="x")
        copy_row = ttk.Frame(result)
        copy_row.pack(fill="x", pady=(6, 0))
        note = ttk.Label(result, wraplength=660, style="Muted.TLabel", text=(
            "The code is this worker's password: send it privately and use a new code for every computer. "
            "If Windows asks whether to allow the coordinator on your network, choose Allow."))
        note.pack(anchor="w", pady=(6, 0))
        secret = {}

        def copy(text):
            window.clipboard_clear()
            window.clipboard_append(text)
            set_status("Copied. Paste it into the Worker app.")

        def add():
            endpoint = tunnel.endpoint if tunnel else address.get().strip()
            if tunnel and not endpoint:
                return
            if not name.get().strip():
                messagebox.showinfo("Add a worker", "Enter a name for the worker computer.", parent=dialog)
                return
            try:
                ca = self_signed_pem(args.cert)
                read_code(make_code(endpoint, "preview.preview", ca))
            except (OSError, ValueError):
                messagebox.showerror(title, "Check the Coordinator address and certificate.", parent=dialog)
                return
            if device and not messagebox.askyesno(
                    title, f"Generate a new join code for {name.get()}? Its previous code will stop working "
                    "immediately. Apply the new code after the Worker has finished any active work.",
                    icon="warning", default="no", parent=dialog):
                return
            try:
                enrolled, token = (device, store.reconfigure_device(device)) if device else store.enroll(name.get())
            except (sqlite3.Error, ValueError) as exc:
                messagebox.showerror(title, str(exc), parent=dialog)
                return
            secret["credential"] = f"{enrolled}.{token}"
            discovery = tunnel.publisher.settings if tunnel and tunnel.publisher else None
            code = make_code(endpoint, secret["credential"], ca, discovery)
            output.configure(state="normal")
            output.insert("end", code)
            output.configure(state="disabled")
            ttk.Button(copy_row, text="Copy join code", style="Primary.TButton",
                       command=lambda: copy(code)).pack(side="left")
            result.pack(fill="x", pady=10, before=expandable)
            button.configure(state="disabled")
            set_status(f"Created a join code for {name.get().strip()}. It appears online once its worker starts.")

        button = ttk.Button(panel, text="Generate new join code" if device else "Create join code",
                            command=add, style="Primary.TButton")
        button.pack(anchor="w", pady=(10, 0))
        if tunnel:
            tunnel_note = ttk.Label(panel, wraplength=660, style="Muted.TLabel")
            tunnel_note.pack(anchor="w")

            def refresh_endpoint():
                if secret:
                    return
                available = tunnel.endpoint
                address.set(available or "")
                button.configure(state="normal" if available else "disabled")
                if tunnel.error:
                    message = tunnel.error
                elif tunnel.discovery_error:
                    message = tunnel.discovery_error
                elif tunnel.url and not available:
                    message = "The Internet tunnel disconnected. Reopen the campaign to restart it."
                elif available and tunnel.publisher and tunnel.provider == "localhost.run":
                    message = "localhost.run connected. Preparing Cloudflare for faster transfers…"
                elif available:
                    message = (f"{tunnel.provider} connected. Workers can discover new addresses automatically."
                               if tunnel.publisher else
                               f"{tunnel.provider} connected. This temporary address may change after a disconnect."
                               if tunnel.temporary else
                               "Stable tunnel address is ready for workers on other networks.")
                elif tunnel.waiting_for_endpoint:
                    message = "Checking public addresses against the Worker API…"
                else:
                    message = ("Trying free tunnel providers in parallel…" if tunnel.temporary else
                               "Starting the configured Internet tunnel…")
                tunnel_note.configure(text=message)
                if button.winfo_manager() and not secret:
                    dialog.after(700, refresh_endpoint)

            refresh_endpoint()
        setup = ttk.Frame(panel)
        instructions = text_widget(setup, height=12, wrap="word", padx=8, pady=8)
        instructions.pack(fill="both", expand=True)

        def toggle_setup():
            if setup.winfo_manager():
                setup.pack_forget()
                expandable.configure(text="Command-line setup")
                return
            ca = " --ca coordinator-ca.pem" if args.cert and self_signed_pem(args.cert) else ""
            adapter = store.campaign["adapter"]
            custom = "" if adapter == "mock" else (
                f" --adapter-name \"{adapter}\" --adapter-command python3 evaluator.py"
            )
            instructions.configure(state="normal")
            instructions.delete("1.0", "end")
            instructions.insert("1.0", SETUP + "\n\nCredential (after generating a join code):\n" +
                                secret.get("credential", "(create a join code first)") +
                                "\n\npython worker.py --endpoint " + address.get().strip() +
                                f" --credential-file device.token{ca} --state worker-state{custom}" + (
                                    "\n\nSave coordinator-ca.pem from " + str(args.cert) if ca else ""))
            instructions.configure(state="disabled")
            setup.pack(fill="both", expand=True, pady=8)
            expandable.configure(text="Hide command-line setup")

        expandable = ttk.Button(panel, text="Command-line setup", command=toggle_setup)
        expandable.pack(anchor="w", pady=(12, 0))
        return dialog

    def remove_device():
        device = selected(device_view)
        if not device:
            return
        label = model["devices"][device]["name"]
        if messagebox.askyesno("Remove device", f"Remove {label} and requeue its active trials?",
                               parent=window):
            store.remove(device)
            set_status(f"Removed {label}. Its attempt history is available.")

    def reconfigure_device():
        device = selected(device_view)
        if not device:
            set_status("Select a device to reconfigure.")
            return
        device_dialog(device)

    def delete_device():
        device = selected(device_view)
        if not show_removed.get() or not device:
            set_status("Select a removed device to delete.")
            return
        name = model["devices"][device]["name"]
        if not messagebox.askyesno(
                "Delete removed device", f"Permanently delete {name}, including its Coordinator history, "
                "logs, results and artifacts from linked campaigns? A device that produced a best run is protected. "
                "Open older campaigns with this worker registry before deleting.",
                icon="warning", default="no", parent=window):
            return
        try:
            store.delete_device(device)
        except (sqlite3.Error, ValueError) as exc:
            messagebox.showerror("Delete removed device", str(exc), parent=window)
            return
        set_status(f"Deleted {name}.")
        refresh(reschedule=False)

    def reconnect_device():
        device = selected(device_view)
        if not device:
            set_status("Select a device to reconnect.")
            return
        try:
            store.request_reconnect(device)
        except ValueError as exc:
            set_status(str(exc))
            return
        name = model["devices"][device]["name"]
        set_status(f"Reconnect requested for {name}. Its running worker will retry when reachable.")

    def test_worker():
        device = selected(device_view)
        if not device:
            set_status("Select a device to test.")
            return
        try:
            trial = store.queue_qualification(device)
        except ValueError as exc:
            set_status(str(exc))
            return
        name = model["devices"][device]["name"]
        set_status(f"Queued qualification {trial} for {name}. It can run while dispatch is paused.")

    def verify_worker():
        device = selected(device_view)
        if not device:
            set_status("Select a worker to verify.")
            return
        name = model["devices"][device]["name"]
        if not messagebox.askyesno(
            "Verify worker",
            f"Skip the worker test for {name} and allow it to receive jobs? "
            "This records your approval without test evidence and cancels any pending test for this worker.",
            icon="warning", default="no", parent=window,
        ):
            return
        try:
            store.verify_worker(device)
        except ValueError as exc:
            set_status(str(exc))
        else:
            set_status(f"{name} was verified by the Coordinator operator.")

    def start_mock_worker():
        registry = store.workers_path or store.path
        folder = registry.parent / (registry.stem + "-local-mock-worker")
        folder.mkdir(exist_ok=True)
        token = folder / "device.token"
        if not token.exists():
            device, secret = store.enroll("Coordinator machine")
            with os.fdopen(os.open(token, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
                file.write(f"{device}.{secret}\n")
        if args.cert or args.bind != "127.0.0.1":
            set_status("Use Add device instructions for this coordinator endpoint.")
            return
        stop_file = folder / "worker.stop"
        args_list = [*worker_command(), "--credential-file", str(token.resolve()),
                     "--state", str(folder.resolve()), "--endpoint", f"http://127.0.0.1:{args.port}",
                     "--stop-file", str(stop_file.resolve())]
        flags = hidden_window()
        if local_process[0] and local_process[0].poll() is None:
            set_status("Local worker is already running.")
            return
        stop_file.unlink(missing_ok=True)
        local_stop[0] = stop_file
        with (folder / "worker.log").open("ab") as file:
            local_process[0] = spawn_child(args_list, stdout=file, stderr=subprocess.STDOUT,
                                           stdin=subprocess.DEVNULL, creationflags=flags)
        set_status("Started the local mock worker.")

    def export_csv():
        destination = filedialog.asksaveasfilename(parent=window, defaultextension=".csv",
                                                  filetypes=[("CSV", "*.csv")])
        if not destination:
            return
        rows = [store.outcome(lease) for lease in model["attempts"]]
        fields = ("id", "trial", "device", "phase", "status", "started", "ended",
                  "threads", "params", "metrics", "result", "artifact_sha")
        with Path(destination).open("w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fields, extrasaction="ignore")
            writer.writeheader()
            for row in rows:
                writer.writerow({k: json.dumps(v) if isinstance(v, dict) else v for k, v in row.items()})
        set_status(f"Exported {len(rows)} attempts.")

    def requeue_held():
        lease = selected(history_view)
        attempt = model["attempts"].get(lease)
        if not attempt or attempt["status"] != WAITING_FOR_WORKER:
            return
        if not messagebox.askyesno(
                "Requeue trial", f"Requeue trial {attempt['trial']}? Its original worker may still be running "
                "or holding an unreported result. A different worker could run the same trial.",
                icon="warning", default="no", parent=window):
            return
        try:
            outcome = store.requeue_held(lease)
        except ValueError as exc:
            set_status(str(exc))
        else:
            set_status("Trial returned to the pool." if outcome == "queued" else "Trial reached its attempt limit.")
        refresh(reschedule=False)

    def update_requeue(_event=None):
        held = model["attempts"].get(selected(history_view), {}).get("status") == WAITING_FOR_WORKER
        retry_button.configure(state="normal" if held else "disabled")

    def pool_selection():
        item = selected(pool_view)
        return item, model["trials"].get(int(item)) if item and item.isdecimal() else None

    def update_pool_actions(_event=None):
        item, trial = pool_selection()
        status = trial["status"] if trial else None
        repeat_trial.configure(state="normal" if status in REPEATABLE_TRIAL_STATES else "disabled")
        interrupt_trial.configure(state="normal" if status == "running" else "disabled")
        skip_trial.configure(state="normal" if status == "queued" or (item and item.startswith("seed-"))
                             else "disabled")

    def manage_pool(action):
        item, trial = pool_selection()
        if not item:
            return
        target = f"Trial {trial['id']}" if trial else "this planned seed"
        title, question = {
            "interrupt": ("Interrupt trial", f"Stop the active attempt for {target}? Its saved logs stay in history."),
            "repeat": ("Run again", f"Queue a fresh run of {target}? The Coordinator assigns it when an eligible "
                                    "worker checks in with a free slot. Previous attempts stay in history."),
            "cancel": ("Skip trial", f"Remove {target} from dispatch? An active attempt must be interrupted separately."),
        }[action]
        if not messagebox.askyesno(title, question, parent=window, default="no"):
            return
        try:
            if trial:
                changed = store.manage_trial(trial["id"], action)
            elif action == "cancel" and item.startswith("seed-"):
                changed = store.cancel_seed(int(item.removeprefix("seed-")) - 1)
            else:
                return
        except (ValueError, OSError, sqlite3.Error) as exc:
            refresh(reschedule=False)
            set_status(str(exc))
            messagebox.showwarning(title, str(exc), parent=window)
            return
        refresh(reschedule=False)
        if action == "repeat":
            fresh = str(changed)
            if pool_view.exists(fresh):
                pool_view.selection_set(fresh)
                pool_view.see(fresh)
            set_status(f"Trial {changed} is a fresh run of {target}. Dispatch assigns it automatically.")
        else:
            verb = "interrupted" if action == "interrupt" else "skipped"
            set_status(f"Trial {changed} {verb}.")

    def open_pool_attempt(_event=None):
        _, trial = pool_selection()
        if trial:
            attempt = next((row["id"] for row in model["attempts"].values() if row["trial"] == trial["id"]), None)
            if attempt:
                show_attempt(lease=attempt)

    repeat_trial = ttk.Button(pool_tools, text="Run again", command=lambda: manage_pool("repeat"), state="disabled")
    interrupt_trial = ttk.Button(pool_tools, text="Interrupt trial", command=lambda: manage_pool("interrupt"),
                                 state="disabled")
    skip_trial = ttk.Button(pool_tools, text="Skip trial", command=lambda: manage_pool("cancel"), state="disabled")
    for button in (repeat_trial, interrupt_trial, skip_trial):
        button.pack(side="left", padx=(0, 6))
    pool_view.bind("<<TreeviewSelect>>", update_pool_actions)
    pool_view.bind("<Double-1>", open_pool_attempt)

    ttk.Button(tools, text="View attempt and logs", command=show_attempt).pack(side="left")
    ttk.Button(tools, text="Export history CSV", command=export_csv).pack(side="left", padx=6)
    ttk.Button(tools, text="Export selected", command=lambda: export_result(selected(history_view))).pack(side="left")
    retry_button = ttk.Button(tools, text="Requeue held trial", command=requeue_held, state="disabled")
    if store.hold_expired:
        retry_button.pack(side="left", padx=6)
        history_view.bind("<<TreeviewSelect>>", update_requeue)
    active_tools = ttk.Frame(device_tools)
    active_tools.pack(side="left")
    ttk.Button(active_tools, text="Add device", command=device_dialog).pack(side="left")
    if has_qualification:
        ttk.Button(active_tools, text="Test worker", command=test_worker, style="Primary.TButton").pack(
            side="left", padx=(6, 0))
        ttk.Button(active_tools, text="Verify worker", command=verify_worker).pack(side="left", padx=(6, 0))
    ttk.Button(active_tools, text="Reconnect", command=reconnect_device).pack(side="left", padx=6)
    ttk.Button(active_tools, text="Reconfigure", command=reconfigure_device).pack(side="left", padx=(0, 6))
    ttk.Button(active_tools, text="Remove device", command=remove_device).pack(side="left")
    view_button = ttk.Button(device_tools, text="View device", command=show_device)
    view_button.pack(side="left", padx=6)
    show_removed = tk.BooleanVar(value=False)
    delete_button = ttk.Button(device_tools, text="Delete", command=delete_device)

    def switch_devices():
        if show_removed.get():
            active_tools.pack_forget()
            delete_button.pack(side="left", padx=(0, 6), before=removed_toggle)
        else:
            delete_button.pack_forget()
            active_tools.pack(side="left", before=view_button)
        refresh(reschedule=False)

    removed_toggle = ttk.Checkbutton(device_tools, text="Removed devices", variable=show_removed,
                                     command=switch_devices)
    removed_toggle.pack(side="left", padx=8)
    local_process = [None]
    local_stop = [None]
    if store.campaign["adapter"] == "mock":
        ttk.Button(device_tools, text="Start local mock worker", command=start_mock_worker).pack(side="right")
    history_view.bind("<Double-1>", lambda _event: show_attempt())
    device_view.bind("<Double-1>", lambda _event: show_device())
    pareto_view.bind("<Double-1>", lambda _event: show_attempt(pareto_view))

    def sync(widget, rows):
        for index, (key, values) in enumerate(rows.items()):
            if widget.exists(key):
                if tuple(map(str, widget.item(key, "values"))) != tuple(map(str, values)):
                    widget.item(key, values=values)
                if widget.index(key) != index:
                    widget.move(key, "", index)
            else:
                widget.insert("", index, iid=key, values=values)
        for key in set(widget.get_children()) - rows.keys():
            widget.delete(key)

    refresh_error = None

    def refresh(reschedule=True):
        nonlocal refresh_error
        try:
            refresh_dashboard()
        except Exception as exc:
            refresh_error = f"Dashboard refresh failed. Retrying. {exc}"
            progress.set("Dashboard data is stale. Retrying…")
            for value in kpi.values():
                value.set("—")
            set_status(refresh_error)
        else:
            if refresh_error is not None and status.get() == refresh_error:
                set_status("Dashboard refreshed.")
            refresh_error = None
        finally:
            if reschedule:
                window.after(1800, refresh)

    def refresh_dashboard():
        trials, machines, attempts, best = store.snapshot()
        model.update(trials={r["id"]: r for r in trials}, devices={r["id"]: r for r in machines},
                     attempts={r["id"]: r for r in attempts}, best=best)
        now = time.time()
        counts = Counter(row["status"] for row in trials if row["phase"] != "qualify")
        queued = counts["queued"]
        waiting = {row["trial"] for row in attempts if row["status"] == WAITING_FOR_WORKER}
        running = counts["running"] - len(waiting)
        budget = store.campaign["budget"]
        deadline = store.campaign.get("deadline_epoch")
        note = ""
        if deadline:
            note = " • Deadline " + time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(deadline))
        if has_qualification:
            qualified = sum(row["enabled"] and row["qualification"]["status"] == "passed"
                            for row in machines)
            note += f" • {qualified} verified workers"
        if waiting:
            note += f" • {len(waiting)} awaiting worker recovery"
        repeats = sum(row.get("retry_of") is not None for row in trials if row["phase"] != "qualify")
        manual_note = f" (+{repeats} manual)" if repeats else ""
        progress.set(f"{counts.total() - repeats}/{budget} allocated{manual_note} • {running} running • {queued} queued"
                     f" • {counts['passed']} passed • {counts['failed']} failed"
                     f" • {counts['interrupted'] + counts['cancelled']} stopped{note}")

        reports = {attempt["id"]: label for attempt in attempts
                   if (label := coordinator_reporting(attempt, model["devices"][attempt["device"]]["health"]))}
        reports_by_trial = {attempt["trial"]: reports[attempt["id"]] for attempt in attempts
                            if attempt["id"] in reports}

        def display_health(row):
            health = row["health"]
            online = row["seen"] and now - row["seen"] < store.offline_seconds
            active = sum(attempt["device"] == row["id"] and attempt["status"] == "running"
                         for attempt in attempts)
            state_text = ("Removed" if not row["enabled"] else "Awaiting worker" if not row["seen"]
                          else f"Online · {active} active" if online else "Stale")
            worker_reports = [reports[attempt["id"]] for attempt in attempts
                              if attempt["device"] == row["id"] and attempt["id"] in reports]
            if online and worker_reports:
                state_text = worker_reports[0] if len(worker_reports) == 1 else f"Reporting {len(worker_reports)} trials"
            if row["reconnect_pending"]:
                state_text = "Reconnect queued"
            elif row["enabled"] and row.get("campaign_blocked"):
                state_text = "Needs campaign fix"
            cpu = health.get("cpu_pct")
            gpu = ", ".join(f"{g['name']} ({g['usage_pct']}%)" if g["usage_pct"] is not None else g["name"]
                            for g in health.get("gpus", []))
            identification = (row["name"], state_text)
            if has_qualification:
                check = row["qualification"]["status"]
                label = {"untested": "Untested", "queued": "Test queued", "running": "Testing",
                         "passed": "Verified", "failed": "Test failed"}[check]
                if row["qualification"].get("result", {}).get("operator_verified"):
                    label = "Verified manually"
                if check == "queued" and online and health.get("threads", 0) < store.campaign["qualification"].get("threads", 1):
                    label = "Needs test threads"
                identification += (label,)
            return (*identification, f"{cpu:.0f}% / {health['cpus']}" if cpu is not None else "—",
                    f"{health['memory_free_mb'] / 1024:.1f} GiB free" if health else "—",
                    f"{health['disk_free_mb'] / 1024:.1f} GiB" if health else "—", gpu or "Unavailable",
                    f"{row['slots']} / {row['slot_limit']}" if row.get("slot_limit") is not None else "—")

        sync(device_view, {row["id"]: display_health(row) for row in machines
                           if bool(row["enabled"]) != show_removed.get()})
        planned = {}
        for row in trials:
            reason = json.loads(row.get("result") or "{}").get("reason", "")
            if row["phase"] != "qualify":
                trial_status = (WAITING_FOR_WORKER if row["id"] in waiting
                                else reports_by_trial.get(row["id"], row["status"]))
                label = f"{row['id']} (retry of {row['retry_of']})" if row.get("retry_of") else row["id"]
                planned[str(row["id"])] = (label, row["phase"], trial_status,
                                           json.dumps(row["params"], sort_keys=True), reason)
        known = {json.dumps(row["params"], sort_keys=True) for row in trials if row["phase"] != "qualify"}
        for index, seed in enumerate(store.campaign.get("seeds", []), 1):
            params = json.dumps(seed, sort_keys=True)
            if params not in known:
                planned[f"seed-{index}"] = ("—", "—", "Planned seed", params, "")
        sync(pool_view, planned)
        update_pool_actions()

        def attempt_values(row):
            trial = model["trials"][row["trial"]]
            device = model["devices"][row["device"]]["name"]
            metrics = ", ".join(f"{key} {value:.5g}" for key, value in trial["metrics"].items()
                                if key in store.campaign["objectives"]) if row["status"] == "passed" else ""
            phase = "Worker test" if trial["phase"] == "qualify" else trial["phase"]
            return (row["trial"], phase, device, reports.get(row["id"], row["status"]),
                    time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(row["started"])),
                    metrics, row["id"][:12])

        rows = {row["id"]: attempt_values(row) for row in attempts}
        sync(history_view, rows)
        update_requeue()
        verified = [row for row in attempts if row["status"] == "passed" and
                    model["trials"][row["trial"]]["phase"] == "verify"]
        vectors = [vector(store.campaign, model["trials"][row["trial"]]["metrics"]) for row in verified]
        sync(pareto_view, {lease: (rows[lease][0], rows[lease][2], rows[lease][5], rows[lease][6])
                           for index in frontier(vectors) for lease in (verified[index]["id"],)})
        online_count = sum(bool(row["enabled"] and row["seen"] and now - row["seen"] < store.offline_seconds)
                           for row in machines)
        kpi["trials"].set(f"{counts['passed']} / {budget}")
        kpi["running"].set(str(running))
        kpi["workers"].set(f"{online_count} / {sum(bool(row['enabled']) for row in machines)}")
        if best:
            top = rows[best["attempt"]]
            metrics = model["trials"][model["attempts"][best["attempt"]]["trial"]]["metrics"]
            if primary in metrics:
                kpi["best"].set(f"{metrics[primary]:.4g}")
            else:
                base = baseline_score(store.campaign, (model["trials"][row["trial"]] for row in verified))
                if base:
                    change = (base - best["score"]) / abs(base)
                    kpi["best"].set(f"{abs(change):.1%} {'better' if change > 0 else 'worse'}"
                                    if change else "0.0% change")
                    best_caption.set((label_override or "Combined vs baseline").upper())
                else:
                    kpi["best"].set(f"{best['score']:.4g}")
                    best_caption.set(best_label.upper())
            summary.set(f"Trial {top[0]}  ·  {top[5]}  ·  on {top[2]}")
        for messages in (errors, notifications):
            while not messages.empty():
                set_status(messages.get_nowait())

    demo = store.campaign["adapter"] == "mock"
    name = campaign_label(args.campaign)

    def start_demo():
        if store.setting("paused"):
            toggle()
        start_mock_worker()
        notebooks.select(history)
        set_status("Demo started: a local mock worker is running trials. Watch them arrive below.")

    def add_worker_now():
        notebooks.select(devices)
        device_dialog()

    tour_steps = [
        Step(hero=True, next_label="Start the tour", title="Welcome to your TrialFleet dashboard", body=(
            f"This is the live control room for **{name}**. From here you add computers, start the search, "
            "watch every trial and collect the best verified result.\n\n"
            + ("You opened the **demo campaign**, so you can try everything right now without any setup."
               if demo else "Your real campaign is loaded. Nothing runs until you start dispatch.")
            + "\n\nUse ← → to move and Esc to leave. Replay any time with **? Take the tour**.")),
        Step(section="Control", title="Start and pause the search", target=lambda: [state_pill, pause],
             side="below", body=(
            "**PAUSED** means no new trials are handed out; **DISPATCHING** means workers receive work.\n\n"
            "Pausing never kills running trials: they finish and report. It always opens paused, so you can add "
            "and test workers first.")),
        Step(section="Overview", title="The numbers that matter", target=lambda: cards, side="below", body=(
            f"- **{best_label}**: the best verified result so far.\n"
            "- **Trials passed**: finished trials out of the campaign's budget.\n"
            "- **Running now**: trials in progress on workers.\n"
            "- **Workers online**: connected computers out of those you added.")),
        Step(section="Overview", title="Best verified result", target=lambda: best_box, side="below", body=(
            "The winning trial, its metrics and the machine that ran it. A result only counts after a second, "
            "**verification** run reproduces it, so lucky one-offs never win.\n\n"
            "**Export best** saves the winner with its files. The checkbox also records each improvement in a "
            "local Git history.")),
        Step(section="Workers", title="Add the computers that do the work", before=lambda: notebooks.select(devices),
             target=lambda: device_tools, side="below", body=(
            "- **Add device** creates a **join code**. Paste it into the TrialFleet Worker app on that computer.\n"
            + ("- **Start local mock worker** runs a demo worker on this computer, no setup needed.\n" if demo else "")
            + ("- **Test worker** runs a known case first, so broken setups never pollute results.\n"
               if has_qualification else "")
            + "- **View device** (or double-click a row) shows its hardware, history and best trial.\n"
            "- **Reconnect** skips a worker's retry wait. **Reconfigure** gives the same device a new join code.\n"
            "- **Remove device** disables a device. Open **Removed devices** to review or delete its history.")),
        Step(section="Workers", title="Your fleet at a glance", before=lambda: notebooks.select(devices),
             target=lambda: device_view, side="above", body=(
            "See each computer's state, CPU usage, logical CPUs visible to the Worker, available memory and disk, "
            "GPU usage, and the currently allowed slots beside the Worker’s configured maximum. "
            "Workers start at their maximum. An out-of-memory result reduces slots, and a successful run "
            "at the reduced concurrency restores one slot.")),
        Step(section="Trials", title="Every trial, live", before=lambda: notebooks.select(history),
             target=lambda: history_view, side="above", body=(
            "Each row is one attempt: its trial number, **phase** (worker test, screen, or verify), the device, "
            "status and objective values.\n\n"
            "Double-click a row for its parameters, evaluator thread count, metrics, timeline and full log. **Export history CSV** gives "
            "you everything for a spreadsheet.")),
        Step(section="Results", title="Trade-offs between goals", before=lambda: notebooks.select(pareto),
             target=lambda: pareto_view, side="above", body=(
            "With several objectives there's rarely one winner. This tab lists the trials that **no other trial "
            "beats on every objective at once**, so you can pick the balance you prefer.")),
        Step(title="How a run flows", before=lambda: notebooks.select(history), body=(
            "- **1. Add workers** with join codes and start them.\n"
            + ("- **2. Test each worker** so only trusted machines get real work.\n" if has_qualification else "")
            + "- **Start dispatch.** The coordinator proposes settings with a smart search (TPE) and hands them out.\n"
            "- Workers run each trial and stream back metrics and logs.\n"
            "- Promising trials are **verified** on a second run; the best verified one becomes the winner.\n"
            "- Close any time: reopen the same campaign and database to **resume** exactly where you were.")),
        Step(title="You're ready" if not demo else "Try it now", action=(
            ("Start the demo", start_demo) if demo else ("Add a worker", add_worker_now)), next_label="Close",
            body=("Click **Start the demo** to start a local mock worker and dispatch. Trials appear in a few "
                  "seconds and the best score improves as the search learns." if demo else
                  "Click **Add a worker** to create your first join code. Then test the worker and start dispatch.")),
    ]
    dashboard_tour = Tour(window, tour_steps, "coordinator-dashboard")
    tour_button(bar, lambda: dashboard_tour.start()).pack(side="right", padx=(0, 12))
    offer(window, dashboard_tour, smoke=args.gui_smoke)

    def close_dashboard():
        """Closing never leaves work running: confirm, stop the local worker, then exit."""
        running = sum(row["status"] in {"running", WAITING_FOR_WORKER} for row in model["attempts"].values())
        local = bool(local_process[0] and local_process[0].poll() is None)
        if running or local:
            lines = []
            if running:
                lines.append(f"{running} attempt{'s are' if running != 1 else ' is'} still open. Remote workers "
                             "keep running and save their results locally while the Coordinator is offline.")
            if local:
                lines.append("The local mock worker on this computer will stop now.")
            if not messagebox.askyesno("Close TrialFleet Coordinator", "\n\n".join(lines) + "\n\nClose anyway?",
                                       icon="warning", default="no", parent=window):
                return
        set_status("Stopping…")
        window.configure(cursor="watch")
        window.update()
        stop_child(local_process[0], local_stop[0], tick=window.update)
        window.destroy()

    window.protocol("WM_DELETE_WINDOW", close_dashboard)
    refresh_state()
    refresh()
    if args.gui_smoke:
        dialog = device_dialog()
        opened = [dialog]
        if model["attempts"]:
            opened.append(show_attempt(lease=next(iter(model["attempts"]))))
        if model["devices"]:
            device_view.selection_set(next(iter(model["devices"])))
            opened.append(show_device())
        enrolled = next((device for device, row in model["devices"].items() if row["enabled"]), None)
        if enrolled:
            reconfigure = device_dialog(enrolled)
            assert reconfigure.title() == "Reconfigure device"
            opened.append(reconfigure)

        def descendants(widget):
            for child in widget.winfo_children():
                yield child
                yield from descendants(child)

        ttk_buttons = [child for child in descendants(dialog) if isinstance(child, ttk.Button)]
        control = next(button for button in ttk_buttons if button.cget("text") == "Command-line setup")
        assert style.lookup("Treeview", "background") == field
        assert style.lookup("Treeview", "foreground", ["selected"]) == "#ffffff"
        assert style.lookup("TEntry", "fieldbackground") == field
        assert {"Reconnect", "Reconfigure"} <= {child.cget("text") for child in active_tools.winfo_children()}
        assert not delete_button.winfo_manager()
        removed_toggle.invoke()
        assert delete_button.winfo_manager() and not active_tools.winfo_manager()
        removed_toggle.invoke()
        assert active_tools.winfo_manager() and not delete_button.winfo_manager()
        if has_qualification:
            assert "Qualification" in device_view["columns"]
            assert any(isinstance(child, ttk.Button) and child.cget("text") == "Test worker"
                       for child in active_tools.winfo_children())
        for box in [child for parent in opened for child in descendants(parent) if isinstance(child, tk.Text)]:
            assert box.cget("background") == field and box.cget("foreground") == ink
        control.invoke()
        assert control.cget("text") == "Hide command-line setup"
        control.invoke()
        assert control.cget("text") == "Command-line setup"
        walk_tour(dashboard_tour)
        hold = float(os.environ.get("TRIALFLEET_SMOKE_HOLD", "0"))
        window.after(int(hold * 1000) or 350, window.destroy)
    window.mainloop()
    stop_child(local_process[0], local_stop[0])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--campaign", type=Path, default=ROOT / "campaigns/mock.json")
    parser.add_argument("--db", type=Path, default=ROOT / ".state/mock.sqlite")
    parser.add_argument("--workers-db", type=Path, default=ROOT / ".state/workers.sqlite",
                        help="Persistent worker registry shared by campaigns")
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--cert")
    parser.add_argument("--key")
    parser.add_argument("--policy", type=Path, help="Trusted local Python proposal function")
    parser.add_argument("--qualification", type=Path, help="Worker qualification JSON override")
    parser.add_argument("--runtime-settings", type=Path, help="Coordinator connection settings JSON")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--internet", action="store_true", help="Start an outbound HTTPS tunnel")
    parser.add_argument("--gui-smoke", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    campaign = load_campaign(args.campaign, args.qualification)
    timing = validate_timing(json.loads(args.runtime_settings.read_text(encoding="utf-8"))) if args.runtime_settings else None
    policy = None
    if args.policy:
        campaign["policy_sha256"] = hashlib.sha256(args.policy.read_bytes()).hexdigest()
        policy = runpy.run_path(str(args.policy)).get("propose")
        if not callable(policy):
            raise ValueError("The policy file must define propose(campaign, trials, now, candidates)")
    registry = args.workers_db.resolve()
    registry.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(locked(registry.parent, registry.name + ".lock"))
        except (BlockingIOError, PermissionError) as exc:
            parser.error(f"The worker registry is already open or inaccessible: {exc}")
        store = Store(args.db, campaign, workers_path=registry, policy=policy, timing=timing,
                      hold_expired=args.internet)
        run_coordinator(store, args)


def run_coordinator(store, args):
    if args.internet and (args.bind != "127.0.0.1" or args.cert or args.key):
        raise ValueError("Internet mode requires the loopback HTTP listener (127.0.0.1).")
    publisher = None
    if args.internet:
        service = os.environ.get("TRIALFLEET_DISCOVERY_URL", "").strip()
        if not service:
            for path in (state_home() / "rendezvous-url.txt", ROOT / "rendezvous-url.txt"):
                if path.is_file():
                    service = path.read_text(encoding="utf-8").strip()
                    break
        if service:
            key_path, legacy_keys = store.discovery_key_paths()
            publisher = Publisher(service, key_path, legacy_keys)
    coordinator = start_service(store, args)
    tunnel = InternetTunnel(coordinator.server_address[1], publisher=publisher) if args.internet else None
    errors = queue.Queue()
    stop = threading.Event()
    housekeeping = threading.Thread(target=maintenance, args=(store, errors, stop), daemon=True)
    housekeeping.start()
    try:
        if args.headless:
            print(f"Listening on {coordinator.server_address}", flush=True)
            advertised = None
            while not stop.wait(2):
                if tunnel and tunnel.endpoint and tunnel.endpoint != advertised:
                    print(f"Internet address: {tunnel.endpoint}", flush=True)
                    advertised = tunnel.endpoint
                elif tunnel and not tunnel.publisher and not advertised and tunnel.error:
                    raise RuntimeError(tunnel.error)
                store.snapshot()
                while not errors.empty():
                    print(errors.get_nowait(), file=sys.stderr)
        else:
            desktop(store, args, coordinator, errors, tunnel)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        if tunnel:
            tunnel.close()
        coordinator.shutdown()
        coordinator.server_close()
        housekeeping.join()


if __name__ == "__main__":
    main()
