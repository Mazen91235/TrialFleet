"""Example evaluator for the accelerator course flow."""
import hashlib
import importlib.util
import inspect
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import traceback
from pathlib import Path

def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write(path, value):
    pending = path.with_suffix(".tmp")
    with pending.open("w", encoding="utf-8") as file:
        json.dump(value, file, allow_nan=False, indent=2)
        file.flush()
        os.fsync(file.fileno())
    pending.replace(path)

PDK_REVISION = "8afc8346a57fe1ab7934ba5a6056ea8b43078e71"
SOURCE = ("rtl", "config", "model", "scripts", "tb", "tests", "run.py", "collect.py", "results.csv")
PPA_KEYS = ("time_ms", "area_mm2", "energy_uJ")
# Run folders the project FAQ leaves out of final/; they are large and not needed to adopt a result.
ARTIFACT_EXCLUDED = ("odb", "mag", "mag_gds", "klayout_gds")
# The Coordinator closes an artifact upload at its cap (512 MB by default), which fails the attempt.
ARTIFACT_LIMIT = 448 * 1024**2
ARTIFACT_CORE = ("metrics.json", "metrics.csv", "nl", "pnl", "sdc", "gds", "lef", "spef")
MIN_FREE_DISK = 12 * 1024**3


class EnvironmentError(RuntimeError):
    pass


def git(repo, *args, **options):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, **options)


def ppa_settings(params):
    limits = {"CLOCK_PERIOD": (10, 40), "PL_TARGET_DENSITY_PCT": (25, 75),
              "GRT_ADJUSTMENT": (0, 0.8), "DESIGN_REPAIR_MAX_WIRE_LENGTH": (300, 900)}
    overrides = {}
    for name, value in params.items():
        if name in limits and type(value) in (int, float) and limits[name][0] <= value <= limits[name][1]:
            overrides[name] = value
        elif name == "SYNTH_STRATEGY" and value == "default":
            continue
        elif name == "SYNTH_STRATEGY" and value in ("AREA 0", "AREA 1", "DELAY 0", "DELAY 1"):
            overrides[name] = value
        elif name == "geometry" and value in ("baseline", "compact", "wide"):
            width_scale, height_scale = {"baseline": (1, 1), "compact": (0.975, 0.94),
                                         "wide": (1.05, 1)}[value]
            overrides["DIE_AREA"] = [0, 0, round(1200 * width_scale), round(1400 * height_scale)]
        else:
            raise ValueError(f"Unsupported PPA input {name}={value!r}")
    return overrides


def tools():
    if not sys.platform.startswith("linux"):
        raise EnvironmentError("Use Linux, including WSL2, for the PPA evaluator")
    pdk = os.environ.get("AGENT_PDK_ROOT") or os.environ.get("PDK_ROOT")
    root = Path(pdk).expanduser().resolve() if pdk else (
        Path.home() / ".ciel" / "ciel" / "sky130" / "versions" / PDK_REVISION)
    if root.name == "sky130A":
        root = root.parent
    if PDK_REVISION not in root.parts or not (root / "sky130A" / "libs.ref").is_dir():
        raise EnvironmentError(f"Set AGENT_PDK_ROOT to the Ciel {PDK_REVISION} directory containing sky130A")
    repo = Path(os.environ.get("AGENT_PPA_REPO", "")).expanduser().resolve()
    if not (repo / "run.py").is_file():
        raise EnvironmentError("Set AGENT_PPA_REPO to the accelerator clone")
    shell = Path(os.environ.get("LIBRELANE_SHELL", "~/librelane/shell.nix")).expanduser()

    def lane(args):
        argv = ["librelane", *args]
        if shutil.which("librelane"):
            return argv
        if shutil.which("nix-shell") and shell.is_file():
            return ["nix-shell", str(shell), "--run", shlex.join(argv)]
        raise EnvironmentError("LibreLane is unavailable. Set LIBRELANE_SHELL or add librelane to PATH")

    def output(cmd):
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if result.returncode:
            detail = (result.stderr or result.stdout).strip()[-4000:]
            raise EnvironmentError(f"{shlex.join(cmd)} exited with status {result.returncode}" +
                                   (f":\n{detail}" if detail else ""))
        return result.stdout + result.stderr

    try:
        lane_version = output(lane(["--version"]))
        if not re.search(r"\bv?3\.0\.14\b", lane_version):
            raise EnvironmentError(f"Expected LibreLane 3.0.14, got {lane_version.strip()}")
        # The simulator runs outside the nix shell and uses the same resolver as run.py.
        spec = importlib.util.spec_from_file_location("course_icarus", repo / "scripts" / "icarus.py")
        simulator = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(simulator)
        iverilog, vvp = simulator.find_icarus()
        for executable in (iverilog, vvp):
            if not re.search(r"\bversion\s+12\.", output([executable, "-V"]), re.IGNORECASE):
                raise EnvironmentError(f"Expected Icarus 12 for {executable}")
    except (OSError, subprocess.SubprocessError, SystemExit) as exc:
        raise EnvironmentError(str(exc)) from exc
    env = dict(os.environ, PDK_ROOT=str(root), IVERILOG=iverilog, VVP=vvp, PYTHONUNBUFFERED="1")
    identity = {"librelane": "3.0.14", "iverilog": "12", "pdk": PDK_REVISION}
    return repo, root, env, lane, identity


