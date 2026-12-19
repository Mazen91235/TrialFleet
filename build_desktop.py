"""Build native desktop archives and assemble the release download site."""
import argparse
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import urllib.parse
from pathlib import Path

from desktop_updates import VERSION, platform_id, validate_url
from update_install import INSTALL_INVENTORY
from legacy_workloads import LEGACY_EVALUATOR
from release_keys import generate_key_pair, sign_release

ROOT = Path(__file__).resolve().parent
BUILDS = ROOT / ".build"
DIST = ROOT / "dist"
SOURCE_FILES = ("worker.py", "evaluate.py", "protocol.py", "telemetry.py", "desktop_runtime.py", "runtime_config.py",
                "rendezvous.py", "worker_preflight.py", "reporting.py",
                "legacy_workloads.py")


def freeze(name, script, destination, *, windowed=False):
    command = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--onedir", "--noupx",
               "--name", name, "--paths", str(ROOT), "--distpath", str(destination),
               "--workpath", str(destination.parent / "work"), "--specpath", str(destination.parent / "spec")]
    if windowed:
        command += ["--windowed", "--add-data", f"{ROOT / 'VERSION'}:.",
                    "--add-data", f"{ROOT / 'campaigns'}:campaigns"]
        discovery = ROOT / "rendezvous-url.txt"
        if name == "trialfleet-coordinator" and discovery.is_file():
            command += ["--add-data", f"{discovery}:."]
    else:
        command += ["--add-data", f"{ROOT / LEGACY_EVALUATOR}:{LEGACY_EVALUATOR.parent.as_posix()}"]
    subprocess.run([*command, str(ROOT / script)], cwd=ROOT, check=True)


def native(feed, public_key=None):
    target = platform_id()
    if not target.startswith(("linux-", "windows-")):
        raise ValueError(f"Unsupported build target: {target}")
    working = BUILDS / target / "bundles"
    destination = DIST / target
    destination.mkdir(parents=True, exist_ok=True)
    freeze("worker-engine", "worker_engine.py", working)
    packages = []
    for product in ("coordinator", "worker"):
        name = f"trialfleet-{product}"
        freeze(name, f"{product}_app.py", working, windowed=True)
        bundle = working / name
        shutil.copytree(working / "worker-engine", bundle / "engine" / "worker-engine")
        if feed:
            (bundle / "_internal" / "update-feed.txt").write_text(feed + "\n", encoding="utf-8")
        if public_key:
            shutil.copy2(public_key, bundle / "_internal" / "release-public.pem")
        if product == "worker":
            source = bundle / "_internal" / "worker-source"
            source.mkdir()
            for file in SOURCE_FILES:
                shutil.copy2(ROOT / file, source)
            (source / LEGACY_EVALUATOR.parent).mkdir(parents=True)
            shutil.copy2(ROOT / LEGACY_EVALUATOR, source / LEGACY_EVALUATOR)
            paths = sorted(path.relative_to(bundle).as_posix() for path in bundle.rglob("*"))
            (bundle / INSTALL_INVENTORY).write_text(json.dumps(paths) + "\n", encoding="utf-8")
        archive = Path(shutil.make_archive(str(destination / f"{name}-{VERSION}-{target}"),
                                          "zip" if os.name == "nt" else "gztar",
                                          root_dir=working, base_dir=name))
        with archive.open("rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()
        packages.append({"app": product, "platform": target, "url": archive.name,
                         "size": archive.stat().st_size, "sha256": digest})
    (destination / "packages.json").write_text(json.dumps({"version": VERSION, "downloads": packages}, indent=2)
                                              + "\n", encoding="utf-8")


def copy_site_content(target):
    """Copy the static pages plus the example campaigns, SDK and benchmark charts they link to."""
    shutil.copytree(ROOT / "site", target, dirs_exist_ok=True)
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "worker.local.json")
    shutil.copytree(ROOT / "examples", target / "examples", dirs_exist_ok=True, ignore=ignore)
    shutil.copy2(ROOT / "trialfleet_sdk.py", target / "examples" / "trialfleet_sdk.py")
    charts = ROOT / "docs" / "benchmarks"
    if charts.is_dir():
        shutil.copytree(charts, target / "benchmarks", dirs_exist_ok=True)


