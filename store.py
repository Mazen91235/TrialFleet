"""Durable logical trials, renewable leases and append-only attempt evidence."""
import contextlib
import hashlib
import json
import math
import re
import secrets
import sqlite3
import time
from pathlib import Path

from runtime_config import DEFAULT_TIMING
from search import candidate_list, contains, encode, fingerprint, propose, score, vector, violations

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS devices (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, secret TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1, seen REAL, health TEXT,
    slots INTEGER NOT NULL DEFAULT 1, streak INTEGER NOT NULL DEFAULT 0, slot_limit INTEGER);
CREATE TABLE IF NOT EXISTS reconnect_requests (
    device TEXT PRIMARY KEY REFERENCES devices(id));
CREATE TABLE IF NOT EXISTS campaign_databases (path TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS trials (
    id INTEGER PRIMARY KEY, key TEXT UNIQUE NOT NULL, params TEXT NOT NULL,
    phase TEXT NOT NULL, status TEXT NOT NULL, metrics TEXT, result TEXT);
CREATE TABLE IF NOT EXISTS trial_repeats (
    trial INTEGER PRIMARY KEY REFERENCES trials(id), source INTEGER NOT NULL REFERENCES trials(id));
CREATE TABLE IF NOT EXISTS qualifications (
    trial INTEGER PRIMARY KEY REFERENCES trials(id),
    device TEXT NOT NULL REFERENCES devices(id), baseline TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS qualifications_by_device ON qualifications(device,trial);
CREATE TABLE IF NOT EXISTS qualification_specs (id TEXT PRIMARY KEY, spec TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS attempts (
    id TEXT PRIMARY KEY, trial INTEGER NOT NULL REFERENCES trials(id),
    device TEXT NOT NULL REFERENCES devices(id), status TEXT NOT NULL,
    started REAL NOT NULL, expires REAL NOT NULL, ended REAL, result TEXT,
    slots INTEGER NOT NULL, threads INTEGER NOT NULL,
    log_bytes INTEGER NOT NULL DEFAULT 0, artifact_bytes INTEGER NOT NULL DEFAULT 0,
    artifact_sha TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS one_active ON attempts(trial) WHERE status='running';
CREATE INDEX IF NOT EXISTS attempts_by_device_status ON attempts(device,status,trial);
CREATE TABLE IF NOT EXISTS chunks (
    attempt TEXT REFERENCES attempts(id), kind TEXT, offset INTEGER, data BLOB,
    PRIMARY KEY (attempt, kind, offset));
CREATE TABLE IF NOT EXISTS best_events (
    id INTEGER PRIMARY KEY, attempt TEXT UNIQUE NOT NULL REFERENCES attempts(id),
    score REAL NOT NULL, recorded REAL NOT NULL, committed TEXT);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, at REAL NOT NULL, attempt TEXT, message TEXT NOT NULL);
"""



RUNTIME_KEYS = frozenset({"score_label", "score_metric", "baseline_metrics", "log_limit_mb", "ordered_sweep"})
LATE_ATTEMPT_STATES = {"expired", "revoked", "pruned", "superseded", "stopped"}
REPEATABLE_TRIAL_STATES = {"passed", "failed", "interrupted", "cancelled"}
WAITING_FOR_WORKER = "awaiting worker"


def campaign_key(campaign):
    """Identity of the trial space, evaluator and ranking inputs."""
    return fingerprint({name: value for name, value in campaign.items() if name not in RUNTIME_KEYS})

class Store:
    def __init__(self, path, campaign, clock=time.time, lease_seconds=DEFAULT_TIMING["lease_seconds"],
                 workers_path=None, policy=None, timing=None, hold_expired=False):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.workers_path = Path(workers_path).resolve() if workers_path is not None else None
        if self.workers_path == self.path.resolve():
            raise ValueError("The worker registry and campaign database must be different files")
        if self.workers_path:
            self.workers_path.parent.mkdir(parents=True, exist_ok=True)
        self.registry = "workers" if self.workers_path else "main"
        self.campaign = campaign
        self.policy = policy
        self.clock = clock
        self.timing = timing
        self.lease_seconds = timing["lease_seconds"] if timing else lease_seconds
        self.offline_seconds = timing["offline_seconds"] if timing else DEFAULT_TIMING["offline_seconds"]
        spec = campaign.get("qualification")
        self.baseline = fingerprint([campaign["adapter"], spec]) if spec else ""
        # Finite spaces are listed once. Continuous or very large spaces are sampled by the policy.
        self.candidates = candidate_list(campaign)
        with self.connect() as db:
            # SQLite requires rollback journals for atomic transactions across attached files.
            db.execute("PRAGMA main.journal_mode=DELETE" if self.workers_path else "PRAGMA main.journal_mode=WAL")
            db.executescript(SCHEMA)
            if self.workers_path:
                db.execute("PRAGMA workers.journal_mode=DELETE")
                # Prefix the created objects. Foreign keys and index targets resolve within that schema.
                db.executescript(re.sub(r"(IF NOT EXISTS )(\w+)", r"\g<1>workers.\2", SCHEMA))
        with self.transaction() as db:
            # Runtime options apply to future decisions without invalidating recorded results.
            key = campaign_key(campaign)
            row = db.execute("SELECT value FROM settings WHERE name='campaign'").fetchone()
            if row and row["value"] != key:
                raise ValueError("Existing database belongs to a different campaign")
            db.execute("INSERT OR IGNORE INTO settings VALUES ('campaign', ?)", (key,))
            db.execute("INSERT OR IGNORE INTO settings VALUES ('paused', '1')")
            db.execute("INSERT OR IGNORE INTO settings VALUES ('journal', '0')")
            if hold_expired:
                enabled = db.execute("INSERT OR IGNORE INTO settings VALUES ('hold_expired', '1')").rowcount
                if enabled:
                    self.hold_existing_expired(db)
            self.hold_expired = db.execute(
                "SELECT 1 FROM settings WHERE name='hold_expired' AND value='1'").fetchone() is not None
            db.execute("INSERT OR REPLACE INTO settings VALUES ('attempt_limit', ?)",
                       (str(campaign.get("attempts", 4)),))
            for schema in {"main", self.registry}:
                if "baseline" not in {row["name"] for row in db.execute(f"PRAGMA {schema}.table_info(qualifications)")}:
                    db.execute(f"ALTER TABLE {schema}.qualifications ADD COLUMN baseline TEXT NOT NULL DEFAULT ''")
                if "slot_limit" not in {row["name"] for row in db.execute(f"PRAGMA {schema}.table_info(devices)")}:
                    db.execute(f"ALTER TABLE {schema}.devices ADD COLUMN slot_limit INTEGER")
            if self.baseline:
                db.execute("UPDATE main.qualifications SET baseline=? WHERE baseline=''", (self.baseline,))
                db.execute(f"INSERT OR IGNORE INTO {self.registry}.qualification_specs VALUES (?,?)",
                           (self.baseline, encode(spec)))
            if self.workers_path:
                self.import_workers(db)
                db.execute("INSERT OR IGNORE INTO workers.campaign_databases VALUES (?)",
                           (str(self.path.resolve()),))

    @contextlib.contextmanager
    def connect(self):
        with contextlib.closing(sqlite3.connect(self.path, timeout=15, uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if self.workers_path:
                db.execute("ATTACH DATABASE ? AS workers", (str(self.workers_path),))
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
                if name == "paused" and not value and self.ordered_sweep:
                    self.fill_ordered_pool(db)
            return db.execute("SELECT value FROM settings WHERE name=?", (name,)).fetchone()[0] == "1"

    def import_workers(self, db):
        """Move legacy enrollments and evidence on first opening an existing campaign."""
        conflicts = db.execute("""SELECT a.id FROM main.devices a JOIN workers.devices b ON a.id=b.id
                                WHERE a.secret<>'' AND a.secret<>b.secret""").fetchall()
        if conflicts:
            raise ValueError("A legacy credential conflicts with the worker registry")
        db.execute("""INSERT OR IGNORE INTO workers.devices(id,name,secret,enabled,seen,health,slots,slot_limit)
                      SELECT id,name,secret,enabled,seen,health,slots,slot_limit FROM main.devices WHERE secret<>''""")
        db.execute("""INSERT OR IGNORE INTO workers.reconnect_requests
                      SELECT r.device FROM main.reconnect_requests r JOIN workers.devices d ON r.device=d.id
                      WHERE d.enabled=1""")
        db.execute("DELETE FROM main.reconnect_requests")
        for trial in db.execute("""SELECT t.*, q.device, q.baseline FROM main.qualifications q
                                   JOIN main.trials t ON t.id=q.trial ORDER BY t.id""").fetchall():
            cursor = db.execute("""INSERT INTO workers.trials(key,params,phase,status,metrics,result)
                                  VALUES (:key,:params,:phase,:status,:metrics,:result)""", dict(trial))
            new_id, old_id = cursor.lastrowid, trial["id"]
            db.execute("INSERT INTO workers.qualifications(trial,device,baseline) VALUES (?,?,?)",
                       (new_id, trial["device"], trial["baseline"]))
            db.execute("""INSERT INTO workers.attempts
                          SELECT id,?,device,status,started,expires,ended,result,slots,threads,
                                 log_bytes,artifact_bytes,artifact_sha
                          FROM main.attempts WHERE trial=?""", (new_id, old_id))
            db.execute("""INSERT INTO workers.chunks SELECT c.* FROM main.chunks c
                          JOIN main.attempts a ON a.id=c.attempt WHERE a.trial=?""", (old_id,))
            db.execute("""INSERT INTO workers.events(at,attempt,message)
                          SELECT e.at,e.attempt,e.message FROM main.events e JOIN main.attempts a ON a.id=e.attempt
                          WHERE a.trial=?""", (old_id,))
            for table in ("chunks", "events"):
                db.execute(f"DELETE FROM main.{table} WHERE attempt IN (SELECT id FROM main.attempts WHERE trial=?)",
                           (old_id,))
            db.execute("DELETE FROM main.attempts WHERE trial=?", (old_id,))
            db.execute("DELETE FROM main.qualifications WHERE trial=?", (old_id,))
            db.execute("DELETE FROM main.trials WHERE id=?", (old_id,))
        db.execute("""UPDATE main.devices SET secret='',seen=NULL,health=NULL WHERE secret<>''""")

    def message(self, db, lease, message, schema):
        db.execute(f"INSERT INTO {schema}.events(at, attempt, message) VALUES (?, ?, ?)",
                   (self.clock(), lease, message))

    def enroll(self, name):
        device, token = secrets.token_hex(8), secrets.token_urlsafe(32)
        with self.transaction() as db:
            db.execute(f"INSERT INTO {self.registry}.devices(id,name,secret) VALUES (?,?,?)",
                       (device, name.strip(), fingerprint(token)))
        return device, token

    def discovery_key_paths(self):
        if not self.workers_path:
            return Path(str(self.path.resolve()) + ".discovery.key"), []
        with self.connect() as db:
            prior_paths = db.execute("SELECT path FROM workers.campaign_databases ORDER BY path").fetchall()
        aliases = [Path(row["path"] + ".discovery.key") for row in prior_paths]
        return Path(str(self.workers_path) + ".discovery.key"), [path for path in aliases if path.is_file()]

    def authenticate(self, device, token, enabled=True):
        with self.connect() as db:
            row = db.execute(f"SELECT secret,enabled FROM {self.registry}.devices WHERE id=?", (device,)).fetchone()
        return bool(row and (row["enabled"] or not enabled) and
                    secrets.compare_digest(row["secret"], fingerprint(token)))

    def reconfigure_device(self, device):
        token = secrets.token_urlsafe(32)
        with self.transaction() as db:
            changed = db.execute(f"""UPDATE {self.registry}.devices SET secret=?, seen=NULL
                                     WHERE id=? AND enabled=1""", (fingerprint(token), device))
            if not changed.rowcount:
                raise ValueError("Select an active device to reconfigure.")
        return token

    def latest_qualification(self, db, device):
        schema = self.registry
        return db.execute(f"""SELECT t.* FROM {schema}.qualifications q JOIN {schema}.trials t ON t.id=q.trial
                             WHERE q.device=? AND q.baseline=? ORDER BY q.trial DESC LIMIT 1""",
                          (device, self.baseline)).fetchone()

    def request_reconnect(self, device):
        with self.transaction() as db:
            if not db.execute(f"SELECT 1 FROM {self.registry}.devices WHERE id=? AND enabled=1", (device,)).fetchone():
                raise ValueError("Select an enrolled device")
            db.execute(f"INSERT OR IGNORE INTO {self.registry}.reconnect_requests VALUES (?)", (device,))
            if self.workers_path:
                db.execute("UPDATE main.devices SET enabled=1 WHERE id=?", (device,))

    def reconnect_requested(self, device):
        with self.connect() as db:
            row = db.execute(f"""SELECT d.enabled, r.device AS pending FROM {self.registry}.devices d
                                LEFT JOIN {self.registry}.reconnect_requests r ON r.device=d.id
                                WHERE d.id=?""", (device,)).fetchone()
        return bool(row and (not row["enabled"] or row["pending"]))

    def queue_qualification(self, device):
        spec = self.campaign.get("qualification")
        if not spec:
            raise ValueError("This campaign has no worker qualification test")
        schema = self.registry
        with self.transaction() as db:
            self.expire(db)
            if not db.execute(f"SELECT 1 FROM {schema}.devices WHERE id=? AND enabled=1", (device,)).fetchone():
                raise ValueError("Select an enrolled device")
            previous = self.latest_qualification(db, device)
            if previous and previous["status"] in {"queued", "running"}:
                raise ValueError("This device already has a qualification queued or running")
            cursor = db.execute(f"INSERT INTO {schema}.trials(key,params,phase,status) VALUES (?,?,'qualify','queued')",
                                ("qualification:" + secrets.token_hex(16), encode(spec.get("params", {}))))
            trial = cursor.lastrowid
            db.execute(f"INSERT INTO {schema}.qualifications(trial,device,baseline) VALUES (?,?,?)",
                       (trial, device, self.baseline))
            return self.trial_id(schema, trial)

    def verify_worker(self, device):
        spec = self.campaign.get("qualification")
        if not spec:
            raise ValueError("This campaign has no worker test to skip.")
        schema = self.registry
        with self.transaction() as db:
            if not db.execute(f"SELECT 1 FROM {schema}.devices WHERE id=? AND enabled=1", (device,)).fetchone():
                raise ValueError("Select an enrolled device.")
            latest = self.latest_qualification(db, device)
            if latest and latest["status"] == "passed":
                return self.trial_id(schema, latest["id"])
            if latest and latest["status"] in ("queued", "running"):
                reason = {"reason": "Qualification skipped by the Coordinator operator"}
                for storage, attempt in self.active_attempts(db, device=device):
                    if storage == schema and attempt["trial"] == latest["id"]:
                        self.close_attempt(db, schema, attempt, "revoked", reason)
                db.execute(f"UPDATE {schema}.trials SET status='failed', result=? WHERE id=?",
                           (encode(reason), latest["id"]))
            audit = encode({"status": "passed", "operator_verified": True, "at": self.clock()})
            trial = db.execute(f"""INSERT INTO {schema}.trials(key,params,phase,status,result)
                                VALUES (?,?,'qualify','passed',?)""",
                               ("qualification:" + secrets.token_hex(16), encode(spec.get("params", {})), audit)).lastrowid
            db.execute(f"INSERT INTO {schema}.qualifications(trial,device,baseline) VALUES (?,?,?)",
                       (trial, device, self.baseline))
            return self.trial_id(schema, trial)

    def trial_id(self, schema, trial):
        return f"Q-{trial}" if schema == "workers" else trial

    def attempt_schema(self, db, lease):
        if self.workers_path and db.execute("SELECT 1 FROM workers.attempts WHERE id=?", (lease,)).fetchone():
            return "workers"
        return "main"

    def active_attempts(self, db, device=None, expires=None):
        for schema in dict.fromkeys(("main", self.registry)):
            if device is not None:
                rows = db.execute(f"SELECT * FROM {schema}.attempts WHERE status='running' AND device=?",
                                  (device,)).fetchall()
            else:
                rows = db.execute(f"""SELECT a.* FROM {schema}.attempts a
                                  JOIN {schema}.trials t ON t.id=a.trial
                                  WHERE a.status='running' AND a.expires<=? AND t.phase!='qualify'""",
                                  (expires,)).fetchall()
            for row in rows:
                yield schema, row

    def close_attempt(self, db, schema, attempt, status, result, retry=False):
        trial, lease = attempt["trial"], attempt["id"]
        db.execute(f"UPDATE {schema}.attempts SET status=?, ended=?, result=? WHERE id=?",
                   (status, self.clock(), encode(result), lease))
        count = db.execute(f"SELECT count(*) FROM {schema}.attempts WHERE trial=? AND status<>'environment'",
                           (trial,)).fetchone()[0]
        is_qualification = db.execute(f"SELECT 1 FROM {schema}.qualifications WHERE trial=?", (trial,)).fetchone()
        trial_status = "queued" if retry and not is_qualification and count < self.campaign.get("attempts", 4) else "failed"
        db.execute(f"UPDATE {schema}.trials SET status=?, result=? WHERE id=?", (trial_status, encode(result), trial))
        self.message(db, lease, status, schema)

    def expire(self, db):
        if self.hold_expired:
            return
        for schema, row in self.active_attempts(db, expires=self.clock()):
            self.close_attempt(db, schema, row, "expired", {"reason": "lease expired"}, retry=True)

    def hold_existing_expired(self, db):
        # A queued retry from an older Coordinator can still have a running Worker or saved result.
        for attempt in db.execute(f"""SELECT a.id,a.trial FROM main.attempts a
                                    JOIN main.trials t ON t.id=a.trial
                                    JOIN {self.registry}.devices d ON d.id=a.device AND d.enabled=1
                                    WHERE t.phase<>'qualify' AND t.status='queued' AND a.status='expired'
                                    AND json_extract(a.result,'$.reason')='lease expired'
                                    AND a.rowid=(SELECT MAX(other.rowid) FROM main.attempts other
                                                 WHERE other.trial=a.trial)""").fetchall():
            db.execute("UPDATE main.attempts SET status='running', ended=NULL, result=NULL WHERE id=?",
                       (attempt["id"],))
            db.execute("UPDATE main.trials SET status='running', result=NULL WHERE id=?", (attempt["trial"],))
            self.message(db, attempt["id"], "Reserved expired attempt for Worker recovery", "main")

    def requeue_held(self, lease):
        with self.transaction() as db:
            row = db.execute("""SELECT a.* FROM main.attempts a JOIN main.trials t ON t.id=a.trial
                                WHERE a.id=? AND t.phase<>'qualify'""", (lease,)).fetchone()
            if not row or self.display_status(row, "verify", self.clock()) != WAITING_FOR_WORKER:
                raise ValueError("This attempt is no longer awaiting its worker.")
            self.close_attempt(db, "main", row, "expired",
                               {"reason": "Operator requeued the attempt while awaiting its worker"}, retry=True)
            return db.execute("SELECT status FROM main.trials WHERE id=?", (row["trial"],)).fetchone()[0]

    def manage_trial(self, trial, action):
        with self.transaction() as db:
            self.expire(db)
            row = db.execute("SELECT * FROM main.trials WHERE id=? AND phase<>'qualify'", (trial,)).fetchone()
            if not row:
                raise ValueError("Select an allocated optimization trial.")
            if action == "repeat" and row["status"] in REPEATABLE_TRIAL_STATES:
                if db.execute("""SELECT 1 FROM trials WHERE params=? AND phase=? AND status IN ('queued','running')""",
                              (row["params"], row["phase"])).fetchone():
                    raise ValueError("These parameters are already queued or running in this phase.")
                cursor = db.execute("INSERT INTO trials(key,params,phase,status) VALUES (?,?,?,'queued')",
                                    ("repeat:" + secrets.token_hex(16), row["params"], row["phase"]))
                db.execute("INSERT INTO trial_repeats VALUES (?,?)", (cursor.lastrowid, trial))
                return cursor.lastrowid
            if action == "interrupt" and row["status"] == "running":
                active = db.execute("SELECT * FROM attempts WHERE trial=? AND status='running'", (trial,)).fetchone()
                if not active:
                    raise ValueError("This trial no longer has an active attempt.")
                reason = {"reason": "Interrupted by the operator"}
                self.close_attempt(db, "main", active, "stopped", reason)
                db.execute("UPDATE trials SET status='interrupted' WHERE id=?", (trial,))
                return trial
            if action == "cancel":
                if row["status"] == "queued":
                    db.execute("UPDATE trials SET status='cancelled', result=? WHERE id=?",
                               (encode({"reason": "Skipped by the operator"}), trial))
                    return trial
                if row["status"] == "running":
                    assigned = db.execute(f"""SELECT d.name FROM main.attempts a
                        JOIN {self.registry}.devices d ON d.id=a.device
                        WHERE a.trial=? AND a.status='running'""", (trial,)).fetchone()
                    worker = f" to {assigned['name']}" if assigned else ""
                    raise ValueError(f"Trial {trial} was already assigned{worker} before Skip was applied. "
                                     "Use Interrupt trial to stop the active attempt.")
                raise ValueError(f"Trial {trial} is already {row['status']}. Skip only applies to queued trials.")
            raise ValueError(f"This {row['status']} trial cannot be changed by that action.")

    def cancel_seed(self, index):
        seeds = self.campaign.get("seeds", [])
        if not 0 <= index < len(seeds):
            raise ValueError("Unknown planned seed.")
        phase = "screen" if self.campaign.get("screen") else "verify"
        seed = seeds[index]
        with self.transaction() as db:
            if db.execute("SELECT 1 FROM trials WHERE params=? AND phase=?", (encode(seed), phase)).fetchone():
                raise ValueError("This seed is already allocated. Select its trial instead.")
            count = db.execute("""SELECT count(*) FROM trials t LEFT JOIN trial_repeats r ON r.trial=t.id
                                  WHERE t.phase<>'qualify' AND r.trial IS NULL""").fetchone()[0]
            if count >= self.campaign["budget"]:
                raise ValueError("Every trial in this campaign budget is already allocated.")
            return db.execute("""INSERT INTO trials(key,params,phase,status,result) VALUES (?,?,?,'cancelled',?)""",
                              (fingerprint([seed, phase]), encode(seed), phase,
                               encode({"reason": "Planned seed skipped by the operator"}))).lastrowid

    def display_status(self, attempt, phase, now):
        if (self.hold_expired and phase != "qualify" and attempt["status"] == "running"
                and attempt["expires"] <= now):
            return WAITING_FOR_WORKER
        return attempt["status"]

    @property
    def ordered_sweep(self):
        if self.policy is None:
            return self.campaign.get("ordered_sweep")

    def fill_ordered_pool(self, db):
        parameter = self.ordered_sweep["parameter"]
        known = {row["params"][parameter] for row in self.read_trials(db, include_qualifications=False)}
        for _, candidate in sorted(self.candidates, key=lambda item: item[1][parameter],
                                   reverse=self.ordered_sweep["order"] == "descending"):
            if len(known) >= self.campaign["budget"]:
                break
            value = candidate[parameter]
            if value not in known:
                db.execute("INSERT INTO trials(key,params,phase,status) VALUES (?,?,'verify','queued')",
                           (fingerprint([candidate, "verify"]), encode(candidate)))
                known.add(value)

    def prune_ordered_sweep(self, db, row, result):
        if not (sweep := self.ordered_sweep):
            return
        rule = sweep["prune_on"]
        evidence = result.get(rule["field"])
        if result.get("reason") != rule["reason"] or not isinstance(evidence, dict):
            return
        for name, condition in rule["checks"].items():
            value = evidence.get(name)
            if (type(value) not in (int, float) or not math.isfinite(value)
                    or ("equals" in condition and value != condition["equals"])
                    or ("min" in condition and value < condition["min"])
                    or ("below" in condition and value >= condition["below"])):
                return
        parameter = sweep["parameter"]
        boundary = json.loads(db.execute("SELECT params FROM trials WHERE id=?", (row["trial"],)).fetchone()[0])[parameter]
        self.fill_ordered_pool(db)
        reason = {"reason": f"Pruned by ordered sweep after {parameter}={boundary:g}: {rule['reason']}",
                  "source_attempt": row["id"]}
        for trial in self.read_trials(db, include_qualifications=False):
            value = trial["params"][parameter]
            later = value < boundary if sweep["order"] == "descending" else value > boundary
            if not later or trial["status"] not in ("queued", "running"):
                continue
            active = db.execute("SELECT * FROM attempts WHERE trial=? AND status='running'", (trial["id"],)).fetchone()
            if active:
                self.close_attempt(db, "main", active, "pruned", reason)
            else:
                db.execute("UPDATE trials SET status='failed', result=? WHERE id=?", (encode(reason), trial["id"]))

    def remove(self, device):
        with self.transaction() as db:
            self.disable(db, device, "device removed")

    def delete_device(self, device):
        """Permanently remove a disabled device and its evidence across linked campaigns."""
        with self.connect() as db, db:
            schemas = list(dict.fromkeys(("main", self.registry)))

            def campaign_paths():
                return {Path(row[0]) for row in db.execute(
                    f"SELECT path FROM {self.registry}.campaign_databases")} - {self.path.resolve()}

            paths = campaign_paths()
            if len(paths) + len(schemas) - 1 > db.getlimit(sqlite3.SQLITE_LIMIT_ATTACHED):
                raise ValueError("Too many linked campaign databases for one safe deletion.")
            for index, path in enumerate(sorted(paths)):
                schema = f"campaign_{index}"
                try:
                    db.execute(f"ATTACH DATABASE ? AS {schema}", (path.as_uri() + "?mode=rw",))
                    if db.execute(f"PRAGMA {schema}.journal_mode").fetchone()[0] != "delete":
                        raise ValueError(f"Open this linked campaign with its worker registry first: {path}")
                except sqlite3.Error as exc:
                    raise ValueError(f"Cannot open linked campaign database: {path}") from exc
                schemas.append(schema)
            db.execute("BEGIN IMMEDIATE")
            if campaign_paths() != paths:
                raise ValueError("Linked campaign databases changed. Try the deletion again.")
            row = db.execute(f"SELECT enabled FROM {self.registry}.devices WHERE id=?", (device,)).fetchone()
            if (row and row["enabled"]) or (not row and not db.execute(
                    "SELECT 1 FROM main.devices WHERE id=?", (device,)).fetchone()):
                raise ValueError("Select a removed device to delete.")
            for schema in schemas:
                if db.execute(f"""SELECT 1 FROM {schema}.best_events b JOIN {schema}.attempts a
                                   ON a.id=b.attempt WHERE a.device=? LIMIT 1""", (device,)).fetchone():
                    raise ValueError("This device produced a best run and cannot be deleted.")
            for schema in schemas:
                self.delete_device_evidence(db, schema, device)

    def delete_device_evidence(self, db, schema, device):
        # Keep campaign candidates and attempts made by the other devices.
        affected = db.execute(f"""SELECT t.id, t.status, t.result,
                                  (SELECT a.device FROM {schema}.attempts a WHERE a.trial=t.id
                                   ORDER BY a.rowid DESC LIMIT 1) AS latest_device,
                                  EXISTS (SELECT 1 FROM {schema}.attempts a
                                          WHERE a.trial=t.id AND a.device=? AND a.result=t.result) AS owns_result
                                  FROM {schema}.trials t WHERE t.id IN
                                  (SELECT trial FROM {schema}.attempts WHERE device=?)
                                  OR json_extract(t.result, '$.source_attempt') IN
                                  (SELECT id FROM {schema}.attempts WHERE device=?)""",
                              (device, device, device)).fetchall()
        pruned = {row["id"] for row in affected if db.execute(f"""SELECT 1 FROM {schema}.attempts
                   WHERE id=json_extract(?, '$.source_attempt') AND device=?""",
                   (row["result"], device)).fetchone()}
        tests = db.execute(f"SELECT trial FROM {schema}.qualifications WHERE device=?", (device,)).fetchall()
        for table in ("chunks", "events"):
            db.execute(f"""DELETE FROM {schema}.{table} WHERE attempt IN
                           (SELECT id FROM {schema}.attempts WHERE device=?)""", (device,))
        db.execute(f"UPDATE {schema}.attempts SET result=NULL WHERE json_extract(result, '$.source_attempt') IN "
                   f"(SELECT id FROM {schema}.attempts WHERE device=?)", (device,))
        db.execute(f"DELETE FROM {schema}.attempts WHERE device=?", (device,))
        db.execute(f"DELETE FROM {schema}.qualifications WHERE device=?", (device,))
        db.executemany(f"DELETE FROM {schema}.trials WHERE id=?", tests)
        limit = db.execute(f"SELECT value FROM {schema}.settings WHERE name='attempt_limit'").fetchone()
        limit = int(limit[0]) if limit else 4
        for row in affected:
            trial = row["id"]
            if row["status"] in {"cancelled", "interrupted"}:
                continue
            if row["latest_device"] != device and not row["owns_result"] and trial not in pruned:
                continue
            remaining = db.execute(f"""SELECT status,result FROM {schema}.attempts WHERE trial=?
                                       ORDER BY rowid DESC""", (trial,)).fetchall()
            latest = remaining[0] if remaining else None
            result = latest["result"] if latest else None
            metrics = None
            if latest and latest["status"] == "passed":
                status = "passed"
                metrics = encode(json.loads(result)["metrics"])
            elif latest and latest["status"] == "running":
                status = "running"
            elif (not latest or trial in pruned or
                  (latest["status"] in {"expired", "revoked", "oom", "interrupted", "environment"}
                   and sum(item['status'] != 'environment' for item in remaining) < limit)):
                status, result = "queued", None
            else:
                status = "failed"
            db.execute(f"UPDATE {schema}.trials SET status=?,metrics=?,result=? WHERE id=?",
                       (status, metrics, result, trial))
        db.execute(f"DELETE FROM {schema}.reconnect_requests WHERE device=?", (device,))
        db.execute(f"DELETE FROM {schema}.devices WHERE id=?", (device,))

    def disable(self, db, device, reason):
        schema = self.registry
        db.execute(f"UPDATE {schema}.devices SET enabled=0 WHERE id=?", (device,))
        db.execute(f"DELETE FROM {schema}.reconnect_requests WHERE device=?", (device,))
        db.execute(f"""UPDATE {schema}.trials SET status='failed',result=? WHERE status='queued' AND id IN
                       (SELECT trial FROM {schema}.qualifications WHERE device=?)""",
                   (encode({"reason": reason}), device))
        for storage, row in self.active_attempts(db, device=device):
            self.close_attempt(db, storage, row, "revoked", {"reason": reason}, retry=True)

    def poll(self, device, health, leases, saved_tests=None, pending_reports=None):
        now = self.clock()
        registry = self.registry
        with self.transaction() as db:
            self.expire(db)
            row = db.execute(f"SELECT * FROM {registry}.devices WHERE id=? AND enabled=1", (device,)).fetchone()
            if not row:
                return {"cancel": leases, "offer": None, "revoked": True}
            limit = max(1, min(32, int(health.get("limit", 1))))
            previous_limit = row["slot_limit"]
            slots = limit if previous_limit is None or row["slots"] == previous_limit else min(row["slots"], limit)
            db.execute(f"UPDATE {registry}.devices SET seen=?, health=?, slots=?, slot_limit=? WHERE id=?",
                       (now, encode(health), slots, limit, device))
            db.execute(f"DELETE FROM {registry}.reconnect_requests WHERE device=?", (device,))
            qualification = self.latest_qualification(db, device) if self.campaign.get("qualification") else None
            if qualification and qualification["status"] == "failed" and saved_tests:
                expired = db.execute(f"""SELECT id FROM {registry}.attempts
                    WHERE trial=? AND device=? AND status='expired' ORDER BY started DESC LIMIT 1""",
                    (qualification["id"], device)).fetchone()
                if expired and expired["id"] in saved_tests:
                    db.execute(f"""UPDATE {registry}.attempts SET status='running', ended=NULL, result=NULL
                                   WHERE id=?""", (expired["id"],))
                    db.execute(f"""UPDATE {registry}.trials SET status='running', result=NULL WHERE id=?""",
                               (qualification["id"],))
                    self.message(db, expired["id"], "Resumed upload of saved worker test.", registry)
            reported_leases = set(leases)
            reportable = set()
            if pending_reports is not None:
                reported_leases.difference_update(pending_reports)
                if pending_reports:
                    for schema in dict.fromkeys(("main", registry)):
                        reportable.update(item["id"] for item in db.execute(
                            f"""SELECT id FROM {schema}.attempts WHERE device=?
                                AND id IN (SELECT value FROM json_each(?))""", (device, encode(pending_reports))))
            worker_leases = reported_leases | reportable
            assigned = {item["id"]: (schema, item) for schema, item in self.active_attempts(db, device=device)}
            active = {lease: schema for lease, (schema, _) in assigned.items()}
            for lease in active.keys() & worker_leases:
                db.execute(f"UPDATE {active[lease]}.attempts SET expires=? WHERE id=?",
                           (now + self.lease_seconds, lease))
            continuing = {row["id"]: row["trial"] for row in db.execute("""
                SELECT a.id,a.trial FROM main.attempts a JOIN main.trials t ON a.trial=t.id
                WHERE a.device=? AND a.status='expired' AND t.phase<>'qualify'
                AND t.status IN ('queued', 'running')""", (device,)) if row["id"] in worker_leases}
            cancel = sorted(reported_leases - active.keys() - continuing.keys())
            reply = {"cancel": cancel, "offer": None, "lease_seconds": self.lease_seconds}
            if pending_reports is not None:
                reply["reportable"] = sorted(reportable)
            if self.timing:
                reply["timing"] = self.timing
            spec = self.campaign.get("qualification")
            qualification = self.latest_qualification(db, device) if spec else None
            if spec:
                reply["verified"] = bool(qualification and qualification["status"] == "passed")
                reply["qualification_lease"] = next((item["id"] for schema, item in self.active_attempts(db, device=device)
                    if schema == registry and qualification and item["trial"] == qualification["id"]), None)
            testing = qualification is not None and qualification["status"] == "queued"
            limits_config = self.campaign | spec if testing else self.campaign
            if not cancel and saved_tests is not None:
                for lease in active.keys() - worker_leases - set(saved_tests):
                    schema, attempt = assigned[lease]
                    trial = db.execute(f"SELECT id,params,phase FROM {schema}.trials WHERE id=?",
                                       (attempt["trial"],)).fetchone()
                    reply["offer"] = self.job_offer(dict(trial, params=json.loads(trial["params"])),
                                                    lease, attempt["threads"], attempt["started"])
                    return reply
            if (cancel or reply.get("qualification_lease") or len(active) + len(continuing) >= slots or
                self.campaign["adapter"] not in health.get("adapters", []) or
                health.get("memory_free_mb", 0) < limits_config["memory_mb"] or
                health.get("disk_free_mb", 0) < limits_config["disk_mb"] or
                health.get("gpu_free_mb", 0) < limits_config.get("gpu_memory_mb", 0) or
                health.get("gpu_slots_free", len(health.get("gpus") or [])) < limits_config.get("gpus", 0)):
                return reply
            if testing:
                threads = spec.get("threads", 1)
                if not active and int(health.get("threads", 1)) >= threads:
                    trial = {"id": qualification["id"], "params": json.loads(qualification["params"]),
                             "phase": "qualify"}
                    reply["offer"] = self.assign(db, device, trial, 1, threads, now)
                return reply
            if spec and (not qualification or qualification["status"] != "passed"):
                return reply
            if db.execute("SELECT value FROM settings WHERE name='paused'").fetchone()[0] == "1":
                return reply
            if self.workers_path and db.execute("SELECT 1 FROM main.devices WHERE id=? AND enabled=0",
                                                (device,)).fetchone():
                return reply
            deadline = self.campaign.get("deadline_epoch", float("inf"))
            trials = self.read_trials(db, include_qualifications=False)
            continuing_trials = set(continuing.values())
            queue = [trial for trial in trials if trial["status"] == "queued" and trial["id"] not in continuing_trials]
            eligible = [trial for trial in queue if now + self.duration(trial["phase"]) <= deadline]
            if eligible:
                trial = eligible[0]
            else:
                # Explicit reruns get fresh attempts without spending another search-budget slot.
                # A successful rerun supplies evidence for the original candidate.
                if any(trial["retry_of"] for trial in trials):
                    originals = {(encode(trial["params"]), trial["phase"]): trial for trial in trials
                                 if trial["retry_of"] is None}
                    for repeat in trials:
                        if repeat["retry_of"] is None or repeat["status"] != "passed":
                            continue
                        key = (encode(repeat["params"]), repeat["phase"])
                        original = originals[key]
                        if original["status"] != "passed" or (
                                score(self.campaign, repeat["metrics"]) < score(self.campaign, original["metrics"])):
                            originals[key] = dict(original, status="passed", metrics=repeat["metrics"])
                    trials = list(originals.values())
                proposal = self.proposal(trials, now)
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

    def proposal(self, trials, now):
        if self.policy is None:
            return propose(self.campaign, trials, now, self.candidates)
        if len(trials) >= self.campaign["budget"]:
            return None
        deadline = self.campaign.get("deadline_epoch", math.inf)
        if now + min(self.duration("verify"), self.duration("screen")) > deadline:
            return None
        # Deep-copy inputs so a policy cannot mutate the live campaign or candidate cache.
        try:
            proposed = self.policy(*json.loads(encode([self.campaign, trials, now, self.candidates])))
            if proposed is None:
                return None
            params, phase = proposed
            valid_phases = {"screen", "verify"} if self.campaign.get("screen") else {"verify"}
            if phase not in valid_phases or not contains(self.campaign, params):
                raise ValueError("Proposal outside the configured search space")
            if any(row["phase"] == phase and row["params"] == params for row in trials):
                raise ValueError("Proposal has already been tried")
            if now + self.duration(phase) > deadline:
                return None
            return params, phase
        except Exception as exc:
            raise ValueError(f"Search policy failed: {exc}") from exc

    def assign(self, db, device, trial, slots, threads, now):
        lease = secrets.token_hex(16)
        qualify = trial["phase"] == "qualify"
        schema = self.registry if qualify else "main"
        if self.workers_path and not qualify:
            db.execute("""INSERT OR IGNORE INTO main.devices(id,name,secret)
                          SELECT id,name,'' FROM workers.devices WHERE id=?""", (device,))
        db.execute(f"""INSERT INTO {schema}.attempts(id,trial,device,status,started,expires,slots,threads)
                      VALUES (?,?,?,'running',?,?,?,?)""",
                   (lease, trial["id"], device, now, now + self.lease_seconds, slots, threads))
        db.execute(f"UPDATE {schema}.trials SET status='running' WHERE id=?", (trial["id"],))
        return self.job_offer(trial, lease, threads, now)

    def job_offer(self, trial, lease, threads, started):
        qualify = trial["phase"] == "qualify"
        offer = dict(trial, adapter=self.campaign["adapter"], lease=lease, threads=threads, assigned_at=started,
                     objectives=self.campaign["objectives"], campaign=campaign_key(self.campaign),
                     timeout=self.duration(trial["phase"]), gpus=self.campaign.get("gpus", 0))
        if qualify:
            spec = self.campaign["qualification"]
            offer.update(phase="verify", qualification=True, settings=spec.get("settings", {}),
                         timeout=spec.get("timeout_seconds", offer["timeout"]), gpus=spec.get("gpus", 0))
        elif "settings" in self.campaign:
            offer["settings"] = self.campaign["settings"]
        return offer

    def duration(self, phase):
        return self.campaign["seconds"] if phase == "screen" else self.campaign["verify_seconds"]

    def check_qualification(self, result, spec=None):
        spec = spec if spec is not None else self.campaign["qualification"]
        metrics = result.get("metrics", {})
        errors = []
        comparisons = {}
        for key, expected in spec.get("result_fields", {}).items():
            if result.get(key) != expected:
                errors.append(f"{key} does not match the qualification specification")
        exact = spec.get("exact_metrics", {})
        relative = spec.get("relative_metrics", {})
        bounds = spec.get("metric_bounds", {})
        for key in sorted(exact.keys() | relative.keys() | bounds.keys()):
            actual = metrics.get(key)
            numeric = type(actual) in (int, float) and math.isfinite(actual)
            expectations = {}
            matches = key in metrics
            if key in exact:
                expected = exact[key]
                matches &= actual == expected and (type(actual) is type(expected) or
                                                     (numeric and type(expected) in (int, float)))
                expectations["exact"] = expected
            if key in relative:
                expected = relative[key]
                matches &= numeric and abs(actual / expected - 1) <= spec.get("tolerance", .001)
                expectations["relative"] = expected
            if key in bounds:
                limit = bounds[key]
                matches &= numeric and limit.get("min", -math.inf) <= actual <= limit.get("max", math.inf)
                expectations.update(limit)
            comparisons[key] = {"expected": expectations, "actual": actual, "matched": matches}
            if not matches:
                errors.append(f"{key}: expected {expectations}, got {actual}")
        return {"matched": not errors, "metrics": comparisons, "errors": errors}

    def upload(self, device, lease, kind, offset, data):
        if kind not in ("log", "artifact") or offset < 0 or len(data) > 1024 * 1024:
            raise ValueError("Invalid evidence chunk")
        column = "log_bytes" if kind == "log" else "artifact_bytes"
        with self.transaction() as db:
            self.expire(db)
            schema = self.attempt_schema(db, lease)
            row = db.execute(f"SELECT * FROM {schema}.attempts WHERE id=? AND device=?", (lease, device)).fetchone()
            if not row:
                return {"offset": 0, "closed": True, "unavailable": True}
            artifact_cap = 512 if schema == "workers" else self.campaign.get("artifact_limit_mb", 512)
            cap = (artifact_cap if kind == "artifact" else self.campaign.get("log_limit_mb", 512)) * 1024**2
            expected = row[column]
            closed = kind == "artifact" and row["status"] != "running" and row["status"] not in LATE_ATTEMPT_STATES
            if closed or offset != expected or not data or offset + len(data) > cap:
                return {"offset": expected, "closed": closed or offset + len(data) > cap}
            db.execute(f"INSERT INTO {schema}.chunks VALUES (?,?,?,?)", (lease, kind, offset, data))
            db.execute(f"UPDATE {schema}.attempts SET {column}=? WHERE id=?", (offset + len(data), lease))
            if self.hold_expired and row["status"] == "running":
                db.execute(f"UPDATE {schema}.attempts SET expires=? WHERE id=?",
                           (self.clock() + self.lease_seconds, lease))
            return {"offset": offset + len(data), "closed": False}

    def late_outcome(self, db, schema, row, result):
        message = "Late outcome: " + encode(result)
        if not db.execute(f"SELECT 1 FROM {schema}.events WHERE attempt=? AND message=?",
                          (row["id"], message)).fetchone():
            self.message(db, row["id"], message, schema)
        return {"accepted": False, "evidence_received": True, "status": row["status"]}

    def finish(self, device, lease, result):
        with self.transaction() as db:
            self.expire(db)
            schema = self.attempt_schema(db, lease)
            row = db.execute(f"""SELECT a.*, t.phase, t.status AS trial_status, s.spec FROM {schema}.attempts a
                                 JOIN {schema}.trials t ON a.trial=t.id
                                 LEFT JOIN {schema}.qualifications q ON q.trial=t.id
                                 LEFT JOIN {schema}.qualification_specs s ON s.id=q.baseline
                                 WHERE a.id=? AND a.device=?""", (lease, device)).fetchone()
            if not row:
                return {"accepted": False}
            enabled = db.execute(f"SELECT 1 FROM {self.registry}.devices WHERE id=? AND enabled=1",
                                 (device,)).fetchone()
            if row["status"] == "running" and not enabled:
                self.close_attempt(db, schema, row, "revoked", {"reason": "device removed"}, retry=True)
                return {"accepted": False}
            salvage = (row["status"] == "expired" and enabled and row["phase"] != "qualify"
                       and row["trial_status"] in ("queued", "running") and result.get("status") == "passed")
            if row["status"] in LATE_ATTEMPT_STATES and not salvage:
                return self.late_outcome(db, schema, row, result)
            if row["status"] != "running" and not salvage:
                return {"accepted": True, "status": row["status"]}
            status = result.get("status")
            if status not in ("passed", "failed", "oom", "interrupted", "timeout", "environment"):
                raise ValueError("Unknown evaluator status")
            qualification = row["phase"] == "qualify"
            if status == "passed":
                try:
                    spec = json.loads(row["spec"]) if qualification and row["spec"] else None
                    if not qualification:
                        vector(self.campaign, result.get("metrics", {}))
                        if broken := violations(self.campaign, result.get("metrics", {})):
                            raise ValueError("Constraint violated: " + "; ".join(broken))
                    verify = row["phase"] != "screen"
                    if verify and result.get("validated") is not True:
                        raise ValueError("Verification evidence is missing")
                    needs_artifact = spec.get("require_artifact", True) if spec else self.campaign.get("require_artifact")
                    if verify and needs_artifact:
                        digest = hashlib.sha256()
                        for part in db.execute(f"""SELECT data FROM {schema}.chunks WHERE attempt=? AND
                                                  kind='artifact' ORDER BY offset""", (lease,)):
                            digest.update(part[0])
                        if not row["artifact_bytes"] or digest.hexdigest() != result.get("artifact_sha"):
                            raise ValueError("Verification artifact failed its integrity check")
                        db.execute(f"UPDATE {schema}.attempts SET artifact_sha=? WHERE id=?",
                                   (digest.hexdigest(), lease))
                    if qualification:
                        if not spec:
                            raise ValueError("Qualification specification is unavailable")
                        comparison = self.check_qualification(result, spec)
                        result = dict(result, comparison=comparison)
                        if not comparison["matched"]:
                            raise ValueError("; ".join(comparison["errors"]))
                except (ValueError, AttributeError) as exc:
                    result = dict(result, status="failed", reason=str(exc))
                    status = "failed"
            if salvage:
                if status != "passed":
                    return self.late_outcome(db, schema, row, result)
                replacement = db.execute(f"""SELECT * FROM {schema}.attempts
                                             WHERE trial=? AND status='running'""", (row["trial"],)).fetchone()
                if replacement:
                    self.close_attempt(db, schema, replacement, "superseded",
                                       {"reason": "An earlier attempt returned a passing result first",
                                        "winning_attempt": lease})
                self.message(db, lease, "Accepted passing result after lease expiration", schema)
            retry = status in {"oom", "interrupted", "environment"}
            self.close_attempt(db, schema, row, status, result, retry)
            if status == "failed" and not qualification:
                self.prune_ordered_sweep(db, row, result)
            if status == "oom":
                db.execute(f"UPDATE {self.registry}.devices SET slots=min(slots, ?) WHERE id=?",
                           (max(1, row["slots"] // 2), device))
            if status == "environment" and not qualification:
                if self.workers_path:
                    # The new RTL may simply be missing locally. Preserve the worker's global enrollment.
                    db.execute("UPDATE main.devices SET enabled=0 WHERE id=?", (device,))
                    for storage, other in self.active_attempts(db, device=device):
                        if storage == "main":
                            self.close_attempt(db, storage, other, "revoked",
                                               {"reason": "campaign preflight failed"}, retry=True)
                else:
                    self.disable(db, device, "device preflight failed")
            if status != "passed":
                return {"accepted": True, "status": status}
            db.execute(f"UPDATE {schema}.trials SET status='passed', metrics=? WHERE id=?",
                       (encode(result["metrics"]), row["trial"]))
            if qualification:
                return {"accepted": True, "status": status}
            current = db.execute("SELECT score FROM best_events ORDER BY id DESC LIMIT 1").fetchone()
            value = score(self.campaign, result["metrics"])
            if row["phase"] == "verify" and (current is None or value < current[0]):
                db.execute("INSERT INTO best_events(attempt,score,recorded) VALUES (?,?,?)",
                           (lease, value, self.clock()))
            # An older in-flight run assigned before an OOM does not demonstrate recovery.
            db.execute(f"""UPDATE {self.registry}.devices SET slots=slots+1
                          WHERE id=? AND slots<slot_limit AND ?<=slots""", (device, row["slots"]))
            return {"accepted": True, "status": status}

    def read_trials(self, db, include_qualifications=True, schema="main"):
        rows = db.execute(f"""SELECT t.*,r.source AS retry_of FROM {schema}.trials t
                             LEFT JOIN {schema}.trial_repeats r ON r.trial=t.id
                             WHERE (? OR t.phase<>'qualify') ORDER BY t.id""",
                          (include_qualifications,)).fetchall()
        return [dict(row, id=self.trial_id(schema, row["id"]), params=json.loads(row["params"]),
                     metrics=json.loads(row["metrics"] or "{}")) for row in rows]

    def snapshot(self):
        with self.transaction() as db:
            self.expire(db)
            registry = self.registry
            devices = [dict(row, health=json.loads(row["health"] or "{}")) for row in db.execute(
                f"""SELECT d.id,d.name,d.enabled,d.seen,d.health,d.slots,d.slot_limit,
                          r.device IS NOT NULL AS reconnect_pending,
                          COALESCE(local.enabled=0,0) AS campaign_blocked
                   FROM {registry}.devices d LEFT JOIN {registry}.reconnect_requests r ON r.device=d.id
                   LEFT JOIN main.devices local ON d.id=local.id
                   ORDER BY d.name""")]
            if self.workers_path:
                devices.extend(dict(row, enabled=False, seen=None, health={}, reconnect_pending=False)
                               for row in db.execute("""SELECT id,name,slots FROM main.devices WHERE id NOT IN
                                                       (SELECT id FROM workers.devices) ORDER BY name"""))
            if self.campaign.get("qualification"):
                for device in devices:
                    row = self.latest_qualification(db, device["id"])
                    device["qualification"] = ({"status": row["status"],
                                                "trial": self.trial_id(registry, row["id"]),
                                                "result": json.loads(row["result"] or "{}")}
                                               if row else {"status": "untested"})
            attempts = []
            trials = []
            now = self.clock()
            for schema in dict.fromkeys(("main", registry)):
                trials.extend(self.read_trials(db, schema=schema))
                attempts.extend(dict(row, trial=self.trial_id(schema, row["trial"]),
                                     status=self.display_status(row, row["trial_phase"], now))
                                for row in db.execute(f"""SELECT a.*,t.phase AS trial_phase
                                                          FROM {schema}.attempts a
                                                          JOIN {schema}.trials t ON t.id=a.trial"""))
            attempts.sort(key=lambda row: row["started"], reverse=True)
            best = db.execute("SELECT * FROM main.best_events ORDER BY id DESC LIMIT 1").fetchone()
            return trials, devices, attempts, dict(best) if best else None

    def evidence(self, lease, kind, file, tail_bytes=None):
        with self.connect() as db:
            schema = self.attempt_schema(db, lease)
            start = 0
            if tail_bytes is not None and kind == "log":
                size = db.execute(f"SELECT log_bytes FROM {schema}.attempts WHERE id=?", (lease,)).fetchone()
                start = max(0, (size[0] if size else 0) - tail_bytes)
            for offset, data in db.execute(f"""SELECT offset,data FROM {schema}.chunks WHERE attempt=? AND
                                     kind=? AND offset+length(data)>? ORDER BY offset""", (lease, kind, start)):
                file.write(data[max(0, start - offset):])

    def event_rows(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM best_events ORDER BY id")]

    def attempt_events(self, lease):
        with self.connect() as db:
            schema = self.attempt_schema(db, lease)
            return [dict(row) for row in db.execute(
                f"SELECT at,message FROM {schema}.events WHERE attempt=? ORDER BY id", (lease,))]

    def outcome(self, lease):
        with self.connect() as db:
            schema = self.attempt_schema(db, lease)
            row = db.execute(f"""SELECT a.*, t.phase,t.params,t.metrics,q.baseline FROM {schema}.attempts a
                           JOIN {schema}.trials t ON t.id=a.trial
                           LEFT JOIN {schema}.qualifications q ON q.trial=t.id WHERE a.id=?""", (lease,)).fetchone()
            if not row:
                raise ValueError("Unknown attempt")
            return dict(row, trial=self.trial_id(schema, row["trial"]),
                        status=self.display_status(row, row["phase"], self.clock()),
                        params=json.loads(row["params"]), metrics=json.loads(row["metrics"] or "{}"),
                        result=json.loads(row["result"] or "{}"))
