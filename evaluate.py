"""Built-in mock evaluator."""
import hashlib
import sys
import tarfile
import time
from pathlib import Path

from worker import read, write


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def mock(request, folder):
    x = request["params"]["x"]
    y = request["params"]["y"]
    time.sleep(request.get("settings", {}).get("delay", 0.12))
    print(f"Evaluated x={x}, y={y}, phase={request['phase']}", flush=True)
    cost = 1 + (x - 2) ** 2 + (y - 1) ** 2
    metrics = {"cost": cost, "latency": 2 + (x - 2) ** 2 + 2 * (y - 1) ** 2}
    result = {"status": "passed", "validated": request["phase"] == "verify", "metrics": metrics}
    if result["validated"]:
        artifact = folder / "artifact.tar.gz"
        packed = folder / "metrics.json"
        write(packed, metrics)
        with tarfile.open(artifact, "w:gz") as bundle:
            bundle.add(packed, arcname="metrics.json")
        result["artifact_sha"] = digest(artifact)
    return result


def main(argv=None):
    mode, *args = sys.argv[1:] if argv is None else argv
    if mode != "mock":
        from legacy_workloads import run_example_command

        return run_example_command(mode, args)
    request_file = Path(args[0])
    write(request_file.with_name("result.json"), mock(read(request_file), request_file.parent))


if __name__ == "__main__":
    main()
