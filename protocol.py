"""Outbound worker API. Bind plain HTTP to loopback or configure TLS."""
import base64
import functools
import http.client
import io
import ipaddress
import json
import os
import socket
import ssl
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def server(store, bind="127.0.0.1", port=8765, cert=None, key=None):
    if (not loopback(bind) and not cert) or bool(cert) != bool(key):
        raise ValueError("Non-loopback binding requires a TLS certificate and key")

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(15)

        def reply(self, code, data):
            body = json.dumps(data, allow_nan=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

        def handle(self):
            try:
                super().handle()
            except (ssl.SSLError, ConnectionError):
                # Abandoned connections and rejected TLS handshakes have no request to process.
                pass

        def do_POST(self):
            device, _, token = self.headers.get("Authorization", "").removeprefix("Bearer ").partition(".")
            if not store.authenticate(device, token, enabled=False):
                self.reply(401, {"error": "Invalid device credentials"})
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 1500000:
                    raise ValueError("Invalid request length")
                data = json.loads(self.rfile.read(size))
                if self.path == "/poll":
                    saved = data.get("saved_tests")
                    if saved is not None and (not isinstance(saved, list) or len(saved) > 64
                                              or not all(isinstance(key, str) for key in saved)):
                        raise ValueError("Invalid saved worker tests")
                    pending = data.get("pending_reports")
                    if pending is not None and (not isinstance(pending, list)
                                                or not all(isinstance(key, str) for key in pending)):
                        raise ValueError("Invalid pending reports")
                    result = store.poll(device, data["health"], data["leases"], saved, pending)
                elif self.path == "/reconnect":
                    result = {"retry": store.reconnect_requested(device)}
                elif self.path == "/chunk":
                    result = store.upload(device, data["lease"], data["kind"], data["offset"],
                                          base64.b64decode(data["data"], validate=True))
                elif self.path == "/finish":
                    result = store.finish(device, data["lease"], data["result"])
                else:
                    self.reply(404, {"error": "Unknown operation"})
                    return
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                self.reply(400, {"error": str(exc)})
                return
            self.reply(200, result)

    http = ThreadingHTTPServer((bind, port), Handler)
    if cert:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        http.socket = context.wrap_socket(http.socket, server_side=True, do_handshake_on_connect=False)
    return http


class Client:
    def __init__(self, endpoint, credential, ca=None, windows_python=None, windows_relay=None):
        url = urllib.parse.urlparse(endpoint)
        if (url.scheme != "https" and (url.scheme != "http" or not loopback(url.hostname))) or not url.netloc:
            raise ValueError("Use HTTPS or a loopback HTTP endpoint carried inside a tunnel")
        if url.username or url.password or url.query or url.fragment or url.path not in ("", "/"):
            raise ValueError("Expected a coordinator origin without credentials or path")
        self.endpoint = endpoint.rstrip("/")
        self.credential = credential
        if windows_python and windows_relay:
            raise ValueError("Choose one Windows loopback relay")
        self.relay = ([windows_relay, "loopback"] if windows_relay else
                      [windows_python, "-I", "-c", WINDOWS_LOOPBACK] if windows_python else None)
        if self.relay and (url.scheme != "http" or url.hostname != "127.0.0.1" or
                               os.name == "nt" or not Path("/mnt/c").is_dir()):
            raise ValueError("The WSL bridge requires a Windows Python executable and http://127.0.0.1")
        context = ssl.create_default_context(cafile=ca)
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                                  TunnelHTTPSHandler(context=context),
                                                  RejectRedirects())

    def call(self, operation, **data):
        timeout = {"reconnect": 2, "chunk": 60, "finish": 60}.get(operation, 12)
        if self.relay:
            return self.windows_call(operation, data, timeout)
        request = urllib.request.Request(self.endpoint + "/" + operation, json.dumps(data).encode(),
                                         {"Authorization": "Bearer " + self.credential,
                                          "Content-Type": "application/json"})
        with self.opener.open(request, timeout=timeout) as response:
            return json.load(response)

    def windows_call(self, operation, data, timeout):
        """WSL interop sends a worker request to the Windows host's loopback."""
        try:
            output = subprocess.run(self.relay,
                                    input=json.dumps({"endpoint": self.endpoint, "operation": operation,
                                                      "credential": self.credential, "data": data,
                                                      "timeout": timeout}),
                                    cwd="/mnt/c", encoding="utf-8", capture_output=True, timeout=timeout + 4,
                                    check=True)
            response = json.loads(output.stdout)
        except (ValueError, subprocess.SubprocessError) as exc:
            raise OSError("Windows loopback relay failed") from exc
        if response["code"] != 200:
            raise urllib.error.HTTPError(self.endpoint, response["code"], "Windows loopback response",
                                         None, io.BytesIO(response["body"].encode()))
        return json.loads(response["body"])

    def chunk(self, lease, kind, offset, data):
        return self.call("chunk", lease=lease, kind=kind, offset=offset,
                         data=base64.b64encode(data).decode("ascii"))


class RejectRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "Coordinator redirected a credentialed request",
                                     headers, fp)


@functools.lru_cache(maxsize=32)
def tunnel_addresses(host, _minute):
    query = urllib.parse.urlencode({"name": host, "type": "A"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), RejectRedirects())
    for resolver in ("https://cloudflare-dns.com/dns-query", "https://dns.google/resolve"):
        request = urllib.request.Request(resolver + "?" + query, headers={"Accept": "application/dns-json"})
        try:
            with opener.open(request, timeout=3) as response:
                answer = json.loads(response.read(16384))
            addresses = [ipaddress.IPv4Address(row["data"]) for row in answer.get("Answer", []) if row["type"] == 1]
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
        if public := [str(ip) for ip in addresses if ip.is_global]:
            return public
    raise OSError("No public IPv4 address from the tunnel DNS resolvers")


def connect_tunnel(address, timeout, source_address):
    try:
        return socket.create_connection(address, timeout, source_address)
    except socket.gaierror as initial:
        host, port = address
        try:
            addresses = tunnel_addresses(host, int(time.monotonic() // 60))
        except (OSError, ValueError, KeyError, TypeError):
            raise initial
        for ip in addresses:
            try:
                return socket.create_connection((ip, port), timeout, source_address)
            except OSError:
                continue
        raise initial


class TunnelHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        host = urllib.parse.urlsplit(req.full_url).hostname
        if not host or not host.endswith(".trycloudflare.com"):
            return super().https_open(req)

        def connection(address, **options):
            # Change only the TCP address on DNS failure. HTTPS keeps the original hostname for TLS.
            https = http.client.HTTPSConnection(address, **options)
            https._create_connection = connect_tunnel
            return https

        return self.do_open(connection, req, context=self._context)


WINDOWS_LOOPBACK = """
import json, sys, urllib.error, urllib.parse, urllib.request

class RejectRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None

data = json.load(sys.stdin)
endpoint = urllib.parse.urlparse(data["endpoint"])
if endpoint.scheme != "http" or endpoint.hostname != "127.0.0.1":
    raise ValueError("Expected Windows loopback")
if data["operation"] not in ("poll", "chunk", "finish", "reconnect"):
    raise ValueError("Unknown operation")
origin = f"http://127.0.0.1:{endpoint.port or 80}"
request = urllib.request.Request(origin + "/" + data["operation"], json.dumps(data["data"]).encode(),
                                 {"Authorization": "Bearer " + data["credential"],
                                  "Content-Type": "application/json"})
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), RejectRedirects())
try:
    with opener.open(request, timeout=data["timeout"]) as response:
        result = {"code": response.status, "body": response.read().decode("utf-8")}
except urllib.error.HTTPError as response:
    result = {"code": response.code, "body": response.read().decode("utf-8", errors="replace")}
except OSError:
    result = {"code": 503, "body": "Windows coordinator unavailable"}
print(json.dumps(result))
"""
