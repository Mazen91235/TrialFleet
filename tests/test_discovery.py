import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from join import make_code, read_code, save_code
from rendezvous import Discovery, Publisher, load_settings
from search import load_campaign
from store import Store


SERVICE = "https://discovery.example.workers.dev"
FIRST = "https://first.trycloudflare.com"
SECOND = "https://second.trycloudflare.com"


class DiscoveryTests(unittest.TestCase):
    def test_switching_campaigns_keeps_existing_internet_join_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            campaign = load_campaign(Path(__file__).resolve().parents[1] / "campaigns/mock.json")
            registry = root / "workers.sqlite"
            original = Store(root / "original.sqlite", campaign, workers_path=registry)
            legacy = Publisher(SERVICE, Path(str(original.path) + ".discovery.key"))
            old_join = Discovery(legacy.settings)
            records = {}

            def relay(_service, key, record=None):
                if record:
                    records[key] = record
                return records[key]

            with patch("rendezvous.fetch", side_effect=relay):
                first = Publisher(SERVICE, *original.discovery_key_paths())
                first.publish(FIRST)
                worker = Discovery(first.settings)
                later = Store(root / "later.sqlite", campaign, workers_path=registry)
                second = Publisher(SERVICE, *later.discovery_key_paths())
                second.publish(SECOND)
                self.assertEqual(second.settings, first.settings)
                self.assertEqual(worker.lookup(), SECOND)
                self.assertEqual(old_join.lookup(), SECOND)

    def test_worker_keeps_one_join_code_across_restarts_and_rejects_bad_addresses(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            key = root / "coordinator.key"
            records = []

            def relay(_service, _key, record=None):
                if record:
                    records.append(record)
                return records[-1]

            with patch("rendezvous.fetch", side_effect=relay), patch("rendezvous.now_ms") as clock:
                clock.return_value = 1_000_000
                publisher = Publisher(SERVICE, key)
                publisher.publish(FIRST)
                code = make_code(FIRST, "device.secret", discovery=publisher.settings)
                credential, _ = save_code(read_code(code), root)
                cache = root / "cached.json"
                worker = Discovery(load_settings(credential), cache)
                self.assertEqual(worker.lookup(), FIRST)

                clock.return_value += 2000
                publisher = Publisher(SERVICE, key)
                publisher.publish(SECOND)
                self.assertEqual(worker.lookup(), SECOND)
                restarted = Discovery(load_settings(credential), cache)
                self.assertEqual(restarted.lookup(), SECOND)
                with self.assertRaisesRegex(ValueError, "replayed"):
                    restarted.accept(records[0])
                with self.assertRaisesRegex(ValueError, "signature"):
                    restarted.accept(dict(records[-1], endpoint=FIRST))
                clock.return_value += 300_001
                with self.assertRaisesRegex(ValueError, "Expired"):
                    worker.lookup()
                credential.write_text("different.secret")
                self.assertIsNone(load_settings(credential))