def course_python():
    python = shutil.which("python3") if getattr(sys, "frozen", False) else sys.executable
    if not python:
        raise EnvironmentError("Install Python 3 on the Linux PPA worker")
    return python


def preflight(revision):
    repo, root, env, lane, identity = tools()
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise EnvironmentError("Campaign requires a pinned 40-character Git commit")
    try:
        git(repo, "cat-file", "-e", revision + "^{commit}")
        # Help is also a quick compatibility check for the explicitly selected PDK.
        help_text = subprocess.check_output(lane(["--help"]), text=True, timeout=180)
        for option in ("--manual-pdk", "--pdk-root", "--run-tag"):
            if option not in help_text:
                raise EnvironmentError(f"LibreLane is missing {option}")
    except (OSError, subprocess.SubprocessError) as exc:
        raise EnvironmentError(f"Source revision or flow command unavailable: {exc}") from exc
    print(f"Preflight passed for {revision} using {root}", flush=True)
    return repo, root, env, lane, identity


def report(status, reason):
    print(reason, flush=True)
    return {"status": status, "reason": reason}


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def oom_counter():
    for line in Path("/proc/self/cgroup").read_text().splitlines():
        if line.startswith("0::"):
            location = Path("/sys/fs/cgroup") / line[3:].lstrip("/") / "memory.events"
            if not location.is_file():
                location = Path("/sys/fs/cgroup/memory.events")
            if location.is_file():
                return int(dict(line.split() for line in location.read_text().splitlines())["oom_kill"])
    return None


def stage_source(repo, revision, folder):
    source = folder / "source"
    source.mkdir()
    archive = folder / "source.tar"
    git(repo, "archive", "--output", str(archive), revision, "--", *SOURCE)
    with tarfile.open(archive) as file:
        file.extractall(source, filter="data")
    archive.unlink()
    spec = importlib.util.spec_from_file_location("course_run", source / "run.py")
    course = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(course)
    return source, course


def reference_cycle_reader(course):
    """Select the base workload with either version of the accelerator's API."""
    reader = course.ref_cycles
    signature = inspect.signature(reader)
    options = {"overlapped": False} if "overlapped" in signature.parameters else {}
    try:
        signature.bind(False, **options)
    except TypeError as exc:
        raise EnvironmentError(f"Unsupported accelerator reference-cycle API: {signature}") from exc
    return lambda: reader(False, **options)


def course_call(what, function, *args):
    """Call into run.py; its fail() exits, which must become a reported result, not a lost run."""
    try:
        return function(*args)
    except SystemExit as exc:
        raise ValueError(f"{what} stopped: {exc.code}") from None
    except (OSError, LookupError, TypeError, ValueError) as exc:
        raise ValueError(f"{what} failed: {type(exc).__name__}: {exc}") from None


