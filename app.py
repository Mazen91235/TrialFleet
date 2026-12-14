"""PPA coordinator desktop and headless entry points."""
import argparse
import contextlib
import csv
import io
import json
import os
import queue
import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path

from protocol import server
from records import export, journal
from search import frontier, load_campaign, vector
from store import Store
from worker import locked

ROOT = Path(__file__).resolve().parent

SETUP = """Linux
Copy this Agent folder to the worker. Install Python 3.12, and optionally psutil for process CPU, RSS and I/O. For PPA, use the accelerator's pinned LibreLane 3.0.14, Icarus 12 and Ciel sky130A. Set AGENT_PPA_REPO to the accelerator clone and AGENT_PDK_ROOT to the pinned Ciel version directory. Run the PPA preflight from README.md before enrollment.

Windows / WSL2
Run PPA workers from the Linux shell in WSL2. Keep the worker state and accelerator clone on its Linux filesystem. Native Windows can run the desktop and mock worker. For a desktop on this same Windows machine with WSL in NAT mode, append --windows-python /mnt/c/Python312/python.exe to the worker command below. Adjust the path if Windows Python is installed elsewhere. With mirrored networking, try localhost directly first.

GitHub Codespaces
Use a private Codespace with the same pinned Linux tools and a persistent /workspaces path. For HTTPS, pass the coordinator address and CA if needed. For SSH, run the tunnel command from README.md on the coordinator and then use the loopback worker command in the Codespace. Codespaces enforce idle and runtime limits.

Connection and credentials
Local or SSH-tunneled workers use http://127.0.0.1:8765. Workers connecting directly across machines use HTTPS. Save the displayed credential on the worker as device.token and restrict access to its owner. Use a separate credential for every worker. The enrolled device appears online after its first successful poll."""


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


