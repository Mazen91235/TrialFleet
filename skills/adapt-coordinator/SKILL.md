---
name: adapt-coordinator
description: Adapt TrialFleet, this repository's distributed experiment optimizer, to a new workload such as ML/DL hyper-parameter search on CPU or GPU, physical-design (PPA) tuning, simulation sweeps or build-flag tuning. Use when defining an evaluator, writing a campaign, setting up GPU workers, or comparing search policies and worker throughput.
---

# Adapt a TrialFleet campaign

Read [the team setup guide](../../site/skills/team-setup.md) for the campaign, worker-test and evaluator contracts. Start from the closest example: [quickstart](../../examples/quickstart/) (pure Python), [ml-pytorch](../../examples/ml-pytorch/) (GPU training with the SDK), or the [VLSI PPA campaigns](../../docs/vlsi-ppa.md). Operator details such as devices, HTTPS, resuming and releases are in [docs/operations.md](../../docs/operations.md).

Ask for the experiment command or entry point, what should improve and in which direction, the tuning variables and their sensible ranges, correctness checks, the compute available (CPUs, GPUs, memory per run), the budget, and where the baseline and inputs live. Infer safe defaults from the project, and reserve time for final verification.

1. **Campaign.** Choose a stable adapter name and pin the code, data and toolchain identity in `settings`. Use choice lists for categorical knobs, and `int`/`float` ranges with `log: true` for scale-like ones. Give every objective a direction, a meaningful `scale` and optionally a `weight`. Add `constraints` for hard limits, `score_label`/`score_metric` for the app's headline card, `gpus` per trial if needed, and seed a known baseline. Keep `policy: "auto"` (TPE) unless there is a reason not to. Run `python -c "from search import load_campaign; load_campaign('campaign.json')"` to validate the file.
2. **Evaluator.** For Python projects, wrap the existing entry point with `trialfleet_sdk.run(evaluate)`. Otherwise, write the smallest argv adapter that reads `request.json` and writes `result.json`. Respect `threads`, `timeout` and the assigned `gpu_ids`. Classify failures: a broken correctness check is `failed`, OOM is `oom`, and a missing dependency is `environment`. Make artifacts portable.
3. **Tests.** Check scoring on a tiny fixture, then run the real evaluator on a known result as a worker test (`exact_metrics`, `relative_metrics`, `metric_bounds`). Then run at least two local workers, including one interrupted or expired attempt. Confirm resume and stale-result handling.
4. **Search quality.** For a new domain, compare TPE against random over several seeds with `benchmark.py`-style best-so-far curves before trusting a long run. For ML, keep held-out test data out of the objective. Report it as an extra metric and only judge it for the final choice.
5. **Hand-off.** Document worker preflight, resource limits, and how to reproduce and verify the exported winner. Use a fresh results database whenever the campaign or policy changes. Pause dispatch before an expensive first run.

Configure Custom workers with a local worker JSON. Set wsl_distribution to run the service and evaluator in WSL. Use env for local configuration and cleanup only for disposable trial-relative outputs. Test a disconnect during qualification and confirm the original result can still be uploaded.