def ppa_metrics(course, metrics, cycles, objectives=PPA_KEYS):
    result = course_call("PPA calculation", course.ppa, metrics, cycles)
    if not isinstance(result, dict):
        raise ValueError(f"PPA calculation returned {type(result).__name__}")
    missing = [key for key in dict.fromkeys([*PPA_KEYS, *objectives])
               if type(result.get(key)) not in (int, float) or not math.isfinite(result[key])]
    if missing:
        raise ValueError("PPA metrics missing or not finite: " + ", ".join(missing))
    return result


def rehearse(course, metrics, objectives):
    """Exercise every post-flow call on the revision's committed signoff metrics before the flow starts."""
    reference_cycle_reader(course)
    for name in ("flow_checks", "ppa", "clock_period"):
        if not callable(getattr(course, name, None)):
            raise EnvironmentError(f"Accelerator run.py has no {name}()")
    if not isinstance(getattr(course, "TESTS", None), list) or not course.TESTS:
        raise EnvironmentError("Accelerator run.py has no TESTS list")
    checks = course_call("Signoff check", course.flow_checks, dict(metrics))
    if not (isinstance(checks, tuple) and len(checks) == 2 and isinstance(checks[0], dict)):
        raise EnvironmentError("Accelerator flow_checks() returns an unexpected value")
    if "CLOCK_PERIOD" not in metrics:
        metrics = dict(metrics, CLOCK_PERIOD=25)
    try:
        ppa_metrics(course, metrics, [1, 1], objectives)
    except ValueError as exc:
        raise EnvironmentError(f"PPA rehearsal on the committed metrics failed: {exc}") from None


def committed_metrics(repo, revision, course):
    """The revision's signoff metrics, or a representative set when it has none to read."""
    try:
        metrics = json.loads(git(repo, "show", f"{revision}:final/metrics.json",
                                 capture_output=True, timeout=60).stdout)
        if isinstance(metrics, dict):
            return metrics
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    corner = getattr(course, "NOM_TT", "nom_tt_025C_1v80")
    print("Revision has no readable final/metrics.json; rehearsing PPA on sample metrics", flush=True)
    return {"CLOCK_PERIOD": 25, f"timing__setup__ws__corner:{corner}": 1.0, f"timing__hold__ws__corner:{corner}": 0.1,
            "design__instance__area__stdcell": 500000.0, "design__instance__area__macros": 400000.0,
            "power__total": 0.02}


