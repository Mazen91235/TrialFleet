"""Coordinator launcher with local campaign, database and policy selection."""
import json
import sys
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

import app
from desktop_fields import add_field, launch_window
from desktop_runtime import ROOT, state_home
from desktop_updates import VERSION, check_updates, configure_feed
from search import load_campaign
from worker import write


def main():
    smoke = sys.argv[1:] == ["--launcher-smoke"]
    if sys.argv[1:] and not smoke:
        app.main()
        return
    home = state_home()
    home.mkdir(parents=True, exist_ok=True)
    settings = home / "coordinator-settings.json"
    try:
        saved = json.loads(settings.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}
    window, outer = launch_window("PPA Coordinator", "Open a campaign and its local results database.")
    fields = ttk.Frame(outer)
    fields.pack(fill="x")
    fields.columnconfigure(1, weight=1)
    defaults = {"campaign": str(ROOT / "campaigns" / "ppa-clock-probe.json"),
                "db": str(home / "clock-probe.sqlite"), "workers_db": str(home / "workers.sqlite"),
                "policy": "", "bind": "127.0.0.1", "port": "8765", "cert": "", "key": ""}
    variables = {key: tk.StringVar(value=saved.get(key) or value) for key, value in defaults.items()}
    for index, (key, title, kind) in enumerate((
        ("campaign", "Campaign JSON", "open"), ("db", "Results database", "save"),
        ("workers_db", "Worker registry", "save"), ("policy", "Python policy (optional)", "open"),
        ("bind", "Listen address", None), ("port", "Port", None),
        ("cert", "TLS certificate (optional)", "open"), ("key", "TLS private key (optional)", "open"),
    )):
        add_field(fields, index, title, variables[key], kind)
    selection = {}

    def start():
        values = {key: value.get().strip() for key, value in variables.items()}
        try:
            load_campaign(values["campaign"])
            if not values["db"] or not values["workers_db"]:
                raise ValueError("Choose a results database and a worker registry")
            if not 1 <= int(values["port"]) <= 65535:
                raise ValueError("Port must be between 1 and 65535")
            for key in ("policy", "cert", "key"):
                if values[key] and not Path(values[key]).is_file():
                    raise ValueError(f"File does not exist: {values[key]}")
            if values["policy"] and not messagebox.askyesno(
                    "Run local Python policy", "This Python file will run with your account's access. "
                    "Continue with this file?", parent=window):
                return
            write(settings, values)
        except (OSError, ValueError, KeyError) as exc:
            messagebox.showerror("Open campaign", str(exc), parent=window)
            return
        selection.update(values)
        window.destroy()

    actions = ttk.Frame(outer)
    actions.pack(fill="x", pady=16)
    ttk.Button(actions, text="Open campaign", style="Primary.TButton", command=start).pack(side="left")
    ttk.Button(actions, text="Check for updates",
               command=lambda: check_updates(window, "coordinator")).pack(side="left", padx=8)
    ttk.Button(actions, text="Release feed", command=lambda: configure_feed(window)).pack(side="left")
    ttk.Label(actions, text=f"v{VERSION}", style="Muted.TLabel").pack(side="right")
    if smoke:
        assert len(fields.grid_slaves()) >= 16
        window.after(300, window.destroy)
    window.mainloop()
    if selection:
        argv = [value for key, item in selection.items() if item for value in ("--" + key.replace("_", "-"), item)]
        try:
            app.main(argv)
        except (OSError, ValueError, RuntimeError, SyntaxError, SystemExit) as exc:
            root = tk.Tk()
            root.withdraw()
            messagebox.showerror("Coordinator startup", str(exc), parent=root)
            root.destroy()


if __name__ == "__main__":
    main()
