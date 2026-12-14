"""Discover releases and install packages signed by the trusted release key."""
import base64
import dataclasses
import json
import os
import platform
import re
import threading
import sys
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

from desktop_runtime import FROZEN, ROOT, state_home
from release_keys import verify_release
from update_install import handoff, stage_package


def version_tuple(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}", value):
        raise ValueError("Expected a version such as 0.1.0")
    return tuple(map(int, value.split(".")))


VERSION = (ROOT / "VERSION").read_text(encoding="utf-8").strip()


def platform_id():
    system = platform.system().lower()
    machine = platform.machine().lower()
    arch = {"amd64": "x64", "x86_64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(machine, machine)
    return f"{system}-{arch}"


def validate_url(url):
    value = urllib.parse.urlsplit(url)
    local = value.hostname in {"127.0.0.1", "localhost", "::1"}
    if (not value.hostname or value.username or value.password or
            (value.scheme != "https" and not (local and value.scheme == "http"))):
        raise ValueError("Use HTTPS for the release feed and downloads. HTTP is available on loopback.")
    return url


class CheckedRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, validate_url(newurl))


def open_url(url, timeout):
    return urllib.request.build_opener(CheckedRedirects()).open(validate_url(url), timeout=timeout)


@dataclasses.dataclass(frozen=True)
class Update:
    version: str
    url: str
    digest: str
    size: int | None


def release_candidate(feed, product, current=VERSION, target=None, public_key=None):
    # Resolve the signature and relative package links against the configured feed
    # URL, not the redirect target: hosts such as GitHub Releases redirect each
    # asset to its own signed storage URL, where "<path>.sig" does not exist.
    with open_url(feed, timeout=8) as response:
        validate_url(response.geturl())
        data = response.read(65537)
    if len(data) > 65536:
        raise ValueError("Release manifest is too large")
    if public_key:
        scheme, host, path, query, _ = urllib.parse.urlsplit(feed)
        signature_url = urllib.parse.urlunsplit((scheme, host, path + ".sig", query, ""))
        with open_url(signature_url, timeout=8) as response:
            signature = base64.b64decode(response.read(1024).strip(), validate=True)
        verify_release(public_key, data, signature)
    manifest = json.loads(data)
    version = manifest["version"]
    if version_tuple(version) <= version_tuple(current):
        return None
    package = next((row for row in manifest["downloads"]
                    if row["app"] == product and row["platform"] == (target or platform_id())), None)
    if package is None:
        raise ValueError("The newer release has no package for this platform")
    digest = package["sha256"]
    if not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
        raise ValueError("The package checksum is missing or invalid")
    size = package.get("size")
    if size is not None and type(size) is not int:
        raise ValueError("The package size must be an integer")
    return Update(version, validate_url(urllib.parse.urljoin(feed, package["url"])), digest, size)


def available_update(feed, product, current=VERSION, target=None):
    result = release_candidate(feed, product, current, target)
    return (result.version, result.url, result.digest) if result else None


def feed_path():
    return state_home() / "update-feed.txt"


def saved_feed():
    packaged = ROOT / "update-feed.txt"
    for path in (feed_path(), packaged):
        if path.is_file() and (value := path.read_text(encoding="utf-8").strip()):
            return value
    return os.environ.get("TRIALFLEET_UPDATE_FEED") or os.environ.get("PPA_UPDATE_FEED", "")


def trusted_key():
    for path in (state_home() / "release-public.pem", ROOT / "release-public.pem"):
        if path.is_file():
            return path
    return None


def data_outside_installation(*paths):
    installation = Path(sys.executable).resolve().parent
    return not FROZEN or all(
        not Path(path).expanduser().resolve().is_relative_to(installation)
        for path in (state_home(), *paths) if path
    )


def configure_key(parent):
    from tkinter import filedialog, messagebox
    path = filedialog.askopenfilename(parent=parent, title="Select your team's trusted release public key",
                                      filetypes=[("PEM public key", "*.pem"), ("All files", "*")])
    if not path:
        return
    try:
        from cryptography.hazmat.primitives.serialization import load_pem_public_key
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        data = Path(path).read_bytes()
        if not isinstance(load_pem_public_key(data), Ed25519PublicKey):
            raise ValueError("Expected an Ed25519 public key")
        if messagebox.askyesno("Trust release key", "Trust updates signed by this key? "
                              "Use a key you received from your team's publisher.", parent=parent):
            destination = state_home() / "release-public.pem"
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
    except (ImportError, OSError, ValueError) as exc:
        messagebox.showerror("Release key", str(exc), parent=parent)

