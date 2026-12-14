# Adapt the Coordinator and Worker to your team

Use this guide when setting up the desktop apps for a new workload. Ask the team for its runnable entry point, the version of the inputs, what to improve, what counts as a correct result, and the available compute. Use those details to build a small reproducible test before launching expensive trials.

## Files to prepare

| File | Who uses it | Purpose |
|---|---|---|
| [campaign.json](../examples/campaign.json) | Coordinator | Declares the adapter, input identity, search space, objectives, budget and resource floors. |
| [worker-test.json](../examples/worker-test.json) | Coordinator | Declares a known request and what counts as a passing worker. Browse for it in **Worker test JSON** or reference it as `qualification` in the campaign. |
| [worker.json](../examples/worker.json) | Worker | Declares the local adapter name and executable arguments. Select **Custom**, then browse for it. Use locally configured paths. |
| [evaluator.py](../examples/evaluator.py) | Worker | Implements the input and output contract below for a small example. Substitute the team's real evaluator. |

Download all four example files to one directory and replace the placeholder script path in `worker.json` with the absolute local path to the evaluator before opening the Worker. Use the full path to Python as the first argument if it is unavailable on PATH. The adapter name in the worker config must equal `adapter` in the campaign. Every worker must have its own approved command, inputs and toolchain installed locally. The coordinator sends request data through leases. Configure and approve executable commands on each worker.

## Campaign structure

- `adapter` names one locally installed evaluator. `settings` is an object for immutable code, input or toolchain identities and any fixed configuration.
- `space` maps parameter names to finite nonempty arrays of choices. Each `seeds` entry supplies one value for every dimension. Use a known-good configuration as a seed.
- `objectives` maps metric names to `direction` (`min` or `max`) and a positive `scale` for comparing runs. Add `positive: true` where zero and negative values are invalid.
- `budget` counts logical optimization trials. `attempts` controls retries. `seconds` and `verify_seconds` bound evaluator execution time. Set `memory_mb`, `disk_mb`, and optionally `gpu_memory_mb` for scheduling. `require_artifact` enforces verified uploads. Use `screen: false` for direct full verification.
- Reference your test JSON with `qualification`, relative to the campaign file, or select it in the Coordinator launcher. A launcher selection takes precedence.
- The optional local Python policy exposes `propose(campaign, trials, now, candidates)`. It returns `(parameters, phase)` or `None`. Candidates are fingerprint and parameter pairs. Keep proposals inside the space and budget. The default search works without a custom policy.

Use a new results database when the campaign definition or policy changes. Reuse the same worker registry for stable enrollments and credentials. A device's passing test is reusable when the adapter and qualification specification are identical, even when the optimization project's pinned revision changes.

## Worker-test structure

Choose a fixture with a known answer and genuine coverage of the worker environment. `params` and `settings` become the qualification request. `threads`, `timeout_seconds`, `memory_mb`, `disk_mb`, and `gpu_memory_mb` can specify resources independently of the optimization jobs. Qualification runs in the `verify` phase with `qualification: true` in the request.

Include at least one pass/fail check. Checks are combined with AND:

- `exact_metrics` maps metric names to expected JSON scalar values.
- `relative_metrics` maps metric names to nonzero numeric references. The default `tolerance` is 0.001, or 0.1%.
- `metric_bounds` maps numeric metric names to inclusive `min`, `max`, or both.
- `result_fields` compares top-level result fields, such as a toolchain identity or an expected test summary.
- A pass requires `status: "passed"` and `validated: true`. Qualification requires an integrity-checked artifact unless the test explicitly sets `require_artifact: false`.

Start just the selected worker, click **Test worker**, and inspect its logs and comparison. Test an intentionally failing fixture before enabling optimization. Keep a new team project’s tests separate from the bundled course PPA fixtures.

## Evaluator contract

The worker starts the trusted local command with the absolute path to `request.json` as its final argument. The current directory is the attempt spool. Requests include `params`, `settings`, `phase`, `qualification` when applicable, `threads`, and `timeout`. Treat input values as data and pass them through structured arguments. Return numeric finite optimization metrics and produce reliable logs on stdout or stderr.

Write `result.json` next to the request atomically. Set `status` to `passed`, `failed`, `oom`, `timeout`, `environment`, or `interrupted`. Include a `reason` on failure. Passing evaluations return `metrics`. Mark a full verification as `validated: true` only after its correctness assertions pass. If required, write `artifact.tar.gz` and include its `artifact_sha` as a SHA-256 hex digest.

Start with one short qualification and one successful optimization trial. Verify result display, failure diagnosis, artifact export and restart behavior. For ML, keep held-out test data out of trial selection and evaluate the chosen setup against it at the end.
