"""Start an outbound HTTPS tunnel for the Coordinator's loopback API."""
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from desktop_runtime import FROZEN, hidden_window, restore_linux_library_path, spawn_child, state_home, stop_child
from protocol import RejectRedirects, TunnelHTTPSHandler

VERSION = "2026.12.0"
ASSETS = {
    "Windows": ("cloudflared-windows-amd64.exe", "d0e5ea55d46d0d28e5b55029f5a960b08751594634eb75e43652aeeb0082bcba"),
    "Linux": ("cloudflared-linux-amd64", "55a73f40dfac9bee4a3bde83d8e8ff9364ba35816c4921adca949dc4fb9ba3ef"),
}
QUICK_URL = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com(?![a-z0-9.-])")
LOCALHOST_URL = re.compile(r"https://[a-z0-9-]+\.(?:app\.)?lhr\.life(?![a-z0-9.-])")
STARTUP_SECONDS = 90
CLOUDFLARE_RETRY_SECONDS = 15
# Verified against the fingerprint published at localhost.run/docs/security.
LOCALHOST_HOST_KEY = "AAAAC3NzaC1lZDI1NTE5AAAAILVqOuSMnyeGDVO1lG6EaG5In/dXABCchhmHKkuRU2s9"


def installed_helper(home, cancelled=lambda: False):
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
                    if cancelled():
                        raise ValueError("The tunnel helper download was cancelled.")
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
            try:
                return response.code == 401 and response.read(256) == b'{"error": "Invalid device credentials"}'
            except OSError:
                return False
    except OSError:
        return False


def localhost_command(folder, local):
    ssh = shutil.which("ssh")
    if not ssh:
        raise ValueError("OpenSSH (ssh) is unavailable.")
    known_hosts = folder / "localhost.run.known_hosts"
    known_hosts.write_text(f"localhost.run ssh-ed25519 {LOCALHOST_HOST_KEY}\n", encoding="ascii")
    return [ssh, "-F", "none", "-T", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
            "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
            "-o", "StrictHostKeyChecking=yes", "-o", "GlobalKnownHostsFile=none",
            "-o", f'UserKnownHostsFile="{known_hosts.as_posix()}"', "-o", "HostKeyAlgorithms=ssh-ed25519",
            "-o", "IdentityAgent=none", "-o", "PubkeyAuthentication=no",
            "-R", f"80:{local}", "nokey@localhost.run"]


