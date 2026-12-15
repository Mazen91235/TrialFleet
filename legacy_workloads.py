"""Compatibility for saved Worker configurations created before custom evaluators."""
import runpy
from pathlib import Path

LEGACY_ADAPTER = "ppa"
LEGACY_EVIDENCE = "ppa.json"
LEGACY_EVALUATOR = Path("examples/vlsi-ppa/evaluator.py")


def run_example_command(mode, args):
    if mode not in {"ppa", "preflight", "verify-baseline", "smoke-flow"}:
        raise SystemExit(f"Unknown evaluator: {mode}")
    source = Path(__file__).resolve().parent / LEGACY_EVALUATOR
    runpy.run_path(str(source))["main"]([mode, *args])


def migrate_worker_settings(saved, home, source, windows):
    if saved.get("mode") not in ("PPA", "PPA (WSL2)"):
        return
    from worker import write

    config_path = home / "ppa-worker.json"
    if not config_path.exists():
        config = {"adapter": "ppa", "argv": ["python3", str(source / "evaluate.py"), "ppa"],
                  "env": {"AGENT_PPA_REPO": saved.get("repo", "")},
                  "cleanup": ["source/config/runs/ppa_*"]}
        if windows:
            config["wsl_distribution"] = saved.get("distro") or "Ubuntu"
        write(config_path, config)
    saved.update(mode="Custom", evaluator=str(config_path))


def worker_state_probe():
    return ('current="$HOME/.local/state/trialfleet/worker"; '
            'legacy="$HOME/.local/state/ppa-coordinator/worker"; '
            'if [ ! -d "$current" ] && [ -d "$legacy" ]; then current="$legacy"; fi; '
            'printf "%s" "$current"')
