"""Signed discovery records for a Coordinator's changing public HTTPS origin."""
import base64
import hashlib
import ipaddress
import json
import os
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

RECORD_TTL = 300_000
CLOCK_SKEW = 30_000


def encode_key(value):
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def decode_key(value, size):
    if not isinstance(value, str):
        raise ValueError("Invalid discovery key")
    decoded = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    if len(decoded) != size or encode_key(decoded) != value:
        raise ValueError("Invalid discovery key")
    return decoded


def https_origin(value):
    if not isinstance(value, str) or not value.isascii() or len(value) > 300 or any(
            not char.isprintable() or char.isspace() or char == "\\" for char in value):
        raise ValueError("Invalid discovery address")
    url = urllib.parse.urlsplit(value)
    if (url.scheme != "https" or not url.hostname or "." not in url.hostname
            or url.path or url.query or url.fragment or url.username or url.password
            or url.netloc != url.hostname):
        raise ValueError("Discovery requires a public HTTPS origin")
    try:
        ipaddress.ip_address(url.hostname)
    except ValueError:
        return value
    raise ValueError("Discovery requires a hostname")


def metadata(value):
    if not isinstance(value, dict):
        raise ValueError("Invalid address discovery settings")
    return {"service": https_origin(value.get("service")),
            "key": encode_key(decode_key(value.get("key"), 32))}


def sidecar(credential):
    return Path(credential).with_suffix(".discovery.json")


def write_private(path, value):
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".discovery-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(value)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def load_settings(credential):
    path = sidecar(credential)
    if path.is_file():
        value = json.loads(path.read_bytes())
        binding = hashlib.sha256(Path(credential).read_bytes().strip()).hexdigest()
        if value.get("credential_sha256") != binding:
            return None
        return metadata(value)


def signing_bytes(service, key, endpoint, issued):
    return json.dumps(["TrialFleet discovery v1", service, key, endpoint, issued],
                      separators=(",", ":")).encode("ascii")


def now_ms():
    return int(time.time() * 1000)


class NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch(service, key, record=None):
    identity = hashlib.sha256(decode_key(key, 32)).hexdigest()
    body = None if record is None else json.dumps(record).encode()
    request = urllib.request.Request(f"{service}/v1/coordinators/{identity}", data=body,
                                     method="GET" if body is None else "PUT",
                                     headers={"Content-Type": "application/json", "User-Agent": "TrialFleet/1"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirects())
    with opener.open(request, timeout=5) as response:
        return json.loads(response.read(4096))


class Publisher:
    def __init__(self, service, path, aliases=()):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        path = Path(path)
        if not path.exists():
            write_private(path, encode_key(Ed25519PrivateKey.generate().private_bytes_raw()))
        self.private_key = Ed25519PrivateKey.from_private_bytes(decode_key(path.read_text().strip(), 32))
        self.settings = metadata({"service": service, "key": encode_key(self.private_key.public_key().public_bytes_raw())})
        self.issued = 0
        self.aliases = [Publisher(service, alias) for alias in aliases]

    def publish(self, endpoint):
        endpoint = https_origin(endpoint)
        service, key = self.settings["service"], self.settings["key"]
        self.issued = max(now_ms(), self.issued + 1)
        signed = signing_bytes(service, key, endpoint, self.issued)
        record = {"service": service, "key": key, "endpoint": endpoint, "issued": self.issued,
                  "signature": encode_key(self.private_key.sign(signed))}
        if fetch(service, key, record).get("issued") != self.issued:
            raise ValueError("The discovery service did not confirm the updated address")
        for alias in self.aliases:
            alias.publish(endpoint)


class Discovery:
    def __init__(self, settings, cache=None):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        self.settings = metadata(settings)
        self.public_key = Ed25519PublicKey.from_public_bytes(decode_key(self.settings["key"], 32))
        self.cache = cache
        self.issued = -1
        if cache and cache.is_file():
            try:
                self.accept(json.loads(cache.read_bytes()), persist=False)
            except (ValueError, OSError):
                pass

    def accept(self, record, persist=True):
        from cryptography.exceptions import InvalidSignature

        if not isinstance(record, dict) or metadata(record) != self.settings:
            raise ValueError("Discovery record belongs to another Coordinator")
        endpoint, issued = https_origin(record.get("endpoint")), record.get("issued")
        now = now_ms()
        if type(issued) is not int or not now - RECORD_TTL <= issued <= now + CLOCK_SKEW or issued < self.issued:
            raise ValueError("Expired or replayed discovery record")
        try:
            self.public_key.verify(decode_key(record.get("signature"), 64),
                                   signing_bytes(self.settings["service"], self.settings["key"], endpoint, issued))
        except InvalidSignature as exc:
            raise ValueError("Invalid Coordinator discovery signature") from exc
        if self.cache and persist and issued > self.issued:
            write_private(self.cache, json.dumps(record))
        self.issued = issued
        return endpoint

    def lookup(self):
        return self.accept(fetch(self.settings["service"], self.settings["key"]))
