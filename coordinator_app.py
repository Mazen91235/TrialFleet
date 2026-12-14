"""Coordinator launcher with local campaign, database and policy selection."""
import json
import sys
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

import app
from desktop_fields import add_field, launch_window
from join import ensure_certificate
from desktop_runtime import ROOT, state_home
from desktop_updates import VERSION, check_updates, configure_feed, configure_key, data_outside_installation, watch_updates
from runtime_config import DEFAULT_TIMING, validate_timing
from search import load_campaign
from worker import write
from update_install import mark_ready


def main():
    smoke = sys.argv[1:] == ["--launcher-smoke"]
    if sys.argv[1:] and not smoke:
        app.main()
        return
    home = state_home()
    home.mkdir(parents=True, exist_ok=True)
    settings = home / "coordinator-settings.json"
    connection_settings = home / "connection-settings.json"
    try:
        saved = json.loads(settings.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}
    try:
        timing = validate_timing(json.loads(connection_settings.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        timing = DEFAULT_TIMING
    window, outer = launch_window("TrialFleet Coordinator", "Open a campaign and its local results database.")
    tabs = ttk.Notebook(outer)
    tabs.pack(fill="both", expand=True)
    fields = ttk.Frame(tabs, padding=12)
    tuning = ttk.Frame(tabs, padding=12)
    tabs.add(fields, text="Campaign")
    tabs.add(tuning, text="Settings")
    fields.columnconfigure(1, weight=1)
    tuning.columnconfigure(1, weight=1)
    defaults = {"campaign": str(ROOT / "campaigns" / "mock.json"),
                "db": str(home / "mock.sqlite"), "workers_db": str(home / "workers.sqlite"),
                "policy": "", "qualification": "", "bind": "127.0.0.1", "port": "8765", "cert": "", "key": ""}
    variables = {key: tk.StringVar(value=saved.get(key) or value) for key, value in defaults.items()}
    for index, (key, title, kind) in enumerate((
        ("campaign", "Campaign JSON", "open"), ("db", "Results database", "save"),
        ("workers_db", "Worker registry", "save"), ("policy", "Python policy (optional)", "open"),
        ("qualification", "Worker test JSON (optional)", "open"),
    )):
        add_field(fields, index, title, variables[key], kind)
    remote = tk.BooleanVar(value=saved.get("remote", False))
    ttk.Checkbutton(fields, variable=remote, text="Let workers on other computers connect").grid(
        row=5, column=1, sticky="w", pady=(10, 0))
    ttk.Label(fields, text="Sets up secure HTTPS automatically. Leave it off if every worker runs on this computer.",
              style="Muted.TLabel", wraplength=560).grid(row=6, column=1, sticky="w")
    timing_values = {key: tk.StringVar(value=", ".join(map(str, value)) if isinstance(value, list) else str(value))
                     for key, value in timing.items()}
    for index, (key, title, kind) in enumerate((
        ("bind", "Listen address", None), ("port", "Port", None),
        ("cert", "TLS certificate (optional)", "open"), ("key", "TLS private key (optional)", "open"),
    )):
        add_field(tuning, index, title, variables[key], kind)
    for index, (key, title) in enumerate((
        ("poll_seconds", "Worker poll (seconds)"), ("lease_seconds", "Lease time (seconds)"),
        ("offline_seconds", "Mark offline after (seconds)"), ("backoff_seconds", "Retry delays (seconds)"),
    ), 4):
        add_field(tuning, index, title, timing_values[key])
    ttk.Label(tuning, text="Connection settings apply when you open a campaign.",
              style="Muted.TLabel").grid(row=8, column=1, sticky="w", pady=(6, 0))
    ttk.Button(tuning, text="Trusted update key", command=lambda: configure_key(window)).grid(
        row=9, column=1, sticky="w", pady=6)
    selection = {}

    def start():
        values = {key: value.get().strip() for key, value in variables.items()}
        try:
            load_campaign(values["campaign"], values["qualification"])
            if not values["db"] or not values["workers_db"]:
                raise ValueError("Choose a results database and a worker registry")
            if not 1 <= int(values["port"]) <= 65535:
                raise ValueError("Port must be between 1 and 65535")
            for key in ("policy", "qualification", "cert", "key"):
                if values[key] and not Path(values[key]).is_file():
                    raise ValueError(f"File does not exist: {values[key]}")
            updated_timing = validate_timing({
                key: [int(number.strip()) for number in variable.get().split(",")] if key == "backoff_seconds"
                else int(variable.get()) for key, variable in timing_values.items()
            })
            if values["policy"] and not messagebox.askyesno(
                    "Run local Python policy", "This Python file will run with your account's access. "
                    "Continue with this file?", parent=window):
                return
            write(settings, values | {"remote": remote.get()})
            write(connection_settings, updated_timing)
            if remote.get():
                if not values["cert"]:
                    cert, key = ensure_certificate(home / "tls")
                    values.update(cert=str(cert), key=str(key))
                if values["bind"] in ("127.0.0.1", "localhost", "::1"):
                    values["bind"] = "0.0.0.0"
        except (OSError, ValueError, KeyError) as exc:
            messagebox.showerror("Open campaign", str(exc), parent=window)
            return
        selection.update(values)
        window.destroy()

    actions = ttk.Frame(outer)
    actions.pack(side="bottom", fill="x", pady=16, before=tabs)
    ttk.Button(actions, text="Open campaign", style="Primary.TButton", command=start).pack(side="left")
    update = ttk.Button(actions, text="Check for updates",
                        command=lambda: check_updates(window, "coordinator", lambda: data_outside_installation(
                            variables["db"].get(), variables["workers_db"].get(), variables["policy"].get())))
    update.pack(side="left", padx=8)
    watch_updates(window, "coordinator", update)
    ttk.Button(actions, text="Release feed", command=lambda: configure_feed(window)).pack(side="left")
    ttk.Label(actions, text=f"v{VERSION}", style="Muted.TLabel").pack(side="right")
    if smoke:
        assert len(fields.grid_slaves()) >= 17 and len(tuning.grid_slaves()) >= 16
        window.after(300, window.destroy)
    mark_ready()
    window.mainloop()
    if selection:
        argv = [value for key, item in selection.items() if item for value in ("--" + key.replace("_", "-"), item)]
        argv += ["--runtime-settings", str(connection_settings)]
        try:
            app.main(argv)
        except (OSError, ValueError, RuntimeError, SyntaxError, SystemExit) as exc:
            root = tk.Tk()
            root.withdraw()
            messagebox.showerror("Coordinator startup", str(exc), parent=root)
            root.destroy()


if __name__ == "__main__":
    main()
