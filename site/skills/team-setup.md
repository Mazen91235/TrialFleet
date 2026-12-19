# Adapt TrialFleet to your team's project

Give this guide to your coding assistant together with your repository. TrialFleet fits any workload whose runs are independent and produce numeric results: ML and DL training on CPU or GPU, chip-design flows, simulations, compiler or runtime flags, and so on. Use this guide when setting up the desktop apps for a new workload. Ask the team for its runnable entry point, the version of the inputs, what to improve, what counts as a correct result, and the available compute. Use those details to build a small reproducible test before launching expensive trials.

## Files to prepare

| File | Who uses it | Purpose |
|---|---|---|
| [campaign.json](../examples/quickstart/campaign.json) | Coordinator | Declares the adapter, input identity, search space, objectives, budget and resource floors. |
| [worker-test.json](../examples/quickstart/worker-test.json) | Coordinator | Declares a known request and what counts as a passing worker. Browse for it in **Worker test JSON** or reference it as `qualification` in the campaign. |
| [worker.json](../examples/quickstart/worker.json) | Worker | Declares the local adapter name and executable arguments. Select **Custom**, then browse for it. Use locally configured paths. |
| [evaluator.py](../examples/quickstart/evaluator.py) | Worker | Implements the input and output contract below for a small example. Substitute the team's real evaluator. |

