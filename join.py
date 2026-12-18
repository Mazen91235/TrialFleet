"""Join codes: one pasteable string that connects a worker to a coordinator.

A join code bundles the coordinator address, the worker's device credential and,
for the coordinator's own self-signed HTTPS certificate, that certificate so the
worker can trust it. Treat a join code like a password: it is the credential.
"""
import base64
import datetime
import hashlib
import ipaddress
import json
import os
import socket
import tempfile
import urllib.parse
import zlib
from pathlib import Path
from rendezvous import metadata, sidecar, write_private

PREFIX = "TF1-"


def make_code(endpoint, credential, ca_pem=None, discovery=None):
    record = {"endpoint": endpoint.rstrip("/"), "credential": credential}
    if ca_pem:
        record["ca"] = ca_pem
    if discovery:
        record["discovery"] = metadata(discovery)
    packed = zlib.compress(json.dumps(record, separators=(",", ":")).encode(), 9)
    return PREFIX + base64.urlsafe_b64encode(packed).decode().rstrip("=")


def read_code(code):
    text = "".join(code.split())
    if not text.startswith(PREFIX):
        raise ValueError("This is not a TrialFleet join code. Copy it again from the coordinator's Add device window.")
    try:
        body = text[len(PREFIX):]
        record = json.loads(zlib.decompress(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)), bufsize=65536))
    except (ValueError, zlib.error) as exc:
        raise ValueError("The join code is incomplete. Copy the whole code again.") from exc
    endpoint, credential, ca = record.get("endpoint"), record.get("credential"), record.get("ca")
    address = urllib.parse.urlsplit(endpoint if isinstance(endpoint, str) else "")
    device, _, token = credential.partition(".") if isinstance(credential, str) else ("", "", "")
    if address.scheme not in ("http", "https") or not address.hostname or not device or not token:
        raise ValueError("The join code is damaged. Create a new one on the coordinator.")
    if ca is not None and (not isinstance(ca, str) or "BEGIN CERTIFICATE" not in ca):
        raise ValueError("The join code's certificate is damaged. Create a new one on the coordinator.")
    result = {"endpoint": endpoint, "credential": credential, "ca": ca, "device": device}
    if "discovery" in record:
        if address.scheme != "https" or ca:
            raise ValueError("Discovery requires a public HTTPS join code")
        result["discovery"] = metadata(record["discovery"])
    return result


def save_code(record, folder):
    """Write the credential (owner-only) and certificate; return their paths."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    credential = folder / "device.token"
    if record.get("discovery"):
        value = metadata(record["discovery"])
        value["credential_sha256"] = hashlib.sha256(record["credential"].encode()).hexdigest()
        write_private(sidecar(credential), json.dumps(value))
    else:
        sidecar(credential).unlink(missing_ok=True)
    fd, temporary = tempfile.mkstemp(dir=folder, prefix=".device-token-")
    try:
        with os.fdopen(fd, "w") as file:
            file.write(record["credential"] + "\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, credential)
    finally:
        Path(temporary).unlink(missing_ok=True)
    ca = folder / "coordinator-ca.pem"
    if record["ca"]:
        ca.write_text(record["ca"], encoding="ascii")
    else:
        ca.unlink(missing_ok=True)
        ca = None
    return credential, ca


def local_address():
    """The LAN address other machines most likely reach this one on."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))  # No packet is sent; this only selects the outbound interface.
            address = probe.getsockname()[0]
        except OSError:
            address = "127.0.0.1"
    return address


def local_hosts():
    hosts = {"127.0.0.1", "localhost", socket.gethostname(), local_address()}
    try:
        hosts.update(socket.gethostbyname_ex(socket.gethostname())[2])
    except OSError:
        pass
    return sorted(host for host in hosts if host)


def ensure_certificate(folder, hosts=None):
    """Create, or reuse, a self-signed HTTPS certificate covering this machine's addresses."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    folder = Path(folder)
    cert_path, key_path = folder / "coordinator-cert.pem", folder / "coordinator-key.pem"
    hosts = sorted(set(hosts or local_hosts()))
    now = datetime.datetime.now(datetime.timezone.utc)
    if cert_path.is_file() and key_path.is_file():
        existing = x509.load_pem_x509_certificate(cert_path.read_bytes())
        names = existing.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        covered = {str(ip) for ip in names.get_values_for_type(x509.IPAddress)} | set(
            names.get_values_for_type(x509.DNSName))
        if set(hosts) <= covered and existing.not_valid_after_utc > now + datetime.timedelta(days=30):
            return cert_path, key_path
    folder.mkdir(parents=True, exist_ok=True)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"TrialFleet coordinator {socket.gethostname()}")])
    alternatives = []
    for host in hosts:
        try:
            alternatives.append(x509.IPAddress(ipaddress.ip_address(host)))
        except ValueError:
            alternatives.append(x509.DNSName(host))
    public = key.public_key()
    certificate = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(public)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=825))
        .add_extension(x509.SubjectAlternativeName(alternatives), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True,
                                     content_commitment=False, key_encipherment=False, data_encipherment=False,
                                     key_agreement=False, encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(public), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(public), critical=False)
        .sign(key, hashes.SHA256())
    )
    key_path.unlink(missing_ok=True)
    with os.fdopen(os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
        file.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                     serialization.NoEncryption()))
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    return cert_path, key_path


def self_signed_pem(cert_path):
    """The certificate text when it signs itself (so workers must be told to trust it), else None."""
    if not cert_path:
        return None
    from cryptography import x509

    data = Path(cert_path).read_bytes()
    certificate = x509.load_pem_x509_certificate(data)
    return data.decode("ascii") if certificate.issuer == certificate.subject else None


def worker_endpoint(bind, port, cert):
    """The address to put in a join code for this coordinator."""
    if not cert:
        return f"http://127.0.0.1:{port}"
    host = local_address() if bind in ("0.0.0.0", "::", "") else bind
    if ":" in host:
        host = f"[{host}]"
    return f"https://{host}:{port}"
