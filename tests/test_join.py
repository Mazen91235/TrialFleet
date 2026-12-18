import sys
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from join import ensure_certificate, make_code, read_code, save_code, self_signed_pem, worker_endpoint  # noqa: E402
from protocol import Client, server, tunnel_addresses  # noqa: E402
from search import load_campaign  # noqa: E402
from store import Store  # noqa: E402

HEALTH = {"cpus": 4, "memory_free_mb": 4096, "disk_free_mb": 4096, "gpus": []}


class JoinCodeTests(unittest.TestCase):
    def test_cloudflare_dns_tries_an_independent_resolver_when_the_first_fails(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = (
            b'{"Answer":[{"type":1,"data":"104.16.230.132"},{"type":1,"data":"127.0.0.1"}]}')
        with patch("protocol.urllib.request.build_opener") as opener:
            request = opener.return_value.open
            request.side_effect = [urllib.error.URLError("connection failed"), response]
            self.assertEqual(tunnel_addresses("dns-retry-fixture.trycloudflare.com", 0), ["104.16.230.132"])
            self.assertTrue(request.call_args_list[1].args[0].full_url.startswith("https://dns.google/resolve?"))

    def test_round_trip_and_damage_is_explained(self):
        code = make_code("https://192.168.1.5:8765/", "abc.secret", "-----BEGIN CERTIFICATE-----\nx\n")
        record = read_code("  " + code[:20] + "\n" + code[20:] + " ")
        self.assertEqual(record["endpoint"], "https://192.168.1.5:8765")
        self.assertEqual((record["device"], record["credential"]), ("abc", "abc.secret"))
        for bad, message in ((code[:-12], "incomplete"), ("abc.secret", "not a TrialFleet"),
                             (make_code("ftp://x", "abc.secret"), "damaged")):
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                read_code(bad)

    def test_join_code_connects_over_auto_generated_https(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            root = Path(temp)
            cert, key = ensure_certificate(root / "tls", ["127.0.0.1", "localhost"])
            self.assertEqual(ensure_certificate(root / "tls", ["127.0.0.1"]), (cert, key))
            store = Store(root / "test.sqlite", load_campaign(ROOT / "campaigns/mock.json"))
            device, token = store.enroll("laptop")
            with server(store, port=0, cert=cert, key=key) as http:
                thread = threading.Thread(target=http.serve_forever, daemon=True)
                thread.start()
                try:
                    endpoint = worker_endpoint("127.0.0.1", http.server_port, cert)
                    self.assertTrue(endpoint.startswith("https://127.0.0.1:"))
                    code = make_code(endpoint, f"{device}.{token}", self_signed_pem(cert))
                    credential, ca = save_code(read_code(code), root / "worker")
                    self.assertEqual(credential.read_text().strip(), f"{device}.{token}")
                    with self.assertRaises(urllib.error.URLError):
                        Client(endpoint, credential.read_text().strip()).call("poll", health=HEALTH, leases=[])
                    reply = Client(endpoint, credential.read_text().strip(), ca=str(ca)).call(
                        "poll", health=HEALTH, leases=[])
                    self.assertFalse(reply.get("revoked"))
                finally:
                    http.shutdown()
                    thread.join()

    def test_loopback_coordinator_gets_a_loopback_endpoint(self):
        self.assertEqual(worker_endpoint("127.0.0.1", 8765, None), "http://127.0.0.1:8765")


if __name__ == "__main__":
    unittest.main()
