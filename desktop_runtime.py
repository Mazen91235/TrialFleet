"""Locations and process entry points shared by source and packaged builds."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FROZEN = getattr(sys, "frozen", False)


def state_home():
    if override := os.environ.get("TRIALFLEET_HOME") or os.environ.get("PPA_DESKTOP_HOME"):
        return Path(override).expanduser()
    if os.name == "nt":
        base, name, legacy = Path(os.environ.get("LOCALAPPDATA", Path.home())), "TrialFleet", "PPA Coordinator"
    else:
        base, name, legacy = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")), \
            "trialfleet", "ppa-coordinator"
    # Installs from before the rename keep their worker registry, settings and credentials.
    if not (base / name).exists() and (base / legacy).exists():
        return base / legacy
    return base / name


def worker_command():
    if FROZEN:
        name = "worker-engine.exe" if os.name == "nt" else "worker-engine"
        return [str(Path(sys.executable).parent / "engine" / "worker-engine" / name), "worker"]
    return [sys.executable, str(ROOT / "worker.py")]


def hidden_window():
    import subprocess
    return subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
