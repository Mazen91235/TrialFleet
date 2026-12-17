"""Coordinator launcher with local campaign, database and policy selection."""
import json
import sys
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

import app
from desktop_fields import add_field, launch_window, scrollable
from desktop_tour import Step, Tour, offer, tour_button, walk_tour
from join import ensure_certificate
from desktop_runtime import ROOT, state_home
from desktop_updates import VERSION, configure_feed, configure_key, require_latest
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
    campaign_tab, settings_tab = ttk.Frame(tabs), ttk.Frame(tabs)
    tabs.add(campaign_tab, text="Campaign")
    tabs.add(settings_tab, text="Settings")
    fields, tuning = scrollable(campaign_tab), scrollable(settings_tab)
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
    previous_network = "Local network" if saved.get("remote") else "This computer"
    network = tk.StringVar(value=saved.get("network") or previous_network)
    ttk.Label(fields, text="Worker connections").grid(row=5, column=0, sticky="w", pady=(10, 0))
    ttk.Combobox(fields, textvariable=network, values=("This computer", "Local network", "Internet"),
                 state="readonly").grid(row=5, column=1, sticky="w", pady=(10, 0))
    ttk.Label(fields, text="Internet connects through an HTTPS tunnel and puts the working address in each join code.",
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
    update_tools = ttk.Frame(tuning)
    update_tools.grid(row=9, column=1, sticky="w", pady=6)
    ttk.Button(update_tools, text="Release feed", command=lambda: configure_feed(window)).pack(side="left")
    ttk.Button(update_tools, text="Trusted update key", command=lambda: configure_key(window)).pack(
        side="left", padx=8)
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
            write(settings, values | {"remote": network.get() == "Local network", "network": network.get()})
            write(connection_settings, updated_timing)
            if network.get() == "Internet":
                values.update(bind="127.0.0.1", cert="", key="", internet=True)
            elif network.get() == "Local network":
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
    open_button = ttk.Button(actions, text="Open campaign", style="Primary.TButton", command=start)
    open_button.pack(side="left")

    def row(frame, index):
        return frame.grid_slaves(row=index)

    def campaign_note():
        path = variables["campaign"].get().strip()
        if Path(path).name == "mock.json":
            return ("The **demo campaign** is selected: a small made-up problem that runs in seconds on this "
                    "computer. It's the best way to learn the app, so keep it for your first run.")
        return f"You selected **{app.campaign_label(path)}**. For a first try, the demo `campaigns/mock.json` needs no setup."

    launcher_steps = [
        Step(hero=True, next_label="Start the tour", title="Welcome to TrialFleet", body=(
            "TrialFleet runs many independent experiments (**trials**) across all your computers and keeps the "
            "best **verified** result: model settings, chip-design flow options, simulation parameters, anything "
            "that produces a score.\n\n"
            "The **Coordinator** is the brain: it decides what to try next, hands trials to workers and records "
            "every result. This first window chooses which experiment to run.\n\n"
            "Use ← → to move and Esc to leave.")),
        Step(title="What you need", body=(
            "- **A campaign file** (JSON): the knobs to tune, the goals to optimise and a trial budget. "
            "The demo one is already selected.\n"
            "- **Two data files** that TrialFleet creates for you: a results database and a worker registry.\n"
            "- **Optional:** a worker test and a custom search policy.\n"
            "- **Workers:** this computer (for the demo), or others running the TrialFleet Worker app.\n\n"
            "To bring your own project, copy `examples/quickstart` or follow the team setup guide on the website.")),
        Step(section="Campaign", title="Campaign JSON", target=lambda: row(fields, 0), side="below",
             before=lambda: tabs.select(campaign_tab), body=lambda: campaign_note() + (
            "\n\nIt lists the **space** (each knob's choices or range), the **objectives** (e.g. maximise "
            "accuracy, minimise time), optional **constraints**, and the **budget** of trials.")),
        Step(section="Campaign", title="Results database", target=lambda: row(fields, 1), side="below", body=(
            "Where every trial, log and verified result is stored. Reopen the **same file** to resume a campaign. "
            "Use a **new file** whenever you change the campaign's knobs or goals.")),
        Step(section="Campaign", title="Worker registry", target=lambda: row(fields, 2), side="below", body=(
            "Remembers the computers you added and whether they passed their worker test, so they carry over "
            "from one campaign to the next. Keep using the same file.")),
        Step(section="Campaign", title="Optional files", target=lambda: row(fields, 3) + row(fields, 4),
             side="below", body=(
            "- **Python policy**: your own `propose()` function instead of the built-in TPE search. Leave empty "
            "unless you know you need it.\n"
            "- **Worker test JSON**: a known setting and the result every worker must reproduce before it gets "
            "real work. Campaigns can name one themselves.")),
        Step(section="Network", title="Workers on other computers?", target=lambda: row(fields, 5) + row(fields, 6),
             side="below", body=(
            "Choose **Local network** for workers on your LAN or VPN. Choose **Internet** to give workers "
            "on other networks a join code with a tunnel address. For a demo on one machine, choose "
            "**This computer**.")),
        Step(section="Settings", title="Connection settings", before=lambda: tabs.select(settings_tab),
             target=lambda: settings_tab, side="below", pad=0, body=(
            "Port, your own TLS certificate, how often workers check in and when they count as offline. "
            "The defaults suit almost everyone.\n\n"
            "Updates are automatic: the app checks at startup and asks you to update when a new version is out.")),
        Step(section="Start", title="Open the campaign", before=lambda: tabs.select(campaign_tab),
             target=lambda: open_button, side="above", next_label="Close", action=("Open campaign", start), body=(
            "This opens the **dashboard**, which has its own short tour: adding workers, starting the search "
            "and reading the results.\n\n"
            "Replay this tour any time with **? Take the tour**.")),
    ]
    launcher_tour = Tour(window, launcher_steps, "coordinator-launcher")
    tour_button(window.header_bar, lambda: launcher_tour.start()).pack(side="right")
    ttk.Label(actions, text=f"v{VERSION}", style="Muted.TLabel").pack(side="right")
    if smoke:
        assert len(fields.grid_slaves()) >= 17 and len(tuning.grid_slaves()) >= 15
        walk_tour(launcher_tour)
        window.after(100, window.destroy)
    else:
        require_latest(window, "coordinator", lambda: (variables["db"].get(), variables["workers_db"].get(),
                                                       variables["policy"].get()),
                       then=lambda: offer(window, launcher_tour))
    mark_ready()
    window.mainloop()
    if selection:
        internet = selection.pop("internet", False)
        argv = [value for key, item in selection.items() if item for value in ("--" + key.replace("_", "-"), item)]
        if internet:
            argv.append("--internet")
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