def desktop(store, args, coordinator, errors):
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    window = tk.Tk()
    window.title("PPA Coordinator")
    window.geometry("1200x790")
    window.minsize(850, 620)
    navy = "#0d1626"
    panel_color = "#152237"
    field = "#101b2d"
    raised = "#1d2d45"
    border = "#344862"
    ink = "#e7eef8"
    muted = "#b0c0d6"
    accent = "#8bc5ff"
    selection = "#284e78"
    window.configure(bg=navy)
    style = ttk.Style(window)
    style.theme_use("clam")
    style.configure(".", background=navy, foreground=ink, bordercolor=border,
                    lightcolor=border, darkcolor=border, focuscolor=accent)
    style.configure("TFrame", background=navy)
    style.configure("Panel.TFrame", background=panel_color)
    style.configure("Panel.TLabel", background=panel_color)
    style.configure("Muted.TLabel", foreground=muted)
    style.configure("Muted.Panel.TLabel", foreground=muted)
    style.configure("TLabelFrame", background=panel_color, borderwidth=1, relief="solid")
    style.configure("TLabelFrame.Label", background=panel_color, foreground=accent,
                    font=("Segoe UI", 10, "bold"))
    style.configure("Treeview", background=field, fieldbackground=field, rowheight=29,
                    borderwidth=1, font=("Segoe UI", 10))
    style.configure("Treeview.Heading", background=raised, foreground=ink, relief="flat",
                    font=("Segoe UI", 10, "bold"), padding=(8, 6))
    style.map("Treeview.Heading", background=[("active", "#263b56")])
    style.map("Treeview", background=[("selected", selection)], foreground=[("selected", "#ffffff")])
    style.configure("TButton", background=raised, padding=(10, 6), borderwidth=1)
    style.map("TButton", background=[("disabled", panel_color), ("pressed", "#253a54"),
                                     ("active", "#293e5a")],
              foreground=[("disabled", "#8193ad")], bordercolor=[("focus", accent)])
    style.configure("Primary.TButton", background="#25598d", foreground="#ffffff")
    style.map("Primary.TButton", background=[("disabled", panel_color), ("pressed", "#224c75"),
                                             ("active", "#316ba3")])
    style.configure("TCheckbutton", background=panel_color, indicatorbackground=field,
                    indicatorforeground=ink, padding=(0, 3))
    style.map("TCheckbutton", background=[("active", raised)],
              indicatorbackground=[("selected", selection)])
    style.configure("TEntry", fieldbackground=field, insertcolor=ink, padding=(8, 6),
                    selectbackground=selection, selectforeground=ink)
    style.map("TEntry", bordercolor=[("focus", accent)])
    style.configure("TNotebook", background=navy, borderwidth=1, tabmargins=(0, 0, 0, 0))
    style.configure("TNotebook.Tab", background=field, foreground=muted, padding=(14, 8))
    style.map("TNotebook.Tab", background=[("selected", raised), ("active", panel_color)],
              foreground=[("selected", ink)])
    style.configure("Vertical.TScrollbar", background=border, troughcolor=field,
                    arrowcolor=muted, gripcount=0)
    style.map("Vertical.TScrollbar", background=[("active", "#496586")])

    def text_widget(parent, **options):
        return tk.Text(parent, bg=field, fg=ink, insertbackground=ink,
                       selectbackground=selection, selectforeground="#ffffff",
                       highlightbackground=border, highlightcolor=accent,
                       highlightthickness=1, bd=0, **options)

    outer = ttk.Frame(window, padding=18)
    outer.pack(fill="both", expand=True)
    bar = ttk.Frame(outer)
    bar.pack(fill="x")
    ttk.Label(bar, text="PPA Coordinator", font=("Segoe UI", 21, "bold"),
              foreground=ink).pack(side="left")
    state = tk.StringVar()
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
        state.set("Dispatch paused" if paused else "Dispatch enabled")
        pause.configure(text="Start dispatch" if paused else "Pause dispatch")

    pause = ttk.Button(bar, command=toggle, style="Primary.TButton")
    pause.pack(side="right")
    ttk.Label(bar, textvariable=state, padding=12, style="Muted.TLabel").pack(side="right")
    best_box = ttk.LabelFrame(outer, text="Best verified result", padding=12)
    best_box.pack(fill="x", pady=(12, 10))
    ttk.Label(best_box, textvariable=summary, font=("Segoe UI", 12, "bold"), style="Panel.TLabel",
              wraplength=950).pack(anchor="w")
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
    devices = tab("Devices")
    pareto = tab("Trade-offs")
    tools = ttk.Frame(history)
    tools.pack(fill="x", pady=(0, 8))
    device_tools = ttk.Frame(devices)
    device_tools.pack(fill="x", pady=(0, 8))
    history_view = table(history, [("Trial", 66), ("Phase", 80), ("Device", 145), ("Status", 104),
                                   ("Started", 145), ("Objectives", 300), ("Attempt", 120)])
    has_qualification = "qualification" in store.campaign
    device_columns = [("Device", 170), ("State", 130)]
    if has_qualification:
        device_columns.append(("Qualification", 150))
    device_columns.extend([("CPU", 120), ("RAM", 130), ("Free disk", 110), ("GPU", 200), ("Slots", 70)])
    device_view = table(devices, device_columns)
    pareto_view = table(pareto, [("Trial", 70), ("Device", 160), ("Objectives", 380), ("Attempt", 160)])
    ttk.Label(outer, textvariable=status, wraplength=1100, padding=(0, 8),
              style="Muted.TLabel").pack(anchor="w")

    def detail(title, content):
        dialog = tk.Toplevel(window, bg=navy)
        dialog.title(title)
        dialog.geometry("920x620")
        holder = ttk.Frame(dialog, padding=12)
        holder.pack(fill="both", expand=True)
        box = text_widget(holder, wrap="word", font=("Consolas", 10), padx=10, pady=8)
        scroll = ttk.Scrollbar(holder, command=box.yview)
        box.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        box.pack(side="left", fill="both", expand=True)
        latest = [None]

        def draw():
            if not dialog.winfo_exists():
                return
            output = content()
            if output != latest[0]:
                position = box.yview()
                box.configure(state="normal")
                box.delete("1.0", "end")
                box.insert("end", output)
                box.configure(state="disabled")
                if position:
                    box.yview_moveto(position[0])
                latest[0] = output
            dialog.after(2200, draw)

        draw()
        return dialog

    def selected(widget):
        return next(iter(widget.selection()), None)

    def show_attempt(widget=history_view):
        lease = selected(widget)
        if not lease:
            return

        def content():
            data = store.outcome(lease)
            stream = io.BytesIO()
            store.evidence(lease, "log", stream, tail_bytes=28000)
            events = store.attempt_events(lease)
            return json.dumps(dict(data, events=events), indent=2) + "\n\nRecent log\n\n" + stream.getvalue().decode(
                "utf-8", errors="replace")

        detail("Attempt " + lease[:12], content)

    def show_device():
        device = selected(device_view)
        if not device:
            return

        def content():
            machine = model["devices"].get(device, {})
            rows = [store.outcome(lease) for lease, row in model["attempts"].items()
                    if row["device"] == device]
            verified = [row for row in rows if row["status"] == "passed" and row["phase"] == "verify"]
            top = min(verified, key=lambda row: sum(vector(store.campaign, row["metrics"])), default=None)
            return json.dumps({"device": machine, "best_verified": top, "attempt_history": rows}, indent=2)

        detail("Device details", content)

    def device_dialog():
        dialog = tk.Toplevel(window, bg=navy)
        dialog.title("Add device")
        dialog.geometry("690x270")
        panel = ttk.Frame(dialog, padding=16)
        panel.pack(fill="both", expand=True)
        name = tk.StringVar()
        ttk.Label(panel, text="Device name").pack(anchor="w")
        entry = ttk.Entry(panel, textvariable=name)
        entry.pack(fill="x", pady=(4, 8))
        entry.focus_set()
        output = text_widget(panel, height=4, wrap="word", font=("Consolas", 10), padx=6, pady=6)
        output.configure(state="disabled")

        def add():
            if not name.get().strip():
                return
            device, token = store.enroll(name.get())
            credential = f"{device}.{token}"
            output.configure(state="normal")
            output.insert("end", credential)
            output.configure(state="disabled")
            output.pack(fill="x", pady=8)
            button.configure(state="disabled")
            ttk.Button(panel, text="Copy credential", command=lambda: (
                window.clipboard_clear(), window.clipboard_append(credential))).pack(anchor="w")
            set_status(f"Enrolled {name.get().strip()}. Waiting for its worker to connect.")

        button = ttk.Button(panel, text="Create device credential", command=add, style="Primary.TButton")
        button.pack(anchor="w")
        setup = ttk.Frame(panel)
        instructions = text_widget(setup, height=19, wrap="word", padx=8, pady=8)
        instructions.insert("1.0", SETUP + "\n\n" +
                            f'python worker.py --endpoint http://127.0.0.1:{args.port} '
                            f'--credential-file device.token --adapter {store.campaign["adapter"]} '
                            '--state worker-state')
        instructions.configure(state="disabled")
        instructions.pack(fill="both", expand=True)

        def toggle_setup():
            if setup.winfo_manager():
                setup.pack_forget()
                expandable.configure(text="Show worker setup")
                dialog.geometry("690x270")
            else:
                setup.pack(fill="both", expand=True, pady=8)
                expandable.configure(text="Hide worker setup")
                dialog.geometry("780x600")

        expandable = ttk.Button(panel, text="Show worker setup", command=toggle_setup)
        expandable.pack(anchor="w", pady=(8, 0))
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
        args_list = [sys.executable, str(ROOT / "worker.py"), "--credential-file", str(token.resolve()),
                     "--state", str(folder.resolve()), "--endpoint", f"http://127.0.0.1:{args.port}"]
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        if local_process[0] and local_process[0].poll() is None:
            set_status("Local worker is already running.")
            return
        with (folder / "worker.log").open("ab") as file:
            local_process[0] = subprocess.Popen(args_list, stdout=file, stderr=subprocess.STDOUT,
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

    ttk.Button(tools, text="View attempt and logs", command=show_attempt).pack(side="left")
    ttk.Button(tools, text="Export history CSV", command=export_csv).pack(side="left", padx=6)
    ttk.Button(tools, text="Export selected", command=lambda: export_result(selected(history_view))).pack(side="left")
    ttk.Button(device_tools, text="Add device", command=device_dialog).pack(side="left")
    if has_qualification:
        ttk.Button(device_tools, text="Test worker", command=test_worker, style="Primary.TButton").pack(
            side="left", padx=(6, 0))
    ttk.Button(device_tools, text="View device", command=show_device).pack(side="left", padx=6)
    ttk.Button(device_tools, text="Reconnect", command=reconnect_device).pack(side="left", padx=(0, 6))
    ttk.Button(device_tools, text="Remove device", command=remove_device).pack(side="left")
    local_process = [None]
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

    def refresh():
        trials, machines, attempts, best = store.snapshot()
        model.update(trials={r["id"]: r for r in trials}, devices={r["id"]: r for r in machines},
                     attempts={r["id"]: r for r in attempts}, best=best)
        now = time.time()
        counts = Counter(row["status"] for row in trials if row["phase"] != "qualify")
        queued = counts["queued"]
        running = counts["running"]
        budget = store.campaign["budget"]
        deadline = store.campaign.get("deadline_epoch")
        note = ""
        if deadline:
            note = " • Deadline " + time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(deadline))
        if has_qualification:
            qualified = sum(row["enabled"] and row["qualification"]["status"] == "passed"
                            for row in machines)
            note += f" • {qualified} verified workers"
        progress.set(f"{counts.total()}/{budget} trials allocated • {running} running • {queued} queued"
                     f" • {counts['passed']} passed • {counts['failed']} failed{note}")

        def display_health(row):
            health = row["health"]
            online = row["seen"] and now - row["seen"] < 15
            active = sum(attempt["device"] == row["id"] and attempt["status"] == "running"
                         for attempt in attempts)
            state_text = ("Removed" if not row["enabled"] else "Awaiting worker" if not row["seen"]
                          else f"Online · {active} active" if online else "Stale")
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
                if check == "queued" and online and health.get("threads", 0) < store.campaign["qualification"]["threads"]:
                    label = "Needs test threads"
                identification += (label,)
            return (*identification, f"{cpu:.0f}% / {health['cpus']} cores" if cpu is not None else "—",
                    f"{health['memory_free_mb'] / 1024:.1f} GiB free" if health else "—",
                    f"{health['disk_free_mb'] / 1024:.1f} GiB" if health else "—", gpu or "Unavailable",
                    row["slots"])

        sync(device_view, {row["id"]: display_health(row) for row in machines})

        def attempt_values(row):
            trial = model["trials"][row["trial"]]
            device = model["devices"][row["device"]]["name"]
            metrics = ", ".join(f"{key} {value:.5g}" for key, value in trial["metrics"].items()
                                if key in store.campaign["objectives"]) if row["status"] == "passed" else ""
            phase = "Worker test" if trial["phase"] == "qualify" else trial["phase"]
            return (row["trial"], phase, device, row["status"],
                    time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(row["started"])),
                    metrics, row["id"][:12])

        rows = {row["id"]: attempt_values(row) for row in attempts}
        sync(history_view, rows)
        verified = [row for row in attempts if row["status"] == "passed" and
                    model["trials"][row["trial"]]["phase"] == "verify"]
        vectors = [vector(store.campaign, model["trials"][row["trial"]]["metrics"]) for row in verified]
        sync(pareto_view, {lease: (rows[lease][0], rows[lease][2], rows[lease][5], rows[lease][6])
                           for index in frontier(vectors) for lease in (verified[index]["id"],)})
        if best:
            top = rows[best["attempt"]]
            summary.set(f"Trial {top[0]} • {top[5]} • {top[2]} • relative score {best['score']:.5f}")
        for messages in (errors, notifications):
            while not messages.empty():
                set_status(messages.get_nowait())
        window.after(1800, refresh)

    refresh_state()
    refresh()
    if args.gui_smoke:
        dialog = device_dialog()
        log_dialog = detail("Sample attempt log", lambda: "Sample output")

        def descendants(widget):
            for child in widget.winfo_children():
                yield child
                yield from descendants(child)

        ttk_buttons = [child for child in descendants(dialog) if isinstance(child, ttk.Button)]
        control = next(button for button in ttk_buttons if button.cget("text") == "Show worker setup")
        assert style.lookup("Treeview", "background") == field
        assert style.lookup("Treeview", "foreground", ["selected"]) == "#ffffff"
        assert style.lookup("TEntry", "fieldbackground") == field
        assert any(isinstance(child, ttk.Button) and child.cget("text") == "Reconnect"
                   for child in device_tools.winfo_children())
        if has_qualification:
            assert "Qualification" in device_view["columns"]
            assert any(isinstance(child, ttk.Button) and child.cget("text") == "Test worker"
                       for child in device_tools.winfo_children())
        for box in [child for parent in (dialog, log_dialog) for child in descendants(parent)
                    if isinstance(child, tk.Text)]:
            assert box.cget("background") == field and box.cget("foreground") == ink
        control.invoke()
        assert control.cget("text") == "Hide worker setup"
        control.invoke()
        assert control.cget("text") == "Show worker setup"
        window.after(350, window.destroy)
    window.mainloop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--campaign", type=Path, default=ROOT / "campaigns/mock.json")
    parser.add_argument("--db", type=Path, default=ROOT / ".state/mock.sqlite")
    parser.add_argument("--workers-db", type=Path, default=ROOT / ".state/workers.sqlite",
                        help="Persistent worker registry shared by campaigns")
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--cert")
    parser.add_argument("--key")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--gui-smoke", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    campaign = load_campaign(args.campaign)
    registry = args.workers_db.resolve()
    registry.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(locked(registry.parent, registry.name + ".lock"))
        except (BlockingIOError, PermissionError) as exc:
            parser.error(f"The worker registry is already open or inaccessible: {exc}")
        store = Store(args.db, campaign, workers_path=registry)
        run_coordinator(store, args)


def run_coordinator(store, args):
    coordinator = start_service(store, args)
    errors = queue.Queue()
    stop = threading.Event()
    housekeeping = threading.Thread(target=maintenance, args=(store, errors, stop), daemon=True)
    housekeeping.start()
    try:
        if args.headless:
            print(f"Listening on {coordinator.server_address}", flush=True)
            while not stop.wait(2):
                store.snapshot()
                while not errors.empty():
                    print(errors.get_nowait(), file=sys.stderr)
        else:
            desktop(store, args, coordinator, errors)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        coordinator.shutdown()
        coordinator.server_close()
        housekeeping.join()


if __name__ == "__main__":
    main()