class InternetTunnel:
    def __init__(self, port, home=None, publisher=None):
        self.home = home if home is not None else state_home()
        self.port = port
        self.process = None
        self.url = None
        self.provider = None
        self.temporary = True
        self.processes = {}
        self.waiting_for_endpoint = False
        self.error = None
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.publish_lock = threading.Lock()
        self.cycle_stop = threading.Event()
        self.cloudflare_attempt = None
        self.publisher = publisher
        self.discovery_error = None
        self.thread = threading.Thread(target=self.supervise if publisher else self.start, daemon=True)
        self.thread.start()

    def supervise(self):
        while not self.stop.is_set():
            self.start()
            misses, next_update, next_cloudflare = 0, 0, time.monotonic() + CLOUDFLARE_RETRY_SECONDS
            while (endpoint := self.endpoint) and not self.stop.is_set():
                if (self.temporary and self.provider == "localhost.run" and self.cloudflare_attempt
                        and not self.cloudflare_attempt.is_alive() and time.monotonic() >= next_cloudflare):
                    self.cloudflare_attempt = self.start_provider("Cloudflare", self.folder, self.env)
                    next_cloudflare = time.monotonic() + CLOUDFLARE_RETRY_SECONDS
                if ready(endpoint):
                    misses = 0
                    if time.monotonic() >= next_update:
                        try:
                            with self.publish_lock:
                                if endpoint == self.endpoint:
                                    self.publisher.publish(endpoint)
                        except (OSError, ValueError) as exc:
                            self.discovery_error = f"Address discovery update failed: {exc}"
                            next_update = time.monotonic() + 10
                        else:
                            self.discovery_error = None
                            next_update = time.monotonic() + 60
                elif endpoint == self.endpoint:
                    misses += 1
                    if misses >= 3:
                        break
                self.stop.wait(8)
            self.stop_helpers()
            if not self.stop.is_set():
                self.error = "The Internet tunnel disconnected. Retrying automaticallyÃ¢â‚¬Â¦"
                self.stop.wait(3)
                self.error = None

    def start(self):
        try:
            with self.lock:
                if self.stop.is_set():
                    return
                self.cycle_stop = threading.Event()
                self.cloudflare_attempt = None
                self.temporary = True
            env = dict(os.environ)
            if FROZEN and platform.system() == "Linux":
                restore_linux_library_path(env)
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
                env["TUNNEL_TOKEN"] = token
                self.temporary = False
            else:
                env.pop("TUNNEL_TOKEN", None)
            folder = self.home / "internet"
            folder.mkdir(parents=True, exist_ok=True)
            if endpoint:
                self.run_provider("Cloudflare", folder, env, endpoint)
            else:
                self.folder, self.env = folder, env
                self.cloudflare_attempt = self.start_provider("Cloudflare", folder, env)
                fallback = self.start_provider("localhost.run", folder, env)
                attempts = (self.cloudflare_attempt, fallback)
                if self.publisher:
                    # Supervise the first usable address while Cloudflare continues preparing.
                    while not self.endpoint and any(t.is_alive() for t in attempts) and not self.stop.wait(.2):
                        pass
                else:
                    for attempt in attempts:
                        attempt.join()
            if not self.url and not self.stop.is_set():
                self.error = f"No Internet tunnel reached the Worker API. See the provider logs in {folder}."
        except (OSError, ValueError) as exc:
            self.error = str(exc)

    def start_provider(self, name, folder, env):
        thread = threading.Thread(target=self.run_provider, args=(name, folder, env),
                                  kwargs={"cycle_stop": self.cycle_stop}, daemon=True)
        thread.start()
        return thread

    def run_provider(self, provider, folder, env, endpoint="", cycle_stop=None):
        cycle_stop = self.cycle_stop if cycle_stop is None else cycle_stop
        can_promote = bool(self.publisher and self.temporary and provider == "Cloudflare")
        log = folder / f"tunnel-{self.port}-{os.getpid()}-{provider}.log"
        deadline = time.monotonic() + STARTUP_SECONDS if self.temporary else float("inf")
        local = f"127.0.0.1:{self.port}"
        process = None
        next_promotion = 0

        def cancelled():
            return (self.stop.is_set() or cycle_stop.is_set() or time.monotonic() >= deadline
                    or bool(self.url and not (can_promote and self.provider == "localhost.run")))

        try:
            if cancelled():
                return
            if provider == "Cloudflare":
                helper = installed_helper(self.home, cancelled)
                config = folder / "config.yml"
                config.write_text("{}\n", encoding="utf-8")
                command = [str(helper), "tunnel", "--config", str(config), "--no-autoupdate", "--protocol", "http2",
                           *(["run"] if endpoint else ["--url", f"http://{local}"])]
                pattern = QUICK_URL
            else:
                command = localhost_command(folder, local)
                pattern = LOCALHOST_URL
            with self.lock:
                if cancelled():
                    return
                with log.open("wb") as output:
                    process = spawn_child(command, cwd=folder, env=env, stdout=output, stderr=subprocess.STDOUT,
                                          stdin=subprocess.DEVNULL, creationflags=hidden_window())
                self.processes[provider] = process
            allocated = endpoint
            while not cancelled() and process.poll() is None:
                if not endpoint:
                    with log.open("rb") as output:
                        match = pattern.search(output.read(65536).decode("utf-8", errors="replace"))
                    allocated = match.group() if match else ""
                if allocated:
                    self.waiting_for_endpoint = True
                    if time.monotonic() >= next_promotion and ready(allocated):
                        with self.publish_lock:
                            if cancelled() or process.poll() is not None:
                                return
                            if can_promote and self.provider == "localhost.run":
                                try:
                                    self.publisher.publish(allocated)
                                except (OSError, ValueError) as exc:
                                    self.discovery_error = f"Cloudflare handoff delayed: {exc}"
                                    next_promotion = time.monotonic() + 5
                                    continue
                            with self.lock:
                                if self.stop.is_set() or cycle_stop.is_set() or process.poll() is not None:
                                    return
                                if self.url and not (can_promote and self.provider == "localhost.run"):
                                    return
                                self.process = process
                                self.provider = provider
                                self.url = allocated
                                self.error = self.discovery_error = None
                                losers = [child for name, child in self.processes.items() if name != provider
                                          and not (self.publisher and provider == "localhost.run"
                                                   and name == "Cloudflare")]
                                for name, child in list(self.processes.items()):
                                    if child in losers:
                                        del self.processes[name]
                        for loser in losers:
                            stop_child(loser, timeout=2)
                        return
                cycle_stop.wait(0.5)
            if not self.stop.is_set() and not self.url and time.monotonic() >= deadline:
                raise ValueError("Timed out waiting for a public address to reach the Worker API.")
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            with log.open("ab") as output:
                output.write(f"\nTrialFleet: {exc}\n".encode("utf-8"))
        finally:
            with self.lock:
                losing_process = None
                if process is not self.process and self.processes.get(provider) is process:
                    losing_process = self.processes.pop(provider, None)
            if losing_process is not None:
                stop_child(losing_process, timeout=2)

    @property
    def endpoint(self):
        process = self.process
        if not self.stop.is_set() and process is not None and process.poll() is None:
            return self.url

    def close(self):
        self.stop.set()
        self.stop_helpers()

    def stop_helpers(self):
        with self.lock:
            self.cycle_stop.set()
            children = list(self.processes.values())
            self.processes.clear()
            self.process = self.provider = self.url = None
            self.waiting_for_endpoint = False
        for process in children:
            stop_child(process, timeout=2)
