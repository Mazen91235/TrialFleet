"""Build native desktop archives and assemble the release download site."""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from desktop_updates import VERSION, platform_id, validate_url

ROOT = Path(__file__).resolve().parent
BUILDS = ROOT / ".build"
DIST = ROOT / "dist"
SOURCE_FILES = ("worker.py", "evaluate.py", "protocol.py", "telemetry.py", "desktop_runtime.py")


def freeze(name, script, destination, *, windowed=False):
    command = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--onedir", "--noupx",
               "--name", name, "--paths", str(ROOT), "--distpath", str(destination),
               "--workpath", str(destination.parent / "work"), "--specpath", str(destination.parent / "spec")]
    if windowed:
        command += ["--windowed", "--add-data", f"{ROOT / 'VERSION'}:.",
                    "--add-data", f"{ROOT / 'campaigns'}:campaigns"]
    subprocess.run([*command, str(ROOT / script)], cwd=ROOT, check=True)


def native(feed):
    target = platform_id()
    if not target.startswith(("linux-", "windows-")):
        raise ValueError(f"Unsupported build target: {target}")
    working = BUILDS / target / "bundles"
    destination = DIST / target
    destination.mkdir(parents=True, exist_ok=True)
    freeze("worker-engine", "worker_engine.py", working)
    packages = []
    for product in ("coordinator", "worker"):
        name = f"ppa-{product}"
        freeze(name, f"{product}_app.py", working, windowed=True)
        bundle = working / name
        shutil.copytree(working / "worker-engine", bundle / "engine" / "worker-engine")
        if feed:
            (bundle / "_internal" / "update-feed.txt").write_text(feed + "\n", encoding="utf-8")
        if product == "worker" and os.name == "nt":
            source = bundle / "_internal" / "worker-source"
            source.mkdir()
            for file in SOURCE_FILES:
                shutil.copy2(ROOT / file, source)
        archive = Path(shutil.make_archive(str(destination / f"{name}-{VERSION}-{target}"),
                                          "zip" if os.name == "nt" else "gztar",
                                          root_dir=working, base_dir=name))
        with archive.open("rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()
        packages.append({"app": product, "platform": target, "url": archive.name,
                         "size": archive.stat().st_size, "sha256": digest})
    (destination / "packages.json").write_text(json.dumps({"version": VERSION, "downloads": packages}, indent=2)
                                              + "\n", encoding="utf-8")


def website(inputs, target):
    target.mkdir(parents=True, exist_ok=True)
    assets = target / "downloads"
    assets.mkdir(exist_ok=True)
    downloads = []
    seen = set()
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
            shutil.copy2(path, assets / name)
            downloads.append(dict(row, url=f"downloads/{name}"))
    if not downloads:
        raise ValueError("Build the desktop packages before assembling the site")
    shutil.copytree(ROOT / "site", target, dirs_exist_ok=True)
    release = {"version": VERSION, "downloads": sorted(downloads, key=lambda row: (row["platform"], row["app"]))}
    (target / "releases.json").write_text(json.dumps(release, indent=2) + "\n", encoding="utf-8")
    (target / "release-data.js").write_text("window.PPA_RELEASE = " + json.dumps(release) + ";\n", encoding="utf-8")
    print(f"Download site: {target / 'index.html'}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    build = modes.add_parser("native")
    build.add_argument("--feed", help="HTTPS URL of the published releases.json")
    site = modes.add_parser("site")
    site.add_argument("--input", type=Path, action="append", help="Path to a native packages.json, repeat as needed")
    site.add_argument("--output", type=Path, default=DIST / "site")
    args = parser.parse_args()
    if args.mode == "native":
        native(validate_url(args.feed) if args.feed else "")
    else:
        website(args.input or sorted(DIST.glob("*/packages.json")), args.output)


if __name__ == "__main__":
    main()
