import hashlib
import io
import json
import runpy
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from join import make_code, read_code, save_code
from protocol import Client, server
from records import export, journal
from search import frontier, load_campaign, propose
from store import Store, WAITING_FOR_WORKER
from worker import Worker, write

ROOT = Path(__file__).resolve().parents[1]
HEALTH = {"adapters": ["mock"], "limit": 2, "threads": 4,
          "memory_free_mb": 512, "disk_free_mb": 512}


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.campaign = load_campaign(ROOT / "campaigns/mock.json")
        self.campaign.update(screen=False)
        self.now = 1000
        self.store = Store(self.root / "test.sqlite", self.campaign, lambda: self.now, lease_seconds=20)
        self.first, self.key = self.store.enroll("first")
        self.second, _ = self.store.enroll("second")
        self.store.setting("paused", False)

    def offer(self, worker=None, leases=(), health=HEALTH):
        return self.store.poll(worker or self.first, health, list(leases))["offer"]

    def result(self, offer, worker=None, value=3):
        device, lease = worker or self.first, offer["lease"]
        data = b"artifact evidence " + lease.encode()
        self.store.upload(device, lease, "artifact", 0, data)
        return {"status": "passed", "validated": True, "metrics": {"cost": value, "latency": value},
                "artifact_sha": hashlib.sha256(data).hexdigest()}

    def test_pause_budget_and_concurrent_polls(self):
        self.store.setting("paused", True)
        self.assertIsNone(self.offer())
        self.assertTrue(self.store.authenticate(self.first, self.key))
        self.assertFalse(self.store.authenticate(self.first, "bad-token"))
        self.store.setting("paused", False)
        with ThreadPoolExecutor(2) as executor:
            results = list(executor.map(self.offer, [self.first, self.second]))
        self.assertNotEqual(results[0]["params"], results[1]["params"])
        self.assertIsNotNone(self.offer(leases=[results[0]["lease"]]))
        self.assertIsNone(self.offer())
        self.assertIsNone(self.offer(health={**HEALTH, "memory_free_mb": 0}))

    def test_repeat_keeps_failed_and_best_evidence_with_a_new_attempt(self):
        self.campaign["budget"] = 1
        failed = self.offer()
        old_log = b"ModuleNotFoundError: fixture"
        self.store.upload(self.first, failed["lease"], "log", 0, old_log)
        self.store.finish(self.first, failed["lease"], {"status": "failed", "reason": "bad evaluator"})
        copy = self.store.manage_trial(failed["id"], "repeat")
        with self.assertRaisesRegex(ValueError, "already queued"):
            self.store.manage_trial(failed["id"], "repeat")
        retry = self.offer(self.second)
        self.assertEqual((retry["id"], retry["params"]), (copy, failed["params"]))
        self.assertNotEqual(retry["lease"], failed["lease"])
        self.assertEqual(self.store.outcome(retry["lease"])["log_bytes"], 0)
        original = io.BytesIO()
        self.store.evidence(failed["lease"], "log", original)
        self.assertEqual(original.getvalue(), old_log)
        self.store.finish(self.second, retry["lease"], self.result(retry, self.second))
        self.assertEqual(self.store.outcome(failed["lease"])["status"], "failed")
        passing_copy = self.store.manage_trial(copy, "repeat")
        self.store.manage_trial(passing_copy, "cancel")
        self.assertEqual(self.store.snapshot()[3]["attempt"], retry["lease"])
        self.assertIsNone(self.offer())

    def test_operator_interrupt_and_skip_survive_late_report_and_restart(self):
        self.campaign["budget"] = 2
        self.store = Store(self.root / "managed.sqlite", self.campaign, lambda: self.now)
        self.first, _ = self.store.enroll("first")
        self.store.setting("paused", False)
        seeds = self.campaign["seeds"]
        skipped = self.store.cancel_seed(1)
        active = self.offer()
        self.assertEqual(active["params"], seeds[0])
        self.store.manage_trial(active["id"], "interrupt")
        next_poll = self.store.poll(self.first, HEALTH, [active["lease"]])
        self.assertEqual(next_poll["cancel"], [active["lease"]])
        late = self.store.finish(self.first, active["lease"], self.result(active))
        self.assertFalse(late["accepted"])
        self.assertTrue(late["evidence_received"])
        reopened = Store(self.store.path, self.campaign, lambda: self.now)
        trials, _, attempts, best = reopened.snapshot()
        self.assertEqual({t["id"]: t["status"] for t in trials},
                         {skipped: "cancelled", active["id"]: "interrupted"})
        self.assertEqual(attempts[0]["status"], "stopped")
        self.assertIsNone(best)

    def test_reconnecting_worker_claims_rerun_before_skip_confirmation(self):
        self.campaign["budget"] = 1
        self.store = Store(self.root / "reconnect.sqlite", self.campaign, lambda: self.now,
                           lease_seconds=20, hold_expired=True)
        self.first, _ = self.store.enroll("first")
        self.store.setting("paused", False)
        original = self.offer()
        self.now += 21
        self.store.manage_trial(original["id"], "interrupt")
        retry = self.store.manage_trial(original["id"], "repeat")
        self.assertIn((retry, "queued"), [(row["id"], row["status"]) for row in self.store.snapshot()[0]])

        poll = self.store.poll(self.first, HEALTH, [original["lease"]])
        self.assertEqual(poll["cancel"], [original["lease"]])
        self.assertIsNone(poll["offer"])
        assigned = self.offer()
        self.assertEqual(assigned["id"], retry)
        self.assertNotEqual(assigned["lease"], original["lease"])
        with self.assertRaisesRegex(ValueError, f"Trial {retry} was already assigned to first"):
            self.store.manage_trial(retry, "cancel")
        self.assertEqual(self.store.outcome(assigned["lease"])["status"], "running")

    def test_environment_does_not_consume_last_attempt(self):
        self.campaign["attempts"] = 1
        first = self.offer()
        self.store.finish(self.first, first["lease"], {"status": "environment", "reason": "missing dependency"})
        retry = self.offer(self.second)
        self.assertEqual(retry["id"], first["id"])
        self.store.finish(self.second, retry["lease"], self.result(retry, self.second))
        self.assertEqual(self.store.snapshot()[3]["attempt"], retry["lease"])

    def test_saved_reports_park_after_switch_and_resume_in_original_database(self):
        health = {**HEALTH, "limit": 1}
        original = Store(self.root / "original.sqlite", self.campaign, workers_path=self.root / "workers.sqlite")
        next_campaign = Store(self.root / "next.sqlite", self.campaign, workers_path=original.workers_path)
        device, token = original.enroll("worker")
        original.setting("paused", False)
        next_campaign.setting("paused", False)
        old = original.poll(device, health, [])["offer"]
        lease = old["lease"]
        root = self.root / "spool"
        folder = root / lease
        folder.mkdir(parents=True)
        payload = b"saved artifact"
        write(folder / "request.json", old)
        write(folder / "result.json", {"status": "passed", "validated": True, "metrics": {"cost": 3, "latency": 3},
                                      "artifact_sha": hashlib.sha256(payload).hexdigest()})
        (folder / "output.log").write_bytes(b"saved log")
        (folder / "artifact.tar.gz").write_bytes(payload)
        original.upload(device, lease, "artifact", 0, payload[:4])
        write(folder / "artifact-offset.json", 4)
        worker = Worker(None, root, {"mock": []})

        for store in (next_campaign, original):
            with server(store, port=0) as http:
                listener = threading.Thread(target=http.serve_forever)
                listener.start()
                try:
                    worker.client = Client(f"http://127.0.0.1:{http.server_port}", f"{device}.{token}")
                    pending = list(worker.pending_reports())
                    self.assertEqual(pending, [(folder / "result.json").resolve()])
                    reply = worker.client.call("poll", health=health, leases=[lease],
                                               pending_reports=[lease], saved_tests=[])
                    worker.resume_reports(reply, pending)
                    worker.report_ready()
                    if store is next_campaign:
                        self.assertEqual(reply["cancel"], [])
                        self.assertNotEqual(reply["offer"]["lease"], lease)
                        self.assertEqual(worker.parked_reports, {lease})
                        self.assertNotIn(lease, worker.reports)
                        self.assertFalse((folder / "ack.json").exists())
                        # Also recover receipts and closed markers written by previous Worker versions.
                        write(folder / "ack.json", {"accepted": False})
                        write(folder / "artifact-closed.json", True)
                    else:
                        self.assertEqual(reply["reportable"], [lease])
                        self.assertIsNone(reply["offer"])
                        self.assertFalse(worker.parked_reports)
                        worker.reports[lease].join(timeout=8)
                        self.assertTrue(json.loads((folder / "ack.json").read_bytes())["accepted"])
                        self.assertEqual(original.outcome(lease)["artifact_bytes"], len(payload))
                finally:
                    http.shutdown()
                    listener.join()

    def test_expiration_reassignment_and_late_evidence(self):
        old = self.offer()
        self.now += 21
        replacement = self.offer(self.second)
        self.assertEqual(old["id"], replacement["id"])
        self.assertNotEqual(old["lease"], replacement["lease"])
        self.assertFalse(self.store.finish(self.first, old["lease"], {"status": "passed"})["accepted"])
        self.assertEqual(self.store.upload(self.first, old["lease"], "log", 0, b"late")["offset"], 4)
        result = self.result(replacement, self.second)
        self.assertTrue(self.store.finish(self.second, replacement["lease"], result)["accepted"])
        late = self.result(old, value=1)
        self.assertEqual(self.store.finish(self.first, old["lease"], late),
                         {"accepted": False, "evidence_received": True, "status": "expired"})
        self.assertEqual(self.store.snapshot()[3]["attempt"], replacement["lease"])

    def test_expired_result_can_win_before_or_during_reassignment(self):
        for reassign in (False, True):
            with self.subTest(reassign=reassign):
                original = self.offer()
                lease = original["lease"]
                self.now += 21
                poll = self.store.poll(self.first, {**HEALTH, "limit": 1}, [lease])
                self.assertEqual(poll["cancel"], [])
                self.assertIsNone(poll["offer"])
                self.assertEqual(self.store.outcome(lease)["status"], "expired")
                if reassign:
                    replacement = self.offer(self.second)
                    self.assertEqual(replacement["id"], original["id"])
                result = self.result(original, value=3 if not reassign else 2)
                self.assertEqual(self.store.finish(self.first, lease, result), {"accepted": True, "status": "passed"})
                self.assertEqual(self.store.finish(self.first, lease, result), {"accepted": True, "status": "passed"})
                self.assertEqual(self.store.snapshot()[3]["attempt"], lease)
                if reassign:
                    other_lease = replacement["lease"]
                    self.assertEqual(self.store.poll(self.second, HEALTH, [other_lease])["cancel"], [other_lease])
                    losing = self.result(replacement, self.second, value=1)
                    self.assertEqual(self.store.finish(self.second, other_lease, losing),
                                     {"accepted": False, "evidence_received": True, "status": "superseded"})
                    self.assertEqual(self.store.snapshot()[3]["attempt"], lease)

    def test_free_slot_skips_an_expired_trial_still_running_on_that_worker(self):
        original = self.offer()
        self.now += 21
        next_trial = self.offer(leases=[original["lease"]])
        self.assertIsNotNone(next_trial)
        self.assertNotEqual(next_trial["id"], original["id"])
        self.assertEqual(self.offer(self.second)["id"], original["id"])

    def test_concurrent_results_for_one_trial_have_one_winner(self):
        original = self.offer()
        self.now += 21
        replacement = self.offer(self.second)
        first_result, second_result = self.result(original), self.result(replacement, self.second)
        with ThreadPoolExecutor(2) as executor:
            first = executor.submit(self.store.finish, self.first, original["lease"], first_result)
            second = executor.submit(self.store.finish, self.second, replacement["lease"], second_result)
            replies = [first.result(), second.result()]
        self.assertCountEqual([reply["accepted"] for reply in replies], [True, False])
        self.assertTrue(next(reply for reply in replies if not reply["accepted"])["evidence_received"])
        winner = original if replies[0]["accepted"] else replacement
        self.assertEqual(self.store.snapshot()[3]["attempt"], winner["lease"])
        self.assertEqual(len(self.store.event_rows()), 1)

    def test_internet_recovery_reserves_work_and_accepts_saved_result_after_restart(self):
        path = self.root / "recovery.sqlite"
        self.store = Store(path, self.campaign, lambda: self.now, lease_seconds=20, hold_expired=True)
        self.first, _ = self.store.enroll("offline worker")
        self.second, _ = self.store.enroll("available worker")
        self.store.setting("paused", False)
        original = self.offer()
        lease = original["lease"]
        self.now += 600
        self.store = Store(path, self.campaign, lambda: self.now, lease_seconds=20)
        other = self.offer(self.second)
        self.assertNotEqual(other["id"], original["id"])
        self.assertEqual(self.store.outcome(lease)["status"], WAITING_FOR_WORKER)
        self.assertEqual(next(row for row in self.store.snapshot()[2] if row["id"] == lease)["status"],
                         WAITING_FOR_WORKER)
        poll = self.store.poll(self.first, HEALTH, [lease], saved_tests=[])
        self.assertEqual(poll["cancel"], [])
        with self.assertRaisesRegex(ValueError, "no longer awaiting"):
            self.store.requeue_held(lease)
        self.now += 21
        result = self.result(original)
        self.assertEqual(self.store.finish(self.first, lease, result), {"accepted": True, "status": "passed"})
        self.assertEqual(self.store.finish(self.first, lease, result), {"accepted": True, "status": "passed"})
        self.assertEqual([row["id"] for row in self.store.snapshot()[2] if row["trial"] == original["id"]], [lease])
        self.assertEqual(len(self.store.event_rows()), 1)

    def test_internet_recovery_restores_previously_expired_trial_and_allows_explicit_retry(self):
        original = self.offer()
        lease = original["lease"]
        self.now += 21
        self.assertEqual(self.store.snapshot()[2][0]["status"], "expired")
        self.store = Store(self.store.path, self.campaign, lambda: self.now, lease_seconds=20, hold_expired=True)
        self.assertEqual(self.store.outcome(lease)["status"], WAITING_FOR_WORKER)
        self.assertEqual(self.store.requeue_held(lease), "queued")
        self.store = Store(self.store.path, self.campaign, lambda: self.now, lease_seconds=20, hold_expired=True)
        replacement = self.offer(self.second)
        self.assertEqual(replacement["id"], original["id"])
        self.assertNotEqual(replacement["lease"], lease)
        self.assertEqual(self.store.finish(self.first, lease, self.result(original)),
                         {"accepted": True, "status": "passed"})
        self.assertEqual(self.store.poll(self.second, HEALTH, [replacement["lease"]])["cancel"], [replacement["lease"]])

    def test_renewal_remove_paused_restart_and_checkpoint(self):
        offer = self.offer()
        lease = offer["lease"]
        self.assertEqual(self.store.upload(self.first, lease, "log", 3, b"abc")["offset"], 0)
        self.assertEqual(self.store.upload(self.first, lease, "log", 0, b"one")["offset"], 3)
        self.now += 17
        self.offer(leases=[lease])
        reopened = Store(self.store.path, self.campaign, lambda: self.now, lease_seconds=20)
        self.now += 6
        self.assertEqual(reopened.snapshot()[2][0]["status"], "running")
        self.assertEqual(reopened.upload(self.first, lease, "log", 0, b"one")["offset"], 3)
        self.assertEqual(reopened.upload(self.first, lease, "log", 3, b"two")["offset"], 6)
        stream = io.BytesIO()
        reopened.evidence(lease, "log", stream, tail_bytes=4)
        self.assertEqual(stream.getvalue(), b"etwo")
        reopened.remove(self.first)
        self.assertFalse(reopened.authenticate(self.first, self.key))
        self.assertTrue(reopened.poll(self.first, HEALTH, [lease])["revoked"])
        self.assertFalse(reopened.finish(self.first, lease, {"status": "passed"})["accepted"])
        self.assertEqual(reopened.poll(self.second, HEALTH, [])["offer"]["id"], offer["id"])

    def test_verification_gate_idempotence_export_and_journal(self):
        first = self.offer()
        result = self.result(first)
        self.assertEqual(self.store.finish(self.first, first["lease"], result)["status"], "passed")
        self.assertEqual(self.store.finish(self.first, first["lease"], result)["status"], "passed")
        invalid = self.offer()
        result = self.result(invalid, value=1)
        result["artifact_sha"] = "wrong"
        self.assertEqual(self.store.finish(self.first, invalid["lease"], result)["status"], "failed")
        self.assertEqual(len(self.store.event_rows()), 1)
        directory = export(self.store, first["lease"], self.root)
        self.assertTrue((directory / "artifact.tar.gz").read_bytes().startswith(b"artifact evidence"))
        self.assertEqual(json.loads((directory / "manifest.json").read_text())["attempt"], first["lease"])
        if shutil.which("git"):
            self.store.setting("journal", True)
            journal(self.store)
            commit = self.store.event_rows()[0]["committed"]
            self.assertEqual(len(commit), 40)
            with self.store.transaction() as db:
                db.execute("UPDATE best_events SET committed=NULL")
            journal(self.store)
            self.assertEqual(self.store.event_rows()[0]["committed"], commit)

    def test_resources_oom_retries_with_fewer_threads_and_slots_recover(self):
        first = self.offer()
        second = self.offer(leases=[first["lease"]])
        self.assertIsNotNone(second)
        self.assertEqual(first["threads"], 4)
        self.assertIsNone(self.offer(leases=[first["lease"], second["lease"]]))
        self.store.finish(self.first, first["lease"], {"status": "oom"})
        self.assertIsNone(self.offer(leases=[second["lease"]]))
        self.store.finish(self.first, second["lease"], self.result(second))
        self.store = Store(self.store.path, self.campaign, lambda: self.now, lease_seconds=20)
        retry = self.offer()
        self.assertEqual(retry["id"], first["id"])
        self.assertEqual(retry["threads"], 2)
        self.assertIsNone(self.offer(leases=[retry["lease"]]))
        self.store.finish(self.first, retry["lease"], self.result(retry))
        machine = next(row for row in self.store.snapshot()[1] if row["id"] == self.first)
        self.assertEqual(machine["slots"], 2)
        first, second = self.offer(), self.offer()
        self.assertNotEqual(first["id"], second["id"])
        self.assertIsNone(self.offer())

    def test_existing_worker_starts_at_cap_and_tracks_limit_changes(self):
        with self.store.transaction() as db:
            db.execute("ALTER TABLE devices DROP COLUMN slot_limit")
        self.store = Store(self.store.path, self.campaign, lambda: self.now, lease_seconds=20)
        first = self.offer()
        second = self.offer(leases=[first["lease"]])
        self.assertIsNotNone(second)
        leases = [first["lease"], second["lease"]]
        self.assertIsNone(self.offer(leases=leases, health={**HEALTH, "limit": 1}))
        self.assertIsNotNone(self.offer(leases=leases, health={**HEALTH, "limit": 3}))

    def test_environment_failure_and_campaign_identity(self):
        offer = self.offer()
        self.store.finish(self.first, offer["lease"], {"status": "environment", "reason": "tool missing"})
        self.assertIsNone(self.offer())
        self.assertEqual(self.offer(self.second)["id"], offer["id"])
        with self.assertRaisesRegex(ValueError, "different campaign"):
            Store(self.store.path, dict(self.campaign, budget=2))

    def test_deadline_and_pareto(self):
        campaign = load_campaign(ROOT / "campaigns/mock.json")
        campaign.update(deadline_epoch=1025)
        self.assertIsNone(propose(campaign, [], 1000))
        row = {"params": {"x": 2, "y": 1}, "phase": "screen", "status": "passed",
               "metrics": {"cost": 1, "latency": 2}}
        self.assertEqual(propose(campaign, [row], 1000), (row["params"], "verify"))
        self.assertEqual(frontier([(1, 2), (2, 1), (2, 2)]), [0, 1])
        ppa_settings = runpy.run_path(str(ROOT / "examples/vlsi-ppa/evaluator.py"))["ppa_settings"]
        self.assertEqual(ppa_settings({"geometry": "compact"})["DIE_AREA"], [0, 0, 1170, 1316])
        with self.assertRaises(ValueError):
            ppa_settings({"VERILOG_FILES": "other.v"})

    def test_clock_probe_workers_qualify_individually_before_dispatch(self):
        self.campaign = load_campaign(ROOT / "campaigns/ppa-clock-probe.json")
        self.store = Store(self.root / "probe.sqlite", self.campaign, lambda: self.now, lease_seconds=20)
        self.first, self.key = self.store.enroll("first")
        self.second, _ = self.store.enroll("second")
        health = dict(HEALTH, adapters=["ppa"], memory_free_mb=16000, disk_free_mb=16000)
        self.store.setting("paused", False)
        self.assertIsNone(self.offer(health=health))
        self.store.setting("paused", True)
        self.store.queue_qualification(self.first)
        with self.assertRaisesRegex(ValueError, "already"):
            self.store.queue_qualification(self.first)
        self.store.queue_qualification(self.second)
        self.assertIsNone(self.offer(health=dict(health, threads=3)))
        one = self.offer(health=health)
        two = self.offer(self.second, health=health)
        for offer in (one, two):
            self.assertTrue(offer["qualification"])
            self.assertEqual((offer["params"], offer["threads"], offer["phase"]),
                             ({"CLOCK_PERIOD": 25}, 4, "verify"))
        self.assertNotEqual(one["id"], two["id"])
        spec = self.campaign["qualification"]
        correct = spec["exact_metrics"] | spec["relative_metrics"]
        first = dict(self.result(one), metrics=correct, **spec["result_fields"])
        period = correct["period_ns"]
        self.assertTrue(self.store.check_qualification(
            dict(first, metrics=dict(correct, period_ns=period * 1.0009)))["matched"])
        self.assertFalse(self.store.check_qualification(
            dict(first, metrics=dict(correct, period_ns=period * 1.0011)))["matched"])
        second = dict(self.result(two, self.second), metrics=dict(correct, cycles=20694),
                      **spec["result_fields"])
        self.assertFalse(self.store.finish(self.second, one["lease"], first)["accepted"])
        self.assertEqual(self.store.finish(self.first, one["lease"], first)["status"], "passed")
        self.assertEqual(self.store.finish(self.second, two["lease"], second)["status"], "failed")
        comparison = self.store.outcome(two["lease"])["result"]["comparison"]
        self.assertFalse(comparison["metrics"]["cycles"]["matched"])
        self.assertEqual(self.store.event_rows(), [])
        self.assertIsNone(self.offer(health=health))
        self.assertTrue((export(self.store, one["lease"], self.root) / "artifact.tar.gz").exists())
        self.store = Store(self.store.path, self.campaign, lambda: self.now, lease_seconds=20)
        self.store.setting("paused", False)
        self.assertIsNone(self.offer(self.second, health=health))
        self.store.request_reconnect(self.first)
        self.store.request_reconnect(self.first)
        self.now += 40
        self.store = Store(self.store.path, self.campaign, lambda: self.now, lease_seconds=20)
        self.assertTrue(self.store.reconnect_requested(self.first))
        self.assertFalse(self.store.reconnect_requested(self.second))
        newcomer, _ = self.store.enroll("replacement")
        self.assertIsNone(self.offer(newcomer, health=health))
        changed_health = dict(health, platform="after reboot", threads=3)
        for clock in (20, 18, 17):
            job = self.offer(health=changed_health)
            self.assertEqual(job["params"], {"CLOCK_PERIOD": clock})
            self.store.finish(self.first, job["lease"], {"status": "failed"})
        self.assertFalse(self.store.reconnect_requested(self.first))
        self.assertIsNone(self.offer(health=health))
        machines = {row["id"]: row["qualification"]["status"] for row in self.store.snapshot()[1]}
        self.assertEqual(machines, {self.first: "passed", self.second: "failed", newcomer: "untested"})
        self.store.queue_qualification(self.first)
        retest = self.offer(health=health)
        self.now += 21
        self.assertIsNone(self.offer(health=health))
        first["artifact_sha"] = hashlib.sha256(b"baseline").hexdigest()
        self.store.upload(self.first, retest["lease"], "artifact", 0, b"baseline")
        self.assertEqual(self.store.finish(self.first, retest["lease"], first)["status"], "passed")
        self.store.queue_qualification(self.second)
        retry = self.offer(self.second, health=health)
        self.store.finish(self.second, retry["lease"], {"status": "environment", "reason": "tool missing"})
        self.assertIsNone(self.offer(self.second, health=health))
        self.store.queue_qualification(self.second)
        self.assertIsNotNone(self.offer(self.second, health=health))

    def test_manual_verification_is_scoped_and_audited(self):
        campaign = load_campaign(ROOT / "campaigns/ppa-clock-probe.json")
        store = Store(self.root / "manual.sqlite", campaign, lambda: self.now)
        device, _ = store.enroll("fixture")
        store.queue_qualification(device)
        approval = store.verify_worker(device)
        self.assertEqual(store.verify_worker(device), approval)
        status = store.snapshot()[1][0]["qualification"]
        self.assertTrue(status["result"]["operator_verified"])
        self.assertEqual(status["status"], "passed")
        store.queue_qualification(device)
        self.assertEqual(store.snapshot()[1][0]["qualification"]["status"], "queued")

    def test_sync_replays_lost_offer_and_preserves_late_evidence(self):
        self.store.setting("paused", False)
        offer = self.store.poll(self.first, HEALTH, [], [])["offer"]
        lease = offer["lease"]
        self.assertEqual(self.store.poll(self.first, HEALTH, [], [])["offer"], offer)
        self.now += 21
        self.assertEqual(self.store.upload(self.first, lease, "log", 0, b"log")["offset"], 3)
        self.assertEqual(self.store.upload(self.first, lease, "log", 0, b"log")["offset"], 3)
        self.assertEqual(self.store.upload(self.first, lease, "artifact", 0, b"artifact")["offset"], 8)
        for _ in range(2):
            self.assertTrue(self.store.finish(self.first, lease, {"status": "passed"})["evidence_received"])
        self.assertEqual(self.store.outcome(lease)["status"], "expired")
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE message LIKE 'Late outcome:%'").fetchone()[0], 1)

    def test_clock_pool_prunes_only_faster_trials_after_setup_failure(self):
        campaign = load_campaign(ROOT / "campaigns/ppa-clock-probe.json")
        campaign.pop("qualification")
        store = Store(self.root / "prune.sqlite", campaign, lambda: self.now)
        first, _ = store.enroll("first")
        second, _ = store.enroll("second")
        health = dict(HEALTH, adapters=["ppa"], memory_free_mb=16000, disk_free_mb=16000)
        store.setting("paused", False)
        self.assertEqual([r["params"]["CLOCK_PERIOD"] for r in store.snapshot()[0]], [20, 18, 17])
        slow = store.poll(first, health, [])["offer"]
        fast = store.poll(second, health, [])["offer"]
        checks = dict.fromkeys(("magic_drc", "klayout_drc", "lvs", "antenna_nets", "xor", "route_drc"), 0)
        checks.update(setup_ws_tt=-1.2, hold_ws_tt=.1)
        failed = {"status": "failed", "reason": "Course signoff checks failed", "checks": checks}
        store.finish(first, slow["lease"], failed)
        self.assertEqual(store.outcome(fast["lease"])["status"], "pruned")
        self.assertEqual(store.poll(second, health, [fast["lease"]])["cancel"], [fast["lease"]])
        self.assertIsNone(store.poll(second, health, [])["offer"])

    def test_ordered_sweep_is_adapter_independent_and_preserves_existing_database(self):
        campaign = load_campaign(ROOT / "campaigns/ppa-clock-probe.json")
        sweep = campaign.pop("ordered_sweep")
        campaign.pop("qualification")
        campaign["adapter"] = "custom-fixture"
        db_path = self.root / "custom.sqlite"
        existing = Store(db_path, campaign)
        device, token = existing.enroll("custom")
        store = Store(db_path, campaign | {"ordered_sweep": sweep})
        self.assertTrue(store.authenticate(device, token))
        store.setting("paused", False)
        self.assertEqual([trial["params"]["CLOCK_PERIOD"] for trial in store.snapshot()[0]], [20, 18, 17])

    def test_poll_recovers_only_authenticated_workers_latest_saved_test(self):
        campaign = load_campaign(ROOT / "campaigns/ppa-clock-probe.json")
        store = Store(self.root / "reconnect-test.sqlite", campaign, lambda: self.now, lease_seconds=20)
        first, _ = store.enroll("first")
        second, _ = store.enroll("second")
        health = dict(HEALTH, adapters=["ppa"], memory_free_mb=16000, disk_free_mb=16000)
        store.queue_qualification(first)
        request = store.poll(first, health, [])["offer"]
        lease = request["lease"]
        self.now += 100
        self.assertEqual(store.poll(first, health, [lease])["qualification_lease"], lease)
        with store.transaction() as db:
            row = db.execute("SELECT * FROM attempts WHERE id=?", (lease,)).fetchone()
            store.close_attempt(db, "main", row, "expired", {"reason": "lease expired"})
        self.assertIsNone(store.poll(second, health, [], [lease])["qualification_lease"])
        reply = store.poll(first, health, [], [lease])
        self.assertFalse(reply["verified"])
        self.assertEqual(reply["qualification_lease"], lease)
        self.assertIsNone(reply["offer"])
        artifact = b"saved qualification"
        store.upload(first, lease, "artifact", 0, artifact)
        spec = campaign["qualification"]
        result = dict(status="passed", validated=True, metrics=spec["exact_metrics"] | spec["relative_metrics"],
                      artifact_sha=hashlib.sha256(artifact).hexdigest(), **spec["result_fields"])
        self.assertEqual(store.finish(first, lease, result)["status"], "passed")
        self.assertTrue(store.poll(first, health, [])["verified"])

    def test_legacy_workers_and_evidence_move_to_a_shared_registry(self):
        campaign = load_campaign(ROOT / "campaigns/ppa-clock-probe.json")
        spec = campaign["qualification"]
        health = dict(HEALTH, adapters=["ppa"], memory_free_mb=16000, disk_free_mb=16000)
        legacy = Store(self.root / "legacy.sqlite", campaign)
        device, token = legacy.enroll("existing worker")
        legacy.queue_qualification(device)
        baseline = legacy.poll(device, health, [])["offer"]
        lease = baseline["lease"]
        artifact = b"baseline artifact"
        legacy.upload(device, lease, "log", 0, b"qualification log")
        legacy.upload(device, lease, "artifact", 0, artifact)
        result = dict(status="passed", validated=True, metrics=spec["exact_metrics"] | spec["relative_metrics"],
                      artifact_sha=hashlib.sha256(artifact).hexdigest(), **spec["result_fields"])
        self.assertEqual(legacy.finish(device, lease, result)["status"], "passed")
        legacy.setting("paused", False)
        optimization = legacy.poll(device, health, [])["offer"]
        legacy.finish(device, optimization["lease"], {"status": "failed", "reason": "candidate failed"})

        with legacy.transaction() as db:
            db.execute("ALTER TABLE qualifications DROP COLUMN baseline")
            db.execute("DROP TABLE qualification_specs")
        registry = self.root / "workers.sqlite"
        migrated = Store(legacy.path, campaign, workers_path=registry)
        self.assertTrue(migrated.authenticate(device, token))
        self.assertEqual(migrated.outcome(optimization["lease"])["result"]["reason"], "candidate failed")
        self.assertEqual(migrated.outcome(lease)["trial"], "Q-1")
        with migrated.connect() as db:
            self.assertEqual(db.execute("SELECT secret FROM main.devices").fetchone()[0], "")
            self.assertEqual(db.execute("SELECT count(*) FROM main.qualifications").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM main.attempts").fetchone()[0], 1)
        migrated.request_reconnect(device)

        updated = dict(campaign, settings={"revision": "f" * 40})
        following = Store(self.root / "following.sqlite", updated, workers_path=registry)
        self.assertTrue(following.authenticate(device, token))
        self.assertTrue(following.reconnect_requested(device))
        self.assertEqual(following.snapshot()[1][0]["qualification"]["status"], "passed")
        destination = export(following, lease, self.root)
        self.assertEqual((destination / "artifact.tar.gz").read_bytes(), artifact)
        self.assertEqual((destination / "output.log").read_bytes(), b"qualification log")
        self.assertEqual(following.attempt_events(lease)[0]["message"], "passed")
        newcomer, newcomer_token = following.enroll("new worker")
        following.setting("paused", False)
        self.assertIsNone(following.poll(newcomer, health, [])["offer"])
        job = following.poll(device, health, [])["offer"]
        self.assertEqual(job["settings"], updated["settings"])
        self.assertEqual(job["params"], {"CLOCK_PERIOD": 20})
        self.assertFalse(following.reconnect_requested(device))
        self.assertEqual(migrated.outcome(optimization["lease"])["status"], "failed")
        self.assertTrue(migrated.authenticate(newcomer, newcomer_token))
        following.finish(device, job["lease"], {"status": "environment", "reason": "new RTL commit missing"})
        self.assertTrue(following.authenticate(device, token))
        self.assertIsNone(following.poll(device, health, [])["offer"])
        self.assertEqual(migrated.snapshot()[1][0]["qualification"]["status"], "passed")
        following.request_reconnect(device)
        self.assertEqual(following.poll(device, health, [])["offer"]["id"], job["id"])

    def test_running_qualification_keeps_its_baseline_when_switching_campaigns(self):
        first = load_campaign(ROOT / "campaigns/ppa-clock-probe.json")
        health = dict(HEALTH, adapters=["ppa"], memory_free_mb=16000, disk_free_mb=16000)
        registry = self.root / "workers.sqlite"
        a = Store(self.root / "a.sqlite", first, workers_path=registry)
        device, token = a.enroll("existing worker")
        a.queue_qualification(device)
        offer = a.poll(device, health, [])["offer"]
        lease = offer["lease"]
        spec = first["qualification"]
        changed = dict(first, qualification=dict(spec, exact_metrics={"cycles": 21000}))
        b = Store(self.root / "b.sqlite", changed, workers_path=registry)
        self.assertTrue(b.authenticate(device, token))
        self.assertIsNone(b.poll(device, health, [lease])["offer"])
        artifact = b"finished qualification"
        b.upload(device, lease, "artifact", 0, artifact)
        result = dict(status="passed", validated=True, metrics=spec["exact_metrics"] | spec["relative_metrics"],
                      artifact_sha=hashlib.sha256(artifact).hexdigest(), **spec["result_fields"])
        self.assertEqual(b.finish(device, lease, result)["status"], "passed")
        self.assertEqual(a.snapshot()[1][0]["qualification"]["status"], "passed")
        self.assertEqual(b.snapshot()[1][0]["qualification"]["status"], "untested")


    def test_delete_removed_worker_checks_linked_campaign_bests_and_purges_evidence(self):
        registry = self.root / "workers.sqlite"
        store = Store(self.root / "current.sqlite", self.campaign, workers_path=registry)
        previous = Store(self.root / "previous.sqlite", self.campaign, workers_path=registry)
        obsolete, obsolete_token = store.enroll("obsolete")
        champion, _ = store.enroll("champion")
        successor, _ = store.enroll("successor")
        previous.setting("paused", False)

        def finish(worker, result):
            lease = previous.poll(worker, HEALTH, [])["offer"]["lease"]
            previous.upload(worker, lease, "log", 0, b"run log")
            evidence = b"artifact"
            previous.upload(worker, lease, "artifact", 0, evidence)
            previous.finish(worker, lease, dict(result, artifact_sha=hashlib.sha256(evidence).hexdigest()))
            return lease

        failed = finish(obsolete, {"status": "environment", "reason": "machine missing dependencies"})

        def successful(value):
            return {"status": "passed", "validated": True, "metrics": {"cost": value, "latency": value}}

        best = finish(champion, successful(3))
        latest = finish(successor, successful(1))
        self.assertEqual(previous.snapshot()[3]["attempt"], latest)
        with self.assertRaisesRegex(ValueError, "removed device"):
            store.delete_device(successor)
        store.remove(champion)
        with self.assertRaisesRegex(ValueError, "best run"):
            store.delete_device(champion)
        self.assertIsNotNone(previous.outcome(best))

        store.remove(obsolete)
        store.delete_device(obsolete)
        self.assertFalse(store.authenticate(obsolete, obsolete_token, enabled=False))
        self.assertNotIn(obsolete, {row["id"] for row in previous.snapshot()[1]})
        with self.assertRaisesRegex(ValueError, "Unknown attempt"):
            previous.outcome(failed)
        self.assertEqual(previous.attempt_events(failed), [])
        evidence = io.BytesIO()
        previous.evidence(failed, "log", evidence)
        self.assertEqual(evidence.getvalue(), b"")
        self.assertIsNotNone(previous.outcome(best))
        self.assertIsNotNone(previous.outcome(latest))

    def test_delete_removed_worker_erases_qualification_and_refuses_missing_campaign(self):
        campaign = load_campaign(ROOT / "campaigns/ppa-clock-probe.json")
        registry = self.root / "workers.sqlite"
        closed = self.root / "closed.sqlite"
        Store(closed, campaign, workers_path=registry)
        store = Store(self.root / "current.sqlite", campaign, workers_path=registry)
        device, _ = store.enroll("obsolete")
        store.verify_worker(device)
        store.remove(device)
        moved = closed.rename(closed.with_suffix(".moved"))
        with self.assertRaisesRegex(ValueError, "Cannot open linked campaign"):
            store.delete_device(device)
        self.assertEqual(store.snapshot()[1][0]["qualification"]["status"], "passed")
        moved.rename(closed)
        store.delete_device(device)
        self.assertEqual((store.snapshot()[0], store.snapshot()[1]), ([], []))


class IntegrationTests(unittest.TestCase):
    def test_worker_finishes_during_outage_and_wins_after_reassignment(self):
        self.check_worker_finishes_during_outage(hold_expired=False)

    def test_internet_worker_finishes_during_outage_without_duplicate_assignment(self):
        self.check_worker_finishes_during_outage(hold_expired=True)

    def check_worker_finishes_during_outage(self, hold_expired):
        class OutageAfterOffer(Client):
            def __init__(self, *args):
                super().__init__(*args)
                self.offered = threading.Event()
                self.reconnected = threading.Event()
                self.lease = None

            def call(self, operation, **data):
                if self.offered.is_set() and not self.reconnected.is_set():
                    raise OSError("connection lost")
                reply = super().call(operation, **data)
                if operation == "poll" and reply["offer"]:
                    self.lease = reply["offer"]["lease"]
                    self.offered.set()
                return reply

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            root = Path(temp)
            campaign = load_campaign(ROOT / "campaigns/mock.json")
            campaign.update(budget=1, screen=False, settings={"delay": 0.8})
            now = 1000
            store = Store(root / "campaign.sqlite", campaign, clock=lambda: now, lease_seconds=.2,
                          hold_expired=hold_expired)
            first, token = store.enroll("first")
            second, _ = store.enroll("second")
            store.setting("paused", False)
            with server(store, port=0) as http:
                listener = threading.Thread(target=http.serve_forever, daemon=True)
                listener.start()
                client = OutageAfterOffer(f"http://127.0.0.1:{http.server_port}", f"{first}.{token}")
                command = {"mock": [sys.executable, str(ROOT / "evaluate.py"), "mock"]}
                worker = Worker(client, root / "worker", command, interval=.1, backoff=(.2,))
                runner = threading.Thread(target=worker.run, daemon=True)
                runner.start()
                try:
                    self.assertTrue(client.offered.wait(timeout=8))
                    now += 1
                    replacement = store.poll(second, HEALTH, [])["offer"]
                    if hold_expired:
                        self.assertIsNone(replacement)
                        self.assertEqual(store.outcome(client.lease)["status"], WAITING_FOR_WORKER)
                    else:
                        self.assertIsNotNone(replacement)
                    result = worker.root / client.lease / "result.json"
                    deadline = time.monotonic() + 8
                    while not result.exists() and time.monotonic() < deadline:
                        time.sleep(.05)
                    self.assertEqual(json.loads(result.read_text())["status"], "passed")
                    ack = result.with_name("ack.json")
                    self.assertFalse(ack.exists())
                    if hold_expired:
                        self.assertIsNone(store.poll(second, HEALTH, [])["offer"])
                    client.reconnected.set()
                    deadline = time.monotonic() + 8
                    while not ack.exists() and time.monotonic() < deadline:
                        time.sleep(.05)
                    self.assertTrue(json.loads(ack.read_text())["accepted"])
                    if replacement:
                        self.assertEqual(store.poll(second, HEALTH, [replacement["lease"]])["cancel"],
                                         [replacement["lease"]])
                    else:
                        self.assertEqual(len(store.snapshot()[2]), 1)
                    self.assertEqual(store.snapshot()[3]["attempt"], client.lease)
                finally:
                    worker.stop.set()
                    runner.join(timeout=5)
                    http.shutdown()
                    listener.join(timeout=3)

    def test_reconfigured_worker_replays_queued_evidence_at_new_address(self):
        campaign = load_campaign(ROOT / "campaigns/mock.json")
        campaign["qualification"] = {"params": {}, "require_artifact": False}
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            root = Path(temp)
            registry = root / "workers.sqlite"
            store = Store(root / "campaign.sqlite", campaign, workers_path=registry)
            device, token = store.enroll("returning worker")
            old_credential = f"{device}.{token}"
            store.verify_worker(device)
            store.setting("paused", False)
            health = dict(HEALTH, cpus=4, memory_free_mb=4096, disk_free_mb=4096)
            request = store.poll(device, health, [])["offer"]
            lease = request["lease"]
            folder = root / "spool" / lease
            folder.mkdir(parents=True)
            (folder / "output.log").write_bytes(b"complete log")
            write(folder / "request.json", request)
            write(folder / "log-offset.json", 8)
            write(folder / "result.json", {"status": "failed", "reason": "test evidence"})
            store.upload(device, lease, "log", 0, b"complete")
            credential, _ = save_code(read_code(make_code("http://127.0.0.1:9", old_credential)),
                                      root / "connection")

            with server(store, port=0) as api:
                listener = threading.Thread(target=api.serve_forever, daemon=True)
                listener.start()
                try:
                    endpoint = f"http://127.0.0.1:{api.server_port}"
                    new = read_code(make_code(endpoint, f"{device}.{store.reconfigure_device(device)}"))
                    self.assertEqual(new["device"], device)
                    new_file, _ = save_code(new, credential.parent)
                    self.assertEqual(credential, new_file)
                    old = Client(endpoint, old_credential)
                    with self.assertRaises(urllib.error.HTTPError) as rejected:
                        old.call("poll", health=health, leases=[lease])
                    self.assertEqual(rejected.exception.code, 401)
                    client = Client(new["endpoint"], new_file.read_text().strip())
                    reply = client.call("poll", health=health, leases=[lease])
                    self.assertTrue(reply["verified"])
                    self.assertNotIn(lease, reply["cancel"])
                    Worker(client, folder.parent, {"mock": []}).report(folder)
                    self.assertTrue(json.loads((folder / "ack.json").read_text())["accepted"])
                    evidence = io.BytesIO()
                    store.evidence(lease, "log", evidence)
                    self.assertEqual(evidence.getvalue(), b"complete log")
                finally:
                    api.shutdown()
                    listener.join(timeout=3)

    def test_reconnect_button_request_interrupts_backoff_for_only_the_selected_worker(self):
        class InitiallyOffline(Client):
            def __init__(self, *args):
                super().__init__(*args)
                self.checked = threading.Event()
                self.polls = 0

            def call(self, operation, **data):
                if operation == "poll":
                    self.polls += 1
                    if self.polls == 1:
                        raise OSError("initial outage")
                result = super().call(operation, **data)
                if operation == "reconnect":
                    self.checked.set()
                return result

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            root = Path(temp)
            store = Store(root / "campaign.sqlite", load_campaign(ROOT / "campaigns/mock.json"))
            device, token = store.enroll("returning worker")
            other, other_token = store.enroll("different worker")
            with server(store, port=0) as api:
                listener = threading.Thread(target=api.serve_forever, daemon=True)
                listener.start()
                origin = f"http://127.0.0.1:{api.server_port}"
                client = InitiallyOffline(origin, f"{device}.{token}")
                worker = Worker(client, root / "worker", {"mock": []}, interval=.12, backoff=(60,))
                runner = threading.Thread(target=worker.run, daemon=True)
                runner.start()
                try:
                    self.assertTrue(client.checked.wait(timeout=6))
                    self.assertEqual(client.polls, 1)
                    self.assertIsNone(next(row for row in store.snapshot()[1] if row["id"] == device)["seen"])
                    store.request_reconnect(device)
                    self.assertFalse(Client(origin, f"{other}.{other_token}").call("reconnect")["retry"])
                    with self.assertRaises(urllib.error.HTTPError) as rejected:
                        Client(origin, f"{device}.invalid").call("reconnect")
                    self.assertEqual(rejected.exception.code, 401)
                    until = time.monotonic() + 6
                    while time.monotonic() < until:
                        returning = next(row for row in store.snapshot()[1] if row["id"] == device)
                        if returning["seen"] is not None:
                            break
                        time.sleep(.05)
                    self.assertIsNotNone(returning["seen"])
                    self.assertGreaterEqual(client.polls, 2)
                    self.assertFalse(returning["reconnect_pending"])
                    self.assertEqual(store.snapshot()[0], [])
                finally:
                    worker.stop.set()
                    runner.join(timeout=5)
                    api.shutdown()
                    listener.join(timeout=3)

    def test_mock_worker_runs_qualification_over_http_while_dispatch_paused(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            root = Path(temp)
            config = load_campaign(ROOT / "campaigns/mock.json")
            config.update(screen=False, budget=1, qualification={
                "params": {"x": 2, "y": 1}, "settings": {}, "threads": 1,
                "exact_metrics": {"cost": 1}, "relative_metrics": {"latency": 2},
                "tolerance": .001,
            })
            store = Store(root / "campaign.sqlite", config, workers_path=root / "workers.sqlite")
            device, key = store.enroll("mock worker")
            store.queue_qualification(device)
            with server(store, port=0) as http:
                thread = threading.Thread(target=http.serve_forever, daemon=True)
                thread.start()
                worker = Worker(Client(f"http://127.0.0.1:{http.server_port}", f"{device}.{key}"),
                                root / "worker", {"mock": [sys.executable, str(ROOT / "evaluate.py"), "mock"]},
                                interval=.15, backoff=(.2,))
                runner = threading.Thread(target=worker.run, daemon=True)
                runner.start()
                try:
                    until = time.monotonic() + 8
                    while time.monotonic() < until:
                        trials = store.snapshot()[0]
                        if trials[0]["status"] == "passed":
                            break
                        time.sleep(.1)
                    self.assertEqual([(t["phase"], t["status"]) for t in trials], [("qualify", "passed")])
                    store.setting("paused", False)
                    until = time.monotonic() + 8
                    while time.monotonic() < until:
                        trials = store.snapshot()[0]
                        if len(trials) == 2 and all(trial["status"] == "passed" for trial in trials):
                            break
                        time.sleep(.1)
                    self.assertCountEqual([(t["phase"], t["status"]) for t in trials],
                                          [("qualify", "passed"), ("verify", "passed")])
                finally:
                    worker.stop.set()
                    runner.join(timeout=5)
                    http.shutdown()
                    thread.join(timeout=3)

    def test_worker_restart_reaps_process_and_preserves_attempt(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            root = Path(temp)
            command = {"mock": [sys.executable, str(ROOT / "evaluate.py"), "mock"]}
            old = Worker(None, root, command)
            request = {"adapter": "mock", "lease": "test-recovery", "timeout": 30, "phase": "verify",
                       "params": {"x": 1, "y": 1}, "settings": {"delay": 15}}
            old.launch(request)
            process, _, _ = old.jobs["test-recovery"]
            try:
                time.sleep(.25)
                new = Worker(None, root, command)
                new.recover()
                process.wait(timeout=8)
                outcome = json.loads((root / "test-recovery" / "result.json").read_text())
                self.assertEqual(outcome["status"], "interrupted")
                self.assertTrue((root / "test-recovery" / "output.log").exists())
            finally:
                if process.poll() is None:
                    old.interrupt("test-recovery", "interrupted", "test cleanup")

    @unittest.skipUnless(shutil.which("openssl"), "OpenSSL is required for a throwaway TLS test certificate")
    def test_tls_enrollment_and_certificate_validation(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            root = Path(temp)
            key, cert = root / "key.pem", root / "cert.pem"
            conf = root / "openssl.cnf"
            conf.write_text("[req]\nprompt=no\ndistinguished_name=dn\nx509_extensions=ext\n"
                            "[dn]\nCN=localhost\n[ext]\nsubjectAltName=IP:127.0.0.1\n")
            generated = subprocess.run(
                ["openssl", "req", "-x509", "-nodes", "-newkey", "rsa:2048", "-days", "1",
                 "-config", conf.as_posix(), "-keyout", key.as_posix(), "-out", cert.as_posix()],
                capture_output=True, text=True)
            self.assertEqual(generated.returncode, 0, generated.stderr)
            store = Store(root / "test.sqlite", load_campaign(ROOT / "campaigns/mock.json"))
            device, token = store.enroll("secure worker")
            with server(store, port=0, cert=cert, key=key) as http:
                thread = threading.Thread(target=http.serve_forever, daemon=True)
                thread.start()
                origin = f"https://127.0.0.1:{http.server_port}"
                try:
                    with self.assertRaises(urllib.error.URLError):
                        Client(origin, f"{device}.{token}").call("poll", health=HEALTH, leases=[])
                    result = Client(origin, f"{device}.{token}", ca=cert).call("poll", health=HEALTH, leases=[])
                    self.assertFalse(result.get("revoked"))
                    self.assertIsNone(result["offer"])
                finally:
                    http.shutdown()
                    thread.join()

    def test_two_worker_subprocesses_coordinator_restarts_and_exports(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            root = Path(temp)
            config = load_campaign(ROOT / "campaigns/mock.json")
            config.update(screen=False, budget=8, settings={"delay": 0.38}, seconds=10, verify_seconds=10)
            config["seeds"].insert(0, {"x": 2, "y": 1})
            registry = root / "workers.sqlite"
            store = Store(root / "campaign.sqlite", config, lease_seconds=4, workers_path=registry)
            store.setting("paused", False)
            daemon = server(store, port=0)
            port = daemon.server_port

            def serve(http):
                thread = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
                thread.start()
                return thread

            thread = serve(daemon)
            workers = []
            try:
                for index in range(2):
                    device, key = store.enroll(f"worker {index}")
                    worker = Worker(Client(f"http://127.0.0.1:{port}", f"{device}.{key}"),
                                    root / f"worker-{index}",
                                    {"mock": [sys.executable, str(ROOT / "evaluate.py"), "mock"]},
                                    interval=.12, backoff=(.2, .35))
                    runner = threading.Thread(target=worker.run, daemon=True)
                    runner.start()
                    workers.append((worker, runner))
                until = time.monotonic() + 12
                while time.monotonic() < until and len(store.snapshot()[2]) < 2:
                    time.sleep(.04)
                self.assertGreaterEqual(len(store.snapshot()[2]), 2)
                daemon.shutdown()
                daemon.server_close()
                thread.join()
                time.sleep(.25)
                reopened = Store(store.path, config, lease_seconds=4, workers_path=registry)
                daemon = server(reopened, port=port)
                thread = serve(daemon)
                until = time.monotonic() + 22
                while time.monotonic() < until:
                    outcome = reopened.snapshot()
                    if sum(row["status"] == "passed" for row in outcome[0]) == config["budget"]:
                        break
                    time.sleep(.1)
                trials, _, attempts, top = reopened.snapshot()
                self.assertEqual([row["status"] for row in trials], ["passed"] * config["budget"], attempts)
                self.assertEqual(len({row["device"] for row in attempts}), 2)
                best = reopened.outcome(top["attempt"])
                self.assertEqual(best["metrics"], {"cost": 1, "latency": 2})
                self.assertTrue((export(reopened, top["attempt"], root) / "artifact.tar.gz").exists())
                log = io.BytesIO()
                reopened.evidence(top["attempt"], "log", log)
                self.assertIn(b"Evaluated", log.getvalue())
            finally:
                for worker, runner in workers:
                    worker.stop.set()
                    runner.join(timeout=12)
                daemon.shutdown()
                daemon.server_close()
                thread.join(timeout=3)

    def test_plain_public_bind_and_insecure_remote_credentials_are_rejected(self):
        with self.assertRaises(ValueError):
            server(None, "0.0.0.0", 0)
        with self.assertRaises(ValueError):
            Client("http://example.com", "a.b")


if __name__ == "__main__":
    unittest.main()