def configure_feed(parent):
    from tkinter import messagebox, simpledialog
    value = simpledialog.askstring("Release feed", "URL of releases.json", initialvalue=saved_feed(),
                                   parent=parent)
    if not value:
        return
    try:
        path = feed_path()
        value = validate_url(value.strip())
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value + "\n", encoding="utf-8")
        return value
    except (OSError, ValueError) as exc:
        messagebox.showerror("Update feed", str(exc), parent=parent)


def watch_updates(parent, product, button):
    from queue import Empty, Queue

    def check():
        feed = saved_feed()
        if not feed:
            parent.after(900000, check)
            return
        key = trusted_key()
        results = Queue()

        def request():
            try:
                results.put(bool(release_candidate(feed, product, public_key=key)))
            except (OSError, ValueError, KeyError, TypeError, ImportError):
                results.put(False)

        def refresh():
            try:
                available = results.get_nowait()
            except Empty:
                parent.after(180, refresh)
                return
            button.configure(text="Download update" if available else "Check for updates")
            parent.after(900000, check)

        threading.Thread(target=request, daemon=True).start()
        parent.after(180, refresh)

    parent.after(900, check)


def check_updates(parent, product, ready_to_install=lambda: True):
    from queue import Empty, Queue
    from tkinter import Toplevel, messagebox, ttk

    feed = saved_feed() or configure_feed(parent)
    if not feed:
        return
    queue = Queue()
    key = trusted_key()
    auto_install = bool(FROZEN and key)

    def request():
        try:
            queue.put((release_candidate(feed, product, public_key=key), None))
        except (OSError, ValueError, KeyError, TypeError, ImportError) as exc:
            queue.put((None, str(exc)))

    def install(result):
        if not ready_to_install():
            messagebox.showinfo("Update paused", "Pause dispatch, finish active trials and stop any local "
                                "worker session. Keep user data outside the extracted app folder.", parent=parent)
            return
        progress = Toplevel(parent)
        progress.title("Download update")
        progress.transient(parent)
        progress.grab_set()
        progress.protocol("WM_DELETE_WINDOW", lambda: None)
        ttk.Label(progress, padding=18, text=f"Downloading and verifying version {result.version}…").pack()
        bar = ttk.Progressbar(progress, mode="indeterminate", length=280)
        bar.pack(padx=18, pady=(0, 18))
        bar.start(100)
        outcomes = Queue()

        def prepare():
            try:
                stage = stage_package(result, product, Path(sys.executable).resolve().parent, open_url, os.name == "nt")
                outcomes.put((stage, None))
            except Exception as exc:
                outcomes.put((None, str(exc)))

        def finish():
            try:
                stage, problem = outcomes.get_nowait()
            except Empty:
                parent.after(100, finish)
                return
            progress.destroy()
            if problem:
                messagebox.showerror("Update download", problem, parent=parent)
                return
            if not ready_to_install():
                messagebox.showinfo("Update paused", "The package is verified. Finish the current work before installing.",
                                    parent=parent)
                return
            try:
                handoff(stage, product)
            except (OSError, ValueError, RuntimeError) as exc:
                messagebox.showerror("Update installation", str(exc), parent=parent)
                return
            parent.destroy()

        threading.Thread(target=prepare, daemon=True).start()
        parent.after(100, finish)

    def show():
        try:
            result, error = queue.get_nowait()
        except Empty:
            parent.after(100, show)
            return
        if error:
            messagebox.showerror("Update check", error, parent=parent)
        elif not result:
            messagebox.showinfo("Update check", f"Version {VERSION} is current on this feed.", parent=parent)
        elif auto_install:
            if messagebox.askyesno("Download update", f"Download and install version {result.version}? "
                                   "The app will restart after verification.", parent=parent):
                install(result)
        else:
            if messagebox.askyesno("Update available", f"Version {result.version} is available. "
                                   "Open its download? Automatic installation requires a packaged app "
                                   "with a trusted release key.", parent=parent):
                webbrowser.open(result.url)

    threading.Thread(target=request, daemon=True).start()
    parent.after(100, show)
