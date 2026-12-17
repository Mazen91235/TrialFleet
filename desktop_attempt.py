"""The attempt detail window shared by the Coordinator and Worker."""
import json
import time
import tkinter as tk
from tkinter import ttk

from desktop_fields import scrollable
from desktop_geometry import size_window
from desktop_theme import PALETTE, stat_card


def when(stamp):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stamp)) if stamp else "—"


def duration(start, end):
    if not start:
        return "—"
    seconds = max(0, int((end or time.time()) - start))
    return f"{seconds // 3600}h {seconds % 3600 // 60:02d}m" if seconds >= 3600 else f"{seconds // 60}m {seconds % 60:02d}s"


def number(value):
    if value is None:
        return "—"
    return f"{value:.6g}" if isinstance(value, (int, float)) and not isinstance(value, bool) else str(value)


def heading(parent, text):
    ttk.Label(parent, text=text.upper(), style="Eyebrow.TLabel").pack(anchor="w", pady=(16, 6))


def pairs(parent, rows):
    holder = ttk.Frame(parent)
    holder.pack(fill="x")
    widget = ttk.Treeview(holder, columns=("Name", "Value"), show="headings", selectmode="browse",
                          height=max(1, min(len(rows), 12)))
    widget.heading("Name", text="Name")
    widget.heading("Value", text="Value")
    widget.column("Name", width=240, stretch=False)
    widget.column("Value", width=520)
    for name, value in rows:
        widget.insert("", "end", values=(name, number(value)))
    widget.pack(side="left", fill="x", expand=True)
    if len(rows) > 12:
        bar = ttk.Scrollbar(holder, command=widget.yview)
        widget.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
    return widget


def detail_window(parent, title, size=(980, 720)):
    dialog = tk.Toplevel(parent, bg=PALETTE["base"])
    dialog.title(title)
    size_window(dialog, size, (580, 390))
    holder = ttk.Frame(dialog, padding=(18, 14))
    holder.pack(fill="both", expand=True)
    return dialog, holder


def status_text(status):
    return {"passed": "✓ Passed", "failed": "✕ Failed", "running": "● Running",
            "expired": "Expired", "cancelled": "Cancelled"}.get(status, status.title())


def open_attempt(parent, lease, fetch, read_log, text_widget, set_status, refresh_ms=2200):
    dialog, holder = detail_window(parent, "Attempt " + lease[:12])
    title = tk.StringVar(master=dialog)
    subtitle = tk.StringVar(master=dialog)
    ttk.Label(holder, textvariable=title, style="Title.TLabel").pack(anchor="w")
    ttk.Label(holder, textvariable=subtitle, style="Muted.TLabel").pack(anchor="w", pady=(2, 0))
    tabs = ttk.Notebook(holder)
    tabs.pack(fill="both", expand=True, pady=(12, 0))
    overview = ttk.Frame(tabs)
    log_tab = ttk.Frame(tabs, padding=8)
    tabs.add(overview, text="Overview")
    tabs.add(log_tab, text="Log")
    page = scrollable(overview, padding=(6, 0, 14, 10))
    log_tab.columnconfigure(0, weight=1)
    log_tab.rowconfigure(0, weight=1)
    log = text_widget(log_tab, wrap="none", font=("Consolas", 10), state="disabled")
    vertical = ttk.Scrollbar(log_tab, command=log.yview)
    horizontal = ttk.Scrollbar(log_tab, orient="horizontal", command=log.xview)
    log.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
    log.grid(row=0, column=0, sticky="nsew")
    vertical.grid(row=0, column=1, sticky="ns")
    horizontal.grid(row=1, column=0, sticky="ew")
    actions = ttk.Frame(holder)
    actions.pack(fill="x", pady=(10, 0))
    params = {}
    rendered = None
    facts = None
    next_refresh = None

    def copy_params():
        parent.clipboard_clear()
        parent.clipboard_append(json.dumps(params, indent=2, sort_keys=True))
        set_status("Copied the trial's parameters as JSON.")

    ttk.Button(actions, text="Copy parameters", command=copy_params).pack(side="left")

    def render(data, events):
        for child in page.winfo_children():
            child.destroy()
        metrics, objectives = data["metrics"], data["objectives"]
        items = [(name.replace("_", " "), number(metrics[name])) for name in objectives if name in metrics][:3]
        if data.get("rank"):
            items.append(("Rank", data["rank"]))
        if items:
            row = ttk.Frame(page)
            row.pack(fill="x", pady=(14, 0))
            row.values = []
            for column, (label, value) in enumerate(items):
                row.columnconfigure(column, weight=1, uniform="cards")
                row.values.append(tk.StringVar(master=row, value=value))
                stat_card(row, label, row.values[-1], accent=column == 0 and label != "Rank").grid(
                    row=0, column=column, sticky="nsew", padx=(0 if column == 0 else 10, 0))
        heading(page, "Parameters")
        pairs(page, sorted(data["params"].items()))
        others = [(name, value) for name, value in sorted(metrics.items()) if name not in objectives]
        if others:
            heading(page, "Other metrics")
            pairs(page, others)
        if data.get("problem"):
            heading(page, "What went wrong")
            ttk.Label(page, text=str(data["problem"]), wraplength=860, foreground="#f87171").pack(anchor="w")
        heading(page, "Run details")
        table = pairs(page, [("Evaluator threads", data.get("threads")), ("Slots", data.get("slots")),
                             ("Log size", "—"), ("Artifact", data["artifact"]),
                             ("Artifact SHA-256", data.get("artifact_sha"))])
        if events:
            heading(page, "Timeline")
            pairs(page, [(when(event["at"]), event["message"]) for event in events])
        return table

    def refresh():
        nonlocal params, rendered, facts, next_refresh
        try:
            data, events = fetch()
        except ValueError:
            dialog.destroy()
            return
        params = data["params"]
        phase = "Worker test" if data["phase"] == "qualify" else data["phase"].title()
        title.set(f"Trial {data['trial']}  ·  {phase}  ·  {status_text(data['status'])}")
        started, ended = data.get("started"), data.get("ended")
        elapsed = "elapsed" if data["status"] in {"running", "awaiting worker"} else "took"
        subtitle.set(f"On {data['device']}  ·  started {when(started)}  ·  "
                     f"{elapsed} {duration(started, ended)}  ·  attempt {lease[:12]}")
        # Live output and elapsed time do not require rebuilding the overview.
        overview_data = {name: value for name, value in data.items()
                         if name not in {"started", "ended", "log_bytes", "status", "device"}}
        if (overview_data, events) != rendered:
            position = page.scroll_canvas.yview()[0]
            facts = render(data, events)
            page.update_idletasks()
            page.scroll_canvas.yview_moveto(position)
            rendered = (overview_data, events)
        facts.set(facts.get_children()[2], "Value", f"{data.get('log_bytes', 0) / 1024:.1f} KiB")
        text = read_log() or "No log yet."
        if text != log.get("1.0", "end-1c"):
            top, bottom = log.yview()
            left = log.xview()[0]
            log.configure(state="normal")
            log.delete("1.0", "end")
            log.insert("end", text)
            log.configure(state="disabled")
            log.yview_moveto(1 if bottom >= .98 else top)
            log.xview_moveto(left)
        next_refresh = dialog.after(refresh_ms, refresh)

    def close(event):
        if event.widget == dialog and next_refresh is not None:
            dialog.after_cancel(next_refresh)

    dialog.bind("<Destroy>", close)
    refresh()
    return dialog
