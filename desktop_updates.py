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
from pathlib import Path

from desktop_geometry import center_dialog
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


def install_update(parent, product, result, on_failure=None):
    """Download, verify and stage `result`, then hand over to the installer and close."""
    from queue import Empty, Queue
    from tkinter import Toplevel, messagebox, ttk

    progress = Toplevel(parent)
    progress.title("Updating TrialFleet")
    progress.transient(parent)
    progress.grab_set()
    progress.protocol("WM_DELETE_WINDOW", lambda: None)
    step = ttk.Label(progress, padding=18, text=f"Preparing v{result.version}…", width=43)
    step.pack()
    bar = ttk.Progressbar(progress, mode="indeterminate", maximum=100, length=320)
    bar.pack(padx=18, pady=(0, 18))
    bar.start(100)
    center_dialog(progress, parent)
    outcomes = Queue()
    updates = Queue()

    def prepare():
        try:
            stage = stage_package(result, product, Path(sys.executable).resolve().parent, open_url, os.name == "nt",
                                  progress=lambda phase, read=0, total=0: updates.put((phase, read, total)))
            outcomes.put((stage, None))
        except Exception as exc:
            outcomes.put((None, str(exc)))

    def finish():
        latest = None
        while not updates.empty():
            latest = updates.get_nowait()
        if latest:
            phase, count, total = latest
            if total:
                bar.stop()
                value = 100 * count // total
                bar.configure(mode="determinate", value=value)
                step.configure(text=f"Downloading v{result.version}  •  {value}%")
            else:
                if str(bar["mode"]) != "indeterminate":
                    bar.configure(mode="indeterminate", value=0)
                    bar.start(100)
                step.configure(text=phase)
        try:
            stage, problem = outcomes.get_nowait()
        except Empty:
            parent.after(100, finish)
            return
        bar.stop()
        progress.destroy()
        if not problem:
            try:
                handoff(stage, product, show_progress=True)
            except (OSError, ValueError, RuntimeError) as exc:
                problem = str(exc)
        if problem:
            messagebox.showerror("Update failed", problem, parent=parent)
            if on_failure:
                on_failure(problem)
            return
        parent.destroy()

    threading.Thread(target=prepare, daemon=True).start()
    parent.after(100, finish)


def require_latest(parent, product, data_paths=lambda: (), then=lambda: None, can_update=lambda: True):
    """Check the release feed once at startup; a newer version must be installed before the app is used.

    Packaged apps with a feed and trusted key only. If the feed cannot be reached the app keeps working,
    since an offline machine cannot update anyway.
    """
    from queue import Empty, Queue
    from tkinter import Toplevel, messagebox, ttk

    failure = os.environ.pop("TRIALFLEET_UPDATE_FAILURE", "")
    feed, key = saved_feed(), trusted_key()
    if not (FROZEN and feed and key):
        then()
        return
    replies = Queue()

    def request():
        try:
            replies.put(release_candidate(feed, product, public_key=key))
        except (OSError, ValueError, KeyError, TypeError, ImportError):
            replies.put(None)

    def ask():
        try:
            result = replies.get_nowait()
        except Empty:
            parent.after(150, ask)
            return
        if not result:
            if failure:
                messagebox.showerror("Update failed", failure, parent=parent)
            then()
            return
        data_inside = not data_outside_installation(*data_paths())
        if data_inside and product != "worker":
            messagebox.showwarning("Update available", f"Version {result.version} is available, but some of your "
                                   "data is stored inside the app folder, which an update replaces. Move it to "
                                   "another folder, then reopen the app to update.", parent=parent)
            then()
            return
        if not can_update():
            messagebox.showinfo("Update available", "Stop the Worker after its trials finish, then reopen "
                                "the app to install the update.", parent=parent)
            then()
            return
        dialog = Toplevel(parent)
        dialog.title("Update required")
        dialog.transient(parent)
        dialog.resizable(False, False)
        panel = ttk.Frame(dialog, padding=22)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, text=f"TrialFleet {result.version} is available", style="Title.TLabel").pack(anchor="w")
        description = (
            "TrialFleet will back up this installation, replace the app files, then restore your run data "
            "and other user files to the same paths before restarting."
            if data_inside else "It downloads, checks its signature and restarts the app. Your campaigns, "
            "results and workers are kept."
        )
        ttk.Label(panel, wraplength=420, justify="left", text=f"You have version {VERSION}. {description}"
                  ).pack(anchor="w", pady=(8, 16))
        if failure:
            ttk.Label(panel, wraplength=420, justify="left", text=failure).pack(anchor="w", pady=(0, 16))
        row = ttk.Frame(panel)
        row.pack(fill="x")

        def update():
            if not can_update():
                messagebox.showinfo("Update available", "Finish any active trials and stop the Worker "
                                    "before updating.", parent=dialog)
                return
            dialog.destroy()
            install_update(parent, product, result, on_failure=lambda _problem: parent.destroy())

        ttk.Button(row, text="Move data and update" if data_inside else "Update now",
                   style="Primary.TButton", command=update).pack(side="left")
        ttk.Button(row, text="Quit", command=parent.destroy).pack(side="left", padx=8)
        dialog.protocol("WM_DELETE_WINDOW", parent.destroy)
        center_dialog(dialog, parent)
        dialog.grab_set()
        dialog.focus_set()

    threading.Thread(target=request, daemon=True).start()
    parent.after(150, ask)
