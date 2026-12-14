"""Write a TrialFleet evaluator in a few lines.

Copy this single file next to your evaluator. It has no dependencies.

    from trialfleet_sdk import Trial, run

    def evaluate(trial: Trial):
        model = train(lr=trial.params["lr"], threads=trial.threads)   # your code
        trial.log(f"trained on GPUs {trial.gpus}")
        if trial.verify:
            trial.check(test_suite_passes(model), "regression tests failed")
            trial.add_artifact("model.pt")
        return {"val_accuracy": evaluate_on_validation(model)}

    if __name__ == "__main__":
        run(evaluate)

The worker starts ``python evaluator.py /path/to/request.json``. ``run`` reads the request,
calls your function, classifies exceptions and writes ``result.json`` atomically:

* the returned dict becomes ``metrics`` (finite numbers);
* ``MemoryError`` and CUDA/allocator out-of-memory messages become ``oom``, so the
  coordinator lowers that worker's parallelism and retries;
* ``trial.environment(reason)`` reports a broken machine (missing tool, dataset or driver);
* ``trial.fail(reason)`` or a failed ``trial.check`` reports an incorrect configuration;
* any other exception becomes ``failed`` with its message.
"""
import hashlib
import json
import os
import sys
import tarfile
import traceback
from pathlib import Path

OOM_MARKERS = ("out of memory", "cuda error: out of memory", "cublas_status_alloc_failed",
               "std::bad_alloc", "cannot allocate memory", "oom when allocating")


class TrialError(Exception):
    def __init__(self, status, reason):
        super().__init__(reason)
        self.status, self.reason = status, reason


class Trial:
    """One leased evaluation request."""

    def __init__(self, request_path):
        self.request_path = Path(request_path).resolve()
        self.folder = self.request_path.parent
        self.request = json.loads(self.request_path.read_text(encoding="utf-8"))
        self.params = self.request["params"]
        self.settings = self.request.get("settings", {})
        self.phase = self.request.get("phase", "verify")
        self.threads = self.request.get("threads", 1)
        self.timeout = self.request.get("timeout")
        self.gpus = self.request.get("gpu_ids", [])
        self.qualification = bool(self.request.get("qualification"))
        self.extra = {}
        self._artifacts = []

    @property
    def verify(self):
        """True for full verification runs. Screening runs can skip expensive checks."""
        return self.phase == "verify"

    def log(self, message):
        print(message, flush=True)

    def fail(self, reason):
        raise TrialError("failed", reason)

    def environment(self, reason):
        raise TrialError("environment", reason)

    def check(self, condition, reason):
        if not condition:
            self.fail(reason)

    def add_artifact(self, path, name=None):
        """Include a file or folder in the verified artifact uploaded to the coordinator."""
        path = Path(path)
        if not path.is_absolute():
            path = self.folder / path
        if not path.exists():
            raise FileNotFoundError(path)
        self._artifacts.append((path, name or path.name))

    def report(self, **fields):
        """Attach extra top-level result fields, such as a toolchain or dataset identity."""
        self.extra.update(fields)


def _write(path, data):
    pending = path.with_suffix(".pending")
    pending.write_text(json.dumps(data, allow_nan=False, indent=2), encoding="utf-8")
    os.replace(pending, path)


def _finite_metrics(metrics):
    if not isinstance(metrics, dict) or not metrics:
        raise TrialError("failed", "The evaluator must return a non-empty dict of metrics")
    clean = {}
    for name, value in metrics.items():
        if hasattr(value, "item"):
            value = value.item()  # NumPy and PyTorch scalars
        if type(value) not in (int, float) or value != value or value in (float("inf"), float("-inf")):
            raise TrialError("failed", f"Metric {name} is not a finite number: {value!r}")
        clean[str(name)] = value
    return clean


def run(evaluate, argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        raise SystemExit("usage: evaluator.py /path/to/request.json")
    trial = Trial(argv[-1])
    result_path = trial.folder / "result.json"
    try:
        metrics = _finite_metrics(evaluate(trial))
        result = dict(trial.extra, status="passed", metrics=metrics, validated=trial.verify)
        if trial._artifacts:
            artifact = trial.folder / "artifact.tar.gz"
            with tarfile.open(artifact, "w:gz") as bundle:
                for path, name in trial._artifacts:
                    bundle.add(path, arcname=name)
            with artifact.open("rb") as file:
                result["artifact_sha"] = hashlib.file_digest(file, "sha256").hexdigest()
    except TrialError as exc:
        result = dict(trial.extra, status=exc.status, reason=exc.reason)
    except MemoryError:
        result = dict(trial.extra, status="oom", reason="MemoryError")
    except Exception as exc:  # noqa: BLE001 - every failure must still produce a result
        text = f"{type(exc).__name__}: {exc}"
        traceback.print_exc()
        status = "oom" if any(marker in text.lower() for marker in OOM_MARKERS) else "failed"
        result = dict(trial.extra, status=status, reason=text[:2000])
    _write(result_path, result)
    print(f"Result: {result['status']}" + (f" ({result.get('reason')})" if result.get("reason") else ""), flush=True)
    return result