def website(inputs, target, asset_urls=None, signing_key=None):
    target.mkdir(parents=True, exist_ok=True)
    assets = target / "downloads"
    assets.mkdir(exist_ok=True)
    downloads = []
    seen = set()
    asset_urls = json.loads(asset_urls.read_text(encoding="utf-8")) if asset_urls else {}
    used_urls = set()
    for entry in inputs:
        manifest = json.loads(entry.read_text(encoding="utf-8"))
        if manifest["version"] != VERSION:
            raise ValueError(f"Package manifest version differs from {VERSION}: {entry}")
        for row in manifest["downloads"]:
            name = row["url"]
            key = row["app"], row["platform"]
            if name != Path(name).name or key in seen:
                raise ValueError(f"Duplicate or invalid package: {name}")
            seen.add(key)
            path = entry.parent / name
            with path.open("rb") as file:
                digest = hashlib.file_digest(file, "sha256").hexdigest()
            if digest != row["sha256"] or path.stat().st_size != row["size"]:
                raise ValueError(f"Package size or checksum mismatch: {path}")
            if name in asset_urls:
                url = validate_url(asset_urls[name])
                address = urllib.parse.urlsplit(url)
                if address.hostname == "drive.google.com" and address.path.startswith(("/file/", "/drive/")):
                    raise ValueError(f"Use a direct Drive download link for {name}, not the preview page")
                used_urls.add(name)
            else:
                shutil.copy2(path, assets / name)
                url = f"downloads/{name}"
            downloads.append(dict(row, url=url))
    if asset_urls.keys() - used_urls:
        raise ValueError(f"Unmatched asset URLs: {', '.join(sorted(asset_urls.keys() - used_urls))}")
    if not downloads:
        raise ValueError("Build the desktop packages before assembling the site")
    copy_site_content(target)
    release = {"version": VERSION, "downloads": sorted(downloads, key=lambda row: (row["platform"], row["app"]))}
    data = (json.dumps(release, indent=2) + "\n").encode()
    (target / "releases.json").write_bytes(data)
    signature = target / "releases.json.sig"
    if signing_key:
        signature.write_bytes(base64.b64encode(sign_release(signing_key, data)) + b"\n")
    elif signature.exists():
        signature.unlink()
    (target / "release-data.js").write_text("window.TRIALFLEET_RELEASE = " + json.dumps(release) + ";\n", encoding="utf-8")
    print(f"Download site: {target / 'index.html'}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    build = modes.add_parser("native")
    build.add_argument("--feed", help="HTTPS URL of the published releases.json")
    build.add_argument("--public-key", type=Path, help="Ed25519 public release verification key")
    site = modes.add_parser("site")
    site.add_argument("--input", type=Path, action="append", help="Path to a native packages.json, repeat as needed")
    site.add_argument("--output", type=Path, default=DIST / "site")
    site.add_argument("--asset-urls", type=Path, help="Map package filenames to direct HTTPS download URLs")
    site.add_argument("--signing-key", type=Path, help="Private Ed25519 release signing key")
    keys = modes.add_parser("keys")
    keys.add_argument("--private-key", type=Path, required=True)
    keys.add_argument("--public-key", type=Path, required=True)
    args = parser.parse_args()
    if args.mode == "native":
        native(validate_url(args.feed) if args.feed else "", args.public_key)
    elif args.mode == "site":
        website(args.input or sorted(DIST.glob("*/packages.json")), args.output, args.asset_urls, args.signing_key)
    else:
        generate_key_pair(args.private_key, args.public_key)


if __name__ == "__main__":
    main()
