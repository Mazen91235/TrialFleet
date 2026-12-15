"""Start an outbound HTTPS tunnel for the Coordinator's loopback API."""
import hashlib
import json
import os
import platform
import re
import subprocess
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from desktop_runtime import hidden_window, spawn_child, state_home, stop_child
from protocol import RejectRedirects, TunnelHTTPSHandler

VERSION = "2026.12.0"
ASSETS = {
    "Windows": ("cloudflared-windows-amd64.exe", "d0e5ea55d46d0d28e5b55029f5a960b08751594634eb75e43652aeeb0082bcba"),
    "Linux": ("cloudflared-linux-amd64", "55a73f40dfac9bee4a3bde83d8e8ff9364ba35816c4921adca949dc4fb9ba3ef"),
}
QUICK_URL = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com(?![a-z0-9.-])")


def installed_helper(home):
    asset = ASSETS.get(platform.system())
    if not asset or platform.machine().lower() not in {"amd64", "x86_64"}:
        raise ValueError("Internet mode currently supports Windows and Linux x64.")
    name, expected = asset
    directory = home / "tools" / VERSION
    directory.mkdir(parents=True, exist_ok=True)
    binary = directory / name

    def verified(path):
        with path.open("rb") as file:
            return hashlib.file_digest(file, "sha256").hexdigest() == expected

    if not binary.is_file() or not verified(binary):
        url = f"https://github.com/cloudflare/cloudflared/releases/download/{VERSION}/{name}"
        with tempfile.TemporaryDirectory(dir=directory) as staging:
            incoming = Path(staging) / name
            with urllib.request.urlopen(url, timeout=20) as response, incoming.open("wb") as file:
                total = 0
                for block in iter(lambda: response.read(1024 * 1024), b""):
                    total += len(block)
                    if total > 65 * 1024 * 1024:
                        raise ValueError("The tunnel helper download exceeded its expected size.")
                    file.write(block)
            if not verified(incoming):
                raise ValueError("The tunnel helper download did not match its expected SHA-256.")
            incoming.chmod(0o700)
            incoming.replace(binary)
    return binary


def ready(endpoint):
    request = urllib.request.Request(endpoint + "/poll", data=b"{}", method="POST")
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({}), TunnelHTTPSHandler(),
                                       RejectRedirects()).open(request, timeout=4):
            return False
    except urllib.error.HTTPError as response:
        with response:
            return response.code == 401 and response.read(256) == b'{"error": "Invalid device credentials"}'
    except OSError:
        return False


class InternetTunnel:
    def __init__(self, port, home=None):
        self.home = home if home is not None else state_home()
        self.port = port
        self.process = None
        self.url = None
        self.waiting_for_endpoint = False
        self.error = None
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self.start, daemon=True)
        self.thread.start()

    def start(self):
        try:
            env = dict(os.environ)
            endpoint = env.pop("TRIALFLEET_TUNNEL_URL", "").rstrip("/")
            token = env.pop("TRIALFLEET_TUNNEL_TOKEN", "")
            managed = self.home / "internet" / "managed.json"
            if not (endpoint or token) and managed.is_file():
                settings = json.loads(managed.read_text(encoding="utf-8"))
                if not isinstance(settings, dict) or not all(isinstance(settings.get(key), str)
                                                               for key in ("url", "token")):
                    raise ValueError("Managed tunnel settings must contain a URL and token.")
                endpoint, token = settings["url"].strip().rstrip("/"), settings["token"].strip()
                if not endpoint or not token:
                    raise ValueError("Managed tunnel settings must contain a URL and token.")
            if endpoint or token:
                url = urllib.parse.urlsplit(endpoint)
                if (not token or url.scheme != "https" or not url.hostname or url.username or url.password
                        or url.path or url.query or url.fragment):
                    raise ValueError("A managed tunnel needs its token and public HTTPS origin.")
                command = ["run"]
                env["TUNNEL_TOKEN"] = token
            else:
                env.pop("TUNNEL_TOKEN", None)
                command = ["--url", f"http://127.0.0.1:{self.port}"]
            helper = installed_helper(self.home)
            folder = self.home / "internet"
            folder.mkdir(parents=True, exist_ok=True)
            config = folder / "config.yml"
            config.write_text("{}\n", encoding="utf-8")
            log = folder / f"tunnel-{self.port}-{os.getpid()}.log"
            with self.lock, log.open("wb") as output:
                if self.stop.is_set():
                    return
                self.process = spawn_child(
                    [str(helper), "tunnel", "--config", str(config), "--no-autoupdate", "--protocol", "http2",
                     *command], cwd=folder, env=env, stdout=output, stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL, creationflags=hidden_window(),
                )
            while not self.stop.is_set() and self.process.poll() is None:
                if not endpoint:
                    with log.open("rb") as output:
                        match = QUICK_URL.search(output.read(65536).decode("utf-8", errors="replace"))
                    endpoint = match.group() if match else ""
                self.waiting_for_endpoint = bool(endpoint)
                if endpoint and ready(endpoint):
                    self.url = endpoint
                    return
                self.stop.wait(1)
            if not self.stop.is_set():
                self.error = f"Could not start the Internet tunnel. See {log}."
        except (OSError, ValueError) as exc:
            self.error = str(exc)

    @property
    def endpoint(self):
        return self.url if self.process is not None and self.process.poll() is None else None

    def close(self):
        self.stop.set()
        with self.lock:
            if self.process is not None:
                stop_child(self.process, timeout=2)
