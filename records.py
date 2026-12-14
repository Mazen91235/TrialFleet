"""Local Git journal and verified bundle export."""
import json
import subprocess
from pathlib import Path

from evaluate import digest
from store import campaign_key
from worker import write


def manifest(store, attempt):
    row = store.outcome(attempt)
    if row["phase"] not in {"verify", "qualify"} or row["status"] != "passed":
        raise ValueError("Select a verified passing attempt")
    qualification = row["phase"] == "qualify"
    return {"campaign": None if qualification else campaign_key(store.campaign),
            "qualification_baseline": row["baseline"] if qualification else None,
            "attempt": attempt, "device": row["device"],
            "trial": row["trial"], "phase": row["phase"], "parameters": row["params"], "objectives": row["metrics"],
            "result": row["result"], "artifact_sha256": row["artifact_sha"],
            "started": row["started"], "ended": row["ended"]}


def export(store, attempt, directory):
    outcome = manifest(store, attempt)
    destination = Path(directory) / ("verified-" + attempt[:12])
    destination.mkdir(exist_ok=False)
    if outcome["artifact_sha256"]:
        pending = destination / "artifact.partial"
        with pending.open("wb") as file:
            store.evidence(attempt, "artifact", file)
        if digest(pending) != outcome["artifact_sha256"]:
            raise ValueError(f"Artifact integrity failure. Partial export at {destination}")
        pending.replace(destination / "artifact.tar.gz")
    with (destination / "output.log").open("wb") as file:
        store.evidence(attempt, "log", file)
    write(destination / "manifest.json", outcome)
    return destination


def journal(store):
    if not store.setting("journal"):
        return
    directory = store.path.parent / (store.path.stem + "-best-records")
    directory.mkdir(exist_ok=True)

    def git(*args, check=True):
        return subprocess.run(["git", "-C", str(directory), *args], check=check,
                              capture_output=True, text=True, timeout=15)

    if not (directory / ".git" / "HEAD").is_file():
        git("init", "-q")
        git("config", "user.name", "TrialFleet Coordinator")
        git("config", "user.email", "coordinator@localhost")
    for event in store.event_rows():
        if event["committed"]:
            continue
        name = f"best-{event['id']:05d}.json"
        git_entry = git("log", "-1", "--format=%H", "--", name, check=False).stdout.strip()
        if git_entry:
            committed = json.loads(git("show", f"{git_entry}:{name}").stdout)
            if committed["attempt"] != event["attempt"]:
                raise ValueError(f"Journal entry {name} belongs to a different attempt")
        else:
            report = manifest(store, event["attempt"])
            write(directory / name, report)
            git("add", "--", name)
            git("commit", "-qm", f"Record verified best #{event['id']}", "--", name)
            git_entry = git("rev-parse", "HEAD").stdout.strip()
        with store.transaction() as db:
            db.execute("UPDATE best_events SET committed=? WHERE id=?", (git_entry, event["id"]))