def gls(run, netlist, jobs, cases):
    command = [course_python(), "scripts/sim.py", "--gls", str(netlist)]
    if not run([*command, "--jobs", str(jobs), *cases]):
        return True
    # A loaded machine has made simulations time out before; one quieter retry costs far less than the flow.
    print("Gate-level workload failed; retrying once with fewer parallel jobs", flush=True)
    return not run([*command, "--jobs", str(max(1, int(jobs) // 2)), *cases])


def validate_layout(course, final, period, cases, run, jobs, objectives=PPA_KEYS):
    read_cycles = reference_cycle_reader(course)
    raw = final / "metrics.json"
    metrics = read(raw)
    if period is not None:
        metrics["CLOCK_PERIOD"] = period
    checks, clean = course_call("Signoff check", course.flow_checks, metrics)
    if not clean:
        return dict(report("failed", "Course signoff checks failed"), checks=checks)
    netlist = final / "nl" / "conv_accel.nl.v"
    if not netlist.is_file() or not gls(run, netlist, jobs, cases):
        return dict(report("failed", "Gate-level workload failed"), checks=checks)
    cycles = course_call("Reference cycle count", read_cycles)
    return {"status": "passed", "metrics": ppa_metrics(course, metrics, cycles, objectives), "checks": checks}


def bundle(artifact, final, files, excluded):
    def skip(info):
        top = info.name.split("/")[1] if info.name.count("/") else ""
        return None if top in excluded else info
    with tarfile.open(artifact, "w:gz", dereference=True) as archive:
        archive.add(final, arcname="final", filter=skip)
        for path, name in files:
            archive.add(path, arcname=name)


def package(folder, final, files):
    """Pack the verified run, keeping it under the Coordinator's artifact cap."""
    artifact = folder / "artifact.tar.gz"
    bundle(artifact, final, files, set(ARTIFACT_EXCLUDED))
    if artifact.stat().st_size > ARTIFACT_LIMIT:
        print(f"Artifact is {artifact.stat().st_size >> 20} MB; keeping only the core signoff views", flush=True)
        extra = {child.name for child in final.iterdir() if child.name not in ARTIFACT_CORE}
        bundle(artifact, final, files, set(ARTIFACT_EXCLUDED) | extra)
    if artifact.stat().st_size > ARTIFACT_LIMIT:
        print(f"Core views are still {artifact.stat().st_size >> 20} MB; keeping metrics and netlists", flush=True)
        extra = {child.name for child in final.iterdir() if child.name not in ("metrics.json", "metrics.csv", "nl", "sdc")}
        bundle(artifact, final, files, set(ARTIFACT_EXCLUDED) | extra)
    return artifact


def verify_baseline(revision, final):
    """Replay a small GLS test and the RTL reference cycles against existing signoff metrics."""
    repo, _, env, _, _ = preflight(revision)
    with tempfile.TemporaryDirectory(prefix="agent-baseline-") as folder:
        source, course = stage_source(repo, revision, Path(folder))
        def run(argv):
            return subprocess.call(argv, cwd=source, env=env, timeout=240)

        if run([course_python(), "scripts/sim.py", "--jobs", "1", "tests/ppa"]):
            raise ValueError("Base RTL reference workload failed")
        result = validate_layout(course, final.resolve(), 25, ["tests/public/p1"], run, 1)
        print(json.dumps(result, indent=2))
        if result["status"] != "passed":
            return 1
        expected = {"cycles": 20693, "time_ms": .3598, "area_mm2": .962504, "energy_uJ": 7.016}
        if not all(abs(result["metrics"][key] / value - 1) < .001 for key, value in expected.items()):
            raise ValueError("Base metrics differ from the published p25 reference")
    return 0


def flow_command(root, tag, threads):
    return ["config/config.json", "--manual-pdk", "--pdk-root", str(root), "--run-tag", tag,
            "--hide-progress-bar", "-j", str(threads)]


def smoke_flow(revision):
    repo, root, env, lane, _ = preflight(revision)
    with tempfile.TemporaryDirectory(prefix="agent-flow-smoke-") as folder:
        source, _ = stage_source(repo, revision, Path(folder))
        subprocess.run([course_python(), "scripts/fix_sram_lib.py", "--check"], check=True,
                       cwd=source, env=env, timeout=30)
        command = flow_command(root, "agent_smoke", 2)
        subprocess.run(lane([*command, "--to", "Verilator.Lint"]), check=True,
                       cwd=source, env=env, timeout=90)
    return 0


def ppa(request, folder):
    revision = request["settings"]["revision"]
    overrides = ppa_settings(request["params"])
    repo, root, env, lane, identity = preflight(revision)
    free = shutil.disk_usage(folder).free
    if free < MIN_FREE_DISK:
        return report("environment", f"Worker has {free >> 30} GB free; a PPA run needs {MIN_FREE_DISK >> 30} GB")
    source, course = stage_source(repo, revision, folder)
    objectives = tuple(request.get("objectives") or PPA_KEYS)
    rehearse(course, committed_metrics(repo, revision, course), objectives)
    log = folder / "flow.log"

    def run(argv, captured=False):
        print("$ " + shlex.join(argv), flush=True)
        if not captured:
            return subprocess.call(argv, cwd=source, env=env)
        with log.open("wb") as saved, subprocess.Popen(argv, cwd=source, env=env, stdout=subprocess.PIPE,
                                                      stderr=subprocess.STDOUT) as process:
            for line in process.stdout:
                saved.write(line)
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()
            return process.wait()

    if run([course_python(), "scripts/fix_sram_lib.py"]):
        return report("environment", "Could not prepare the pinned PDK's SRAM libraries")
    verify = request["phase"] == "verify"
    if verify:
        jobs = str(request["threads"])
        before = oom_counter()
        regressions = ([course_python(), "scripts/run_unit.py"],
                       [course_python(), "scripts/sim.py", "--jobs", jobs, *course.TESTS])
        code = 0
        for command in regressions:
            # Unit and RTL runs have failed only under load; retry once before discarding the trial.
            code = run(command) and run(command)
            if code:
                break
        if code:
            after = oom_counter()
            status = "oom" if before is not None and after is not None and after > before else "failed"
            return report(status, "RTL or unit regression failed")
    config = source / "config/config.json"
    configured = read(config)
    configured.update(overrides)
    write(config, configured)
    tag = "ppa_" + request["lease"][:12]
    argv = lane(flow_command(root, tag, request["threads"]))
    before = oom_counter()
    code = run(argv, captured=True)
    run_dir = source / "config" / "runs" / tag
    final = run_dir / "final"
    raw = final / "metrics.json"
    if code or not raw.is_file():
        after = oom_counter()
        with log.open("rb") as f:
            f.seek(max(0, log.stat().st_size - 512 * 1024))
            details = f.read().lower()
        oom = (before is not None and after is not None and after > before and
               (code in (1, 137, -9) or b"killed" in details))
        oom = oom or any(marker in details for marker in (b"out of memory", b"std::bad_alloc", b"enomem"))
        if b"no space left on device" in details:
            return report("environment", "Worker disk exhausted")
        status = "oom" if oom else "failed"
        return report(status, f"LibreLane exited {code}; see worker log")
    cases = course.TESTS if verify else ["tests/ppa"]
    before = oom_counter()
    period = course_call("Clock period", course.clock_period, run_dir) or configured.get("CLOCK_PERIOD")
    result = validate_layout(course, final, period, cases, run, request["threads"], objectives)
    if result["status"] != "passed":
        after = oom_counter()
        if (result.get("reason") == "Gate-level workload failed" and before is not None
                and after is not None and after > before):
            result["status"] = "oom"
        return result
    result.update(validated=verify, settings=configured, overrides=overrides,
                  revision=revision, toolchain=identity, tests=cases)
    if verify:
        ppa_file = folder / "ppa.json"
        write(ppa_file, result)
        files = [(config, "config/config.json"), (ppa_file, "ppa.json")]
        if (run_dir / "resolved.json").is_file():
            files.append((run_dir / "resolved.json", "resolved.json"))
        result["artifact_sha"] = digest(package(folder, final, files))
    return result


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["check-config"]:
        try:
            repo, root, _, _, _ = tools()
            git(repo, "rev-parse", "--verify", "HEAD", stdout=subprocess.DEVNULL)
        except (EnvironmentError, OSError, subprocess.SubprocessError) as exc:
            raise SystemExit(str(exc)) from None
        print(f"Evaluator, accelerator checkout and toolchain passed the check ({root}).", flush=True)
        return
    if len(argv) == 1:
        argv = ["ppa", *argv]
    mode, argument = argv[:2]
    if mode == "preflight":
        preflight(argument)
        raise SystemExit(0)
    if mode == "verify-baseline":
        raise SystemExit(verify_baseline(argument, Path(argv[2])))
    if mode == "smoke-flow":
        raise SystemExit(smoke_flow(argument))
    request_file = Path(argument).resolve()  # git archive runs in the clone, so paths must be absolute
    try:
        result = {"ppa": ppa}[mode](read(request_file), request_file.parent)
    except (EnvironmentError, OSError, subprocess.SubprocessError) as exc:
        result = report("environment", str(exc))
    except (ValueError, KeyError) as exc:
        result = report("failed", str(exc))
    except (Exception, SystemExit) as exc:
        # Any other crash still writes a result, so the Worker reports a reason instead of "Interrupted".
        traceback.print_exc()
        result = report("failed", f"Evaluator error: {type(exc).__name__}: {exc}")
    write(request_file.with_name("result.json"), result)


if __name__ == "__main__":
    main()
