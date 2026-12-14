"""Durable logical trials, renewable leases and append-only attempt evidence."""
import contextlib
import hashlib
import json
import math
import secrets
import sqlite3
import time
from pathlib import Path

from search import bounds, encode, fingerprint, propose, vector

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS devices (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, secret TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1, seen REAL, health TEXT,
    slots INTEGER NOT NULL DEFAULT 1, streak INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS trials (
    id INTEGER PRIMARY KEY, key TEXT UNIQUE NOT NULL, params TEXT NOT NULL,
    phase TEXT NOT NULL, status TEXT NOT NULL, metrics TEXT, result TEXT);
CREATE TABLE IF NOT EXISTS qualifications (
    trial INTEGER PRIMARY KEY REFERENCES trials(id),
    device TEXT NOT NULL REFERENCES devices(id), profile TEXT,
    invalidated INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS qualifications_by_device ON qualifications(device,trial);
CREATE TABLE IF NOT EXISTS attempts (
    id TEXT PRIMARY KEY, trial INTEGER NOT NULL REFERENCES trials(id),
    device TEXT NOT NULL REFERENCES devices(id), status TEXT NOT NULL,
    started REAL NOT NULL, expires REAL NOT NULL, ended REAL, result TEXT,
    slots INTEGER NOT NULL, threads INTEGER NOT NULL,
    log_bytes INTEGER NOT NULL DEFAULT 0, artifact_bytes INTEGER NOT NULL DEFAULT 0,
    artifact_sha TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS one_active ON attempts(trial) WHERE status='running';
CREATE TABLE IF NOT EXISTS chunks (
    attempt TEXT REFERENCES attempts(id), kind TEXT, offset INTEGER, data BLOB,
    PRIMARY KEY (attempt, kind, offset));
CREATE TABLE IF NOT EXISTS best_events (
    id INTEGER PRIMARY KEY, attempt TEXT UNIQUE NOT NULL REFERENCES attempts(id),
    score REAL NOT NULL, recorded REAL NOT NULL, committed TEXT);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, at REAL NOT NULL, attempt TEXT, message TEXT NOT NULL);
"""


class Store:
    def __init__(self, path, campaign, clock=time.time, lease_seconds=95):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.campaign = campaign
        self.clock = clock
        self.lease_seconds = lease_seconds
        self.candidates = [(fingerprint(params), params) for params in bounds(campaign)]
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
        with self.transaction() as db:
            key = fingerprint(campaign)
            row = db.execute("SELECT value FROM settings WHERE name='campaign'").fetchone()
            if row and row["value"] != key:
                raise ValueError("Existing database belongs to a different campaign")
            db.execute("INSERT OR IGNORE INTO settings VALUES ('campaign', ?)", (key,))
            db.execute("INSERT OR IGNORE INTO settings VALUES ('paused', '1')")
            db.execute("INSERT OR IGNORE INTO settings VALUES ('journal', '0')")

    @contextlib.contextmanager
    def connect(self):
        with contextlib.closing(sqlite3.connect(self.path, timeout=15)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            yield db

    @contextlib.contextmanager
    def transaction(self):
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def setting(self, name, value=None):
        with self.transaction() as db:
            if value is not None:
                db.execute("UPDATE settings SET value=? WHERE name=?", (str(int(value)), name))
            return db.execute("SELECT value FROM settings WHERE name=?", (name,)).fetchone()[0] == "1"

    def message(self, db, lease, message):
        db.execute("INSERT INTO events(at, attempt, message) VALUES (?, ?, ?)",
                   (self.clock(), lease, message))

    def enroll(self, name):
        device, token = secrets.token_hex(8), secrets.token_urlsafe(32)
        with self.transaction() as db:
            db.execute("INSERT INTO devices(id,name,secret) VALUES (?,?,?)",
                       (device, name.strip(), fingerprint(token)))
        return device, token

    def authenticate(self, device, token, enabled=True):
        with self.connect() as db:
            row = db.execute("SELECT secret,enabled FROM devices WHERE id=?", (device,)).fetchone()
        return bool(row and (row["enabled"] or not enabled) and
                    secrets.compare_digest(row["secret"], fingerprint(token)))

    def latest_qualification(self, db, device):
        return db.execute("""SELECT t.*,q.profile,q.invalidated FROM qualifications q JOIN trials t ON t.id=q.trial
                            WHERE q.device=? ORDER BY q.trial DESC LIMIT 1""", (device,)).fetchone()

    def qualification_profile(self, health):
        return fingerprint({key: health.get(key) for key in ("host", "platform", "threads", "ppa_environment")})

    def queue_qualification(self, device):
        spec = self.campaign.get("qualification")
        if not spec:
            raise ValueError("This campaign has no worker qualification test")
        with self.transaction() as db:
            self.expire(db)
            if not db.execute("SELECT 1 FROM devices WHERE id=? AND enabled=1", (device,)).fetchone():
                raise ValueError("Select an enrolled device")
            previous = self.latest_qualification(db, device)
            if previous and previous["status"] in {"queued", "running"}:
                raise ValueError("This device already has a qualification queued or running")
            cursor = db.execute("INSERT INTO trials(key,params,phase,status) VALUES (?,?,'qualify','queued')",
                                ("qualification:" + secrets.token_hex(16), encode(spec["params"])))
            trial = cursor.lastrowid
            db.execute("INSERT INTO qualifications(trial,device) VALUES (?,?)", (trial, device))
            return trial

    def close_attempt(self, db, attempt, status, result, retry=False):
        trial, lease = attempt["trial"], attempt["id"]
        db.execute("UPDATE attempts SET status=?, ended=?, result=? WHERE id=?",
                   (status, self.clock(), encode(result), lease))
        count = db.execute("SELECT count(*) FROM attempts WHERE trial=?", (trial,)).fetchone()[0]
        is_qualification = db.execute("SELECT 1 FROM qualifications WHERE trial=?", (trial,)).fetchone()
        trial_status = "queued" if retry and not is_qualification and count < self.campaign.get("attempts", 4) else "failed"
        db.execute("UPDATE trials SET status=?, result=? WHERE id=?", (trial_status, encode(result), trial))
        self.message(db, lease, status)

    def expire(self, db):
        for row in db.execute("SELECT * FROM attempts WHERE status='running' AND expires <= ?",
                              (self.clock(),)).fetchall():
            self.close_attempt(db, row, "expired", {"reason": "lease expired"}, retry=True)

    def remove(self, device):
        with self.transaction() as db:
            db.execute("UPDATE devices SET enabled=0 WHERE id=?", (device,))
            db.execute("""UPDATE trials SET status='failed',result=? WHERE status='queued' AND id IN
                          (SELECT trial FROM qualifications WHERE device=?)""",
                       (encode({"reason": "device removed"}), device))
            for row in db.execute("SELECT * FROM attempts WHERE device=? AND status='running'",
                                  (device,)).fetchall():
                self.close_attempt(db, row, "revoked", {"reason": "device removed"}, retry=True)

    def poll(self, device, health, leases):
        now = self.clock()
        with self.transaction() as db:
            self.expire(db)
            row = db.execute("SELECT * FROM devices WHERE id=? AND enabled=1", (device,)).fetchone()
            if not row:
                return {"cancel": leases, "offer": None, "revoked": True}
            db.execute("UPDATE devices SET seen=?, health=? WHERE id=?", (now, encode(health), device))
            active = db.execute("SELECT * FROM attempts WHERE device=? AND status='running'",
                                (device,)).fetchall()
            active_ids = {item["id"] for item in active}
            for lease in active_ids.intersection(leases):
                db.execute("UPDATE attempts SET expires=? WHERE id=?", (now + self.lease_seconds, lease))
            cancel = sorted(set(leases) - active_ids)
            reply = {"cancel": cancel, "offer": None, "lease_seconds": self.lease_seconds}
            spec = self.campaign.get("qualification")
            qualification = self.latest_qualification(db, device) if spec else None
            profile = self.qualification_profile(health) if spec else None
            if (qualification and qualification["status"] == "passed" and
                    qualification["profile"] != profile and not qualification["invalidated"]):
                db.execute("UPDATE qualifications SET invalidated=1 WHERE trial=?", (qualification["id"],))
                qualification = None
            limits = max(1, min(32, int(health.get("limit", 1))))
            slots = min(row["slots"], limits)
            if (cancel or len(active) >= slots or
                self.campaign["adapter"] not in health.get("adapters", []) or
                health.get("memory_free_mb", 0) < self.campaign["memory_mb"] or
                health.get("disk_free_mb", 0) < self.campaign["disk_mb"] or
                health.get("gpu_free_mb", 0) < self.campaign.get("gpu_memory_mb", 0)):
                return reply
            if qualification and qualification["status"] == "queued":
                if not active and int(health.get("threads", 1)) >= spec["threads"]:
                    trial = {"id": qualification["id"], "params": json.loads(qualification["params"]),
                             "phase": "qualify"}
                    db.execute("UPDATE qualifications SET profile=? WHERE trial=?", (profile, trial["id"]))
                    reply["offer"] = self.assign(db, device, trial, 1, spec["threads"], now)
                return reply
            if spec and (not qualification or qualification["status"] != "passed" or qualification["invalidated"]):
                return reply
            if db.execute("SELECT value FROM settings WHERE name='paused'").fetchone()[0] == "1":
                return reply
            deadline = self.campaign.get("deadline_epoch", float("inf"))
            trials = self.read_trials(db, include_qualifications=False)
            queue = [trial for trial in trials if trial["status"] == "queued"]
            eligible = [trial for trial in queue if now + self.duration(trial["phase"]) <= deadline]
            if eligible:
                trial = eligible[0]
            else:
                proposal = propose(self.campaign, trials, now, self.candidates)
                if not proposal:
                    return reply
                params, phase = proposal
                cur = db.execute("INSERT INTO trials(key,params,phase,status) VALUES (?,?,?,'queued')",
                                 (fingerprint([params, phase]), encode(params), phase))
                trial = {"id": cur.lastrowid, "params": params, "phase": phase}
            training = db.execute("""SELECT min(threads) FROM attempts
                     WHERE trial=? AND status='oom'""", (trial["id"],)).fetchone()[0]
            threads = max(1, min(int(health.get("threads", 1)),
                                 self.campaign.get("threads", 4),
                                 max(1, training // 2) if training else 32))
            reply["offer"] = self.assign(db, device, trial, slots, threads, now)
            return reply

    def assign(self, db, device, trial, slots, threads, now):
        lease = secrets.token_hex(16)
        db.execute("""INSERT INTO attempts(id,trial,device,status,started,expires,slots,threads)
                      VALUES (?,?,?,'running',?,?,?,?)""",
                   (lease, trial["id"], device, now, now + self.lease_seconds, slots, threads))
        db.execute("UPDATE trials SET status='running' WHERE id=?", (trial["id"],))
        offer = dict(trial, adapter=self.campaign["adapter"], lease=lease, threads=threads,
                     timeout=self.duration(trial["phase"]))
        if trial["phase"] == "qualify":
            offer.update(phase="verify", qualification=True, settings=self.campaign["qualification"]["settings"])
        elif "settings" in self.campaign:
            offer["settings"] = self.campaign["settings"]
        return offer

    def duration(self, phase):
        return self.campaign["seconds"] if phase == "screen" else self.campaign["verify_seconds"]

    def check_qualification(self, result):
        spec = self.campaign["qualification"]
        metrics = result.get("metrics", {})
        errors = []
        comparisons = {}
        for key, expected in spec.get("result_fields", {}).items():
            if result.get(key) != expected:
                errors.append(f"{key} does not match the qualification specification")
        for key, expected in (spec["exact_metrics"] | spec["relative_metrics"]).items():
            actual = metrics.get(key)
            matches = type(actual) in (int, float) and math.isfinite(actual)
            if matches:
                matches = (actual == expected if key in spec["exact_metrics"] else
                           abs(actual / expected - 1) <= spec["tolerance"])
            comparisons[key] = {"expected": expected, "actual": actual, "matched": matches}
            if not matches:
                errors.append(f"{key}: expected {expected}, got {actual}")
        return {"matched": not errors, "metrics": comparisons, "errors": errors}

    def upload(self, device, lease, kind, offset, data):
        if kind not in ("log", "artifact") or offset < 0 or len(data) > 1024 * 1024:
            raise ValueError("Invalid evidence chunk")
        column = "log_bytes" if kind == "log" else "artifact_bytes"
        cap = self.campaign.get("artifact_limit_mb", 512) * 1024**2 if kind == "artifact" else 64 * 1024**2
        with self.transaction() as db:
            self.expire(db)
            row = db.execute("SELECT * FROM attempts WHERE id=? AND device=?", (lease, device)).fetchone()
            if not row:
                return {"offset": 0, "closed": True}
            expected = row[column]
            closed = kind == "artifact" and row["status"] != "running"
            if closed or offset != expected or not data or offset + len(data) > cap:
                return {"offset": expected, "closed": closed or offset + len(data) > cap}
            db.execute("INSERT INTO chunks VALUES (?,?,?,?)", (lease, kind, offset, data))
            db.execute(f"UPDATE attempts SET {column}=? WHERE id=?", (offset + len(data), lease))
            return {"offset": offset + len(data), "closed": False}

    def finish(self, device, lease, result):
        with self.transaction() as db:
            self.expire(db)
            row = db.execute("""SELECT a.*, t.phase FROM attempts a JOIN trials t ON a.trial=t.id
                                WHERE a.id=? AND a.device=?""", (lease, device)).fetchone()
            if not row:
                return {"accepted": False}
            if row["status"] in ("expired", "revoked"):
                self.message(db, lease, "Late outcome: " + encode(result)[:8000])
                return {"accepted": False}
            if row["status"] != "running":
                return {"accepted": True, "status": row["status"]}
            status = result.get("status")
            if status not in ("passed", "failed", "oom", "interrupted", "timeout", "environment"):
                raise ValueError("Unknown evaluator status")
            qualification = row["phase"] == "qualify"
            if status == "passed":
                try:
                    if not qualification:
                        values = vector(self.campaign, result.get("metrics", {}))
                    verify = row["phase"] != "screen"
                    if verify and result.get("validated") is not True:
                        raise ValueError("Verification evidence is missing")
                    if verify and (qualification or self.campaign.get("require_artifact")):
                        digest = hashlib.sha256()
                        for part in db.execute("""SELECT data FROM chunks WHERE attempt=? AND
                                                  kind='artifact' ORDER BY offset""", (lease,)):
                            digest.update(part[0])
                        if not row["artifact_bytes"] or digest.hexdigest() != result.get("artifact_sha"):
                            raise ValueError("Verification artifact failed its integrity check")
                        db.execute("UPDATE attempts SET artifact_sha=? WHERE id=?", (digest.hexdigest(), lease))
                    if qualification:
                        profile = db.execute("SELECT profile FROM qualifications WHERE trial=?",
                                             (row["trial"],)).fetchone()["profile"]
                        health = db.execute("SELECT health FROM devices WHERE id=?", (device,)).fetchone()["health"]
                        if self.qualification_profile(json.loads(health)) != profile:
                            raise ValueError("Worker environment changed during qualification")
                        comparison = self.check_qualification(result)
                        result = dict(result, comparison=comparison)
                        if not comparison["matched"]:
                            raise ValueError("; ".join(comparison["errors"]))
                except (ValueError, AttributeError) as exc:
                    result = dict(result, status="failed", reason=str(exc))
                    status = "failed"
            retry = status in {"oom", "interrupted", "environment"}
            self.close_attempt(db, row, status, result, retry)
            if status == "oom":
                db.execute("UPDATE devices SET slots=max(1, slots/2), streak=0 WHERE id=?", (device,))
            if status == "environment" and not qualification:
                db.execute("UPDATE devices SET enabled=0 WHERE id=?", (device,))
                for other in db.execute("SELECT * FROM attempts WHERE device=? AND status='running'",
                                        (device,)).fetchall():
                    self.close_attempt(db, other, "revoked", {"reason": "device preflight failed"}, retry=True)
            if status != "passed":
                return {"accepted": True, "status": status}
            db.execute("UPDATE trials SET status='passed', metrics=? WHERE id=?",
                       (encode(result["metrics"]), row["trial"]))
            if qualification:
                return {"accepted": True, "status": status}
            current = db.execute("SELECT score FROM best_events ORDER BY id DESC LIMIT 1").fetchone()
            score = sum(values) / len(values)
            if row["phase"] == "verify" and (current is None or score < current[0]):
                db.execute("INSERT INTO best_events(attempt,score,recorded) VALUES (?,?,?)",
                           (lease, score, self.clock()))
            machine = db.execute("SELECT health FROM devices WHERE id=?", (device,)).fetchone()
            limit = min(32, json.loads(machine[0] or "{}").get("limit", 1))
            db.execute("""UPDATE devices SET streak=(streak+1)%3,
                          slots=min(?, slots+CASE WHEN streak=2 THEN 1 ELSE 0 END)
                          WHERE id=?""", (limit, device))
            return {"accepted": True, "status": status}

    def read_trials(self, db, include_qualifications=True):
        rows = db.execute("SELECT * FROM trials WHERE (? OR phase<>'qualify') ORDER BY id",
                          (include_qualifications,)).fetchall()
        return [dict(row, params=json.loads(row["params"]),
                     metrics=json.loads(row["metrics"] or "{}")) for row in rows]

    def snapshot(self):
        with self.transaction() as db:
            self.expire(db)
            devices = [dict(row, health=json.loads(row["health"] or "{}")) for row in db.execute(
                "SELECT id,name,enabled,seen,health,slots FROM devices ORDER BY name")]
            if self.campaign.get("qualification"):
                for device in devices:
                    row = self.latest_qualification(db, device["id"])
                    device["qualification"] = ({"status": "retest" if row["invalidated"] else row["status"],
                                                "trial": row["id"], "result": json.loads(row["result"] or "{}")}
                                               if row else {"status": "untested"})
            attempts = [dict(row) for row in db.execute("SELECT * FROM attempts ORDER BY started DESC")]
            best = db.execute("SELECT * FROM best_events ORDER BY id DESC LIMIT 1").fetchone()
            return self.read_trials(db), devices, attempts, dict(best) if best else None

    def evidence(self, lease, kind, file, tail_bytes=None):
        with self.connect() as db:
            start = 0
            if tail_bytes is not None and kind == "log":
                size = db.execute("SELECT log_bytes FROM attempts WHERE id=?", (lease,)).fetchone()
                start = max(0, (size[0] if size else 0) - tail_bytes)
            for offset, data in db.execute("""SELECT offset,data FROM chunks WHERE attempt=? AND
                                     kind=? AND offset+length(data)>? ORDER BY offset""", (lease, kind, start)):
                file.write(data[max(0, start - offset):])

    def event_rows(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM best_events ORDER BY id")]

    def outcome(self, lease):
        with self.connect() as db:
            row = db.execute("""SELECT a.*, t.phase,t.params,t.metrics FROM attempts a
                          JOIN trials t ON t.id=a.trial WHERE a.id=?""", (lease,)).fetchone()
            if not row:
                raise ValueError("Unknown attempt")
            return dict(row, params=json.loads(row["params"]), metrics=json.loads(row["metrics"] or "{}"),
                        result=json.loads(row["result"] or "{}"))
