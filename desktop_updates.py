"""Read the release feed and offer the matching download without replacing a running app."""
import json
import os
import platform
import re
import threading
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

from desktop_runtime import ROOT, state_home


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


def available_update(feed, product, current=VERSION, target=None):
    with urllib.request.urlopen(validate_url(feed), timeout=8) as response:
        origin = validate_url(response.geturl())
        data = response.read(65537)
    if len(data) > 65536:
        raise ValueError("Release manifest is too large")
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
    return version, validate_url(urllib.parse.urljoin(origin, package["url"])), digest


def feed_path():
    return state_home() / "update-feed.txt"


def saved_feed():
    packaged = ROOT / "update-feed.txt"
    for path in (feed_path(), packaged):
        if path.is_file() and (value := path.read_text(encoding="utf-8").strip()):
            return value
    return os.environ.get("PPA_UPDATE_FEED", "")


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


def check_updates(parent, product):
    from queue import Empty, Queue
    from tkinter import messagebox

    feed = saved_feed() or configure_feed(parent)
    if not feed:
        return
    queue = Queue()

    def request():
        try:
            queue.put((available_update(feed, product), None))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            queue.put((None, str(exc)))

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
        else:
            version, url, digest = result
            if messagebox.askyesno("Update available", f"Version {version} is available. Open its download?\n\n"
                                   f"SHA-256\n{digest}", parent=parent):
                webbrowser.open(url)

    threading.Thread(target=request, daemon=True).start()
    parent.after(100, show)
