import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from join import make_code, read_code, save_code
from rendezvous import Discovery, Publisher, load_settings


SERVICE = "https://discovery.example.workers.dev"
FIRST = "https://first.trycloudflare.com"
SECOND = "https://second.trycloudflare.com"


class DiscoveryTests(unittest.TestCase):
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
