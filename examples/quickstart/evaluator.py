"""A deterministic sample evaluator for the generic desktop workflow."""
import json
import sys
from pathlib import Path

request_path = Path(sys.argv[-1])
request = json.loads(request_path.read_text(encoding="utf-8"))
value = request["params"]["value"]
target = request["settings"]["target"]
fixture = request["settings"]["fixture"]
if type(value) is not int or type(target) is not int or fixture != "square-v1":
    raise ValueError("Expected the square-v1 fixture and integer inputs")
metrics = {"squared": value * value, "error": abs(value - target)}
print(f"Computed {metrics} for {value=} and {target=}", flush=True)
pending = request_path.with_name("result.pending")
pending.write_text(json.dumps({"status": "passed", "metrics": metrics,
                               "fixture": fixture, "validated": request["phase"] == "verify"}),
                   encoding="utf-8")
pending.replace(request_path.with_name("result.json"))