See [ml-pytorch](../examples/ml-pytorch/campaign.json) for GPU training or [vlsi-ppa](https://github.com/Mazen91235/TrialFleet/tree/main/examples/vlsi-ppa) for chip design. Python evaluators can use [trialfleet_sdk.py](../examples/trialfleet_sdk.py), which handles the contract below.

Download all four example files to one directory and replace the placeholder script path in `worker.json` with the absolute local path to the evaluator before opening the Worker. Use the full path to Python as the first argument if it is unavailable on PATH. The adapter name in the worker config must equal `adapter` in the campaign. Every worker must have its own approved command, inputs and toolchain installed locally. The coordinator sends request data through leases. Configure and approve executable commands on each worker.

## Campaign structure

- `adapter` names one locally installed evaluator. `settings` is an object for immutable code, input or toolchain identities and any fixed configuration.
- `space` maps each parameter name to either a nonempty array of choices or a typed range: `{"type": "int", "low": 1, "high": 64, "step": 1, "log": false}` or `{"type": "float", "low": 1e-5, "high": 0.1, "log": true}`. Use `log: true` for quantities that span orders of magnitude, such as learning rates. Ranges may make the space too large to enumerate, and the default search handles that. Each `seeds` entry supplies one value for every dimension. Use a known-good configuration as a seed.
- `objectives` maps metric names to `direction` (`min` or `max`) and a positive `scale`, which is the size of change that matters. An optional `weight` (default 1) sets each objective's share of the single score used to rank results; the full Pareto front is kept as well. Add `positive: true` where zero and negative values are invalid.
- `constraints` maps metric names to inclusive `min` and/or `max`. A result outside them counts as a failed trial, and the search learns to avoid that region.
- `score_label` and `score_metric` are optional. They set the title and the metric of the headline card in the coordinator app, for example `"Best val accuracy"` and `"val_accuracy"`. Without them the card is titled "Best score" and shows the heaviest objective. When several objectives share the top weight, it becomes "Combined vs baseline": how much better the best weighted combination is than the first seed. Every Pareto-optimal trial is listed in the **Trade-offs** tab.
- `policy` is `auto` (default, Bayesian TPE), `tpe`, `random`, `grid` (finite spaces only) or `adaptive` (local search). The optional `search` object tunes TPE: `startup`, `explore`, `gamma` and `local`.
- `gpus` is the number of GPUs each trial needs. Workers started with `--gpus 0,1` give each trial its own devices through `CUDA_VISIBLE_DEVICES`, `HIP_VISIBLE_DEVICES` and `TRIALFLEET_GPUS`, and only take trials they can place.
- `budget` counts logical optimization trials. `attempts` controls retries. `seconds` and `verify_seconds` bound evaluator execution time. Set `memory_mb`, `disk_mb`, and optionally `gpu_memory_mb` for scheduling. `require_artifact` enforces verified uploads. Use `screen: false` for direct full verification.
- `baseline_metrics` supplies the objective values for the dashboard's percentage comparison. If omitted, the dashboard uses the expected worker-test metrics when they cover every objective, then the first verified seed. Objective scales still determine ranking.
- For a finite single-parameter numeric sweep with screening off, `ordered_sweep` can specify the `parameter`, `order` (`ascending` or `descending`), and an explicit `prune_on` rule. A failed evaluator result must match the rule's `reason` and every numeric check in its named evidence `field` before later points are pruned. Supported comparisons are `equals`, `min` (inclusive), and `below` (strict). Use this only when a failure is valid evidence against the remaining settings.
- Reference your test JSON with `qualification`, relative to the campaign file, or select it in the Coordinator launcher. A launcher selection takes precedence.
- The optional local Python policy exposes `propose(campaign, trials, now, candidates)`. It returns `(parameters, phase)` or `None`. Candidates are fingerprint and parameter pairs. Keep proposals inside the space and budget. The default search works without a custom policy.

Use a new results database when the campaign definition or policy changes. Reuse the same worker registry for stable enrollments and credentials. A device's passing test is reusable when the adapter and qualification specification are identical, even when the optimization project's pinned revision changes.

Internet Workers enrolled with a discovery-enabled code find the Coordinator automatically when its tunnel address changes. Keep the results database and its matching discovery key together when reopening the campaign, and keep each Worker’s spool in place so pending uploads can resume. Workers with older codes need one discovery-enabled code from **Reconfigure** on the existing device. Use **Reconfigure** for address changes in direct connection mode as well. **Removed devices → Delete** permanently erases Coordinator evidence from linked campaigns and refuses to delete a device that produced any historical best run.

## Worker-test structure

Choose a fixture with a known answer and genuine coverage of the worker environment. `params` and `settings` become the qualification request. `threads`, `timeout_seconds`, `memory_mb`, `disk_mb`, and `gpu_memory_mb` can specify resources independently of the optimization jobs. Qualification runs in the `verify` phase with `qualification: true` in the request.

Include at least one pass/fail check. Checks are combined with AND:

- `exact_metrics` maps metric names to expected JSON scalar values.
- `relative_metrics` maps metric names to nonzero numeric references. The default `tolerance` is 0.001, or 0.1%.
- `metric_bounds` maps numeric metric names to inclusive `min`, `max`, or both.
- `result_fields` compares top-level result fields, such as a toolchain identity or an expected test summary.
- A pass requires `status: "passed"` and `validated: true`. Qualification requires an integrity-checked artifact unless the test explicitly sets `require_artifact: false`.

Start just the selected worker, click **Test worker**, and inspect its logs and comparison. Test an intentionally failing fixture before enabling optimization.

## Evaluator contract

The worker starts the trusted local command with the absolute path to `request.json` as its final argument. The current directory is the attempt spool. Requests include `params`, `settings`, `phase`, `qualification` when applicable, `threads`, `timeout`, and `gpu_ids`. Treat input values as data and pass them through structured arguments. Return numeric finite optimization metrics and produce reliable logs on stdout or stderr.

Write `result.json` next to the request atomically. Set `status` to `passed`, `failed`, `oom`, `timeout`, `environment`, or `interrupted`. Include a `reason` on failure. Passing evaluations return `metrics`. Mark a full verification as `validated: true` only after its correctness assertions pass. If required, write `artifact.tar.gz` and include its `artifact_sha` as a SHA-256 hex digest.

Start with one short qualification and one successful optimization trial. Verify result display, failure diagnosis, artifact export and restart behavior. For ML, keep held-out test data out of trial selection and evaluate the chosen setup against it at the end.

## Python SDK

```python
from trialfleet_sdk import run

def evaluate(trial):
    # trial.params, trial.settings, trial.threads, trial.gpus, trial.verify
    loss, seconds = train(**trial.params)
    trial.check(loss == loss, "loss is NaN")     # failed: a bad setting
    trial.add_artifact("model.pt")                 # packed and checksummed
    return {"val_loss": loss, "seconds": seconds}

if __name__ == "__main__":
    run(evaluate)
```

`run` writes `result.json` atomically and rejects metrics that aren't finite. It reports CUDA or host out-of-memory errors as `oom`, so the worker lowers its slot count and retries. `trial.environment(reason)` reports missing tools or drivers without blaming the setting. When the function returns, verification runs are marked `validated`. Call `trial.fail(reason)` for correctness failures.

Worker JSON supports optional `env`, `wsl_distribution` on Windows, `preflight`, and trial-relative `cleanup` patterns. Before connecting, the Worker confirms the executable and the Python script path and checks direct Python imports. With a `preflight` array, it appends those arguments to `argv` and runs the resulting short check in the same environment instead of probing imports. Exit zero only after the evaluator can import its dependencies and locate its tools and data. A check takes no trial request. For example, `"preflight": ["check-config"]` runs `python /absolute/path/evaluator.py check-config`. For a CLI Worker, pass `--preflight-json '["check-config"]'` before `--adapter-command`. Read the Worker's **Connection log** if startup stops at this check. Configure and approve the actual evaluator locally. Cleanup runs automatically after the Coordinator confirms receipt of a result or late evidence and retries after failures. Keep logs, result metadata, final artifacts and upload checkpoints. Retain the Worker spool so it can replay evidence on reconnect. A passing optimization result from an expired lease can still win while its trial is queued or being rerun.

In **Trial pool**, **Run again** creates a fresh queued trial with the same phase and parameters, even after the original attempt limit or search budget is reached. The original trial, logs, artifacts and result stay visible. **Interrupt trial** ends an active attempt and asks the Worker to stop it when it polls. **Skip trial** cancels a queued entry or planned seed. Skipped entries remain in history. If a Worker claims a queued entry during the Skip confirmation, the Coordinator names the assigned Worker. **Run again** selects the new entry and dispatch assigns it automatically when an eligible Worker polls with a free slot. Double-click a pool row to open its most recent attempt.

Keep the Coordinator databases and Worker spool on persistent storage. Uploads resume from acknowledged byte offsets. Set campaign `log_limit_mb` when the default 512 MiB per attempt is insufficient. A Coordinator operator can explicitly skip the qualification, which appears as manual verification.
