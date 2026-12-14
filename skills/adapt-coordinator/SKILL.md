---
name: adapt-coordinator
description: Adapt this repository's distributed desktop coordinator to a new experiment, such as physical-design tuning, ML hyperparameter search or another bounded expensive task. Use when defining an evaluator, creating a campaign, integrating worker execution or comparing search policies and worker throughput.
---

# Adapt a coordinator campaign

Read the “Adapt the project” and “Monitor, resume and finish” sections of [README.md](../../README.md), then inspect [the demo campaign](../../campaigns/mock.json) and [its evaluator](../../evaluate.py).

Ask for the experiment command or entry point, what should improve and in which direction, available tuning variables, correctness checks, compute budget, and where the baseline and inputs live. Infer safe defaults from the project. Reserve enough time for final verification.

1. Write a campaign with a stable adapter name, pinned dataset/code/toolchain identity, a representative finite search domain and units for each objective. Seed a known baseline or sanity check. Separate mutable outputs from source and input data.
2. Build the smallest local argv adapter. Read the request, run with the offered thread/time limits, write a structured outcome, and make verification evidence and artifacts portable. Confirm metric directions and failure categories. A failed correctness check prevents promotion. An absent dependency is a worker environment problem.
3. Test scoring against a known tiny fixture, then the real adapter against a small known result, then at least two mock workers including an interrupted or expired attempt. Confirm resume and stale-result handling.
4. Compare equal-budget search policies and export attempt history, environment settings, targets and Pareto results. For computer vision and ML, keep held-out test data out of trial selection and use it under the agreed final evaluation protocol.
5. Document worker preflight, resource boundaries, and how to reproduce and verify the exported winner. Start a fresh database for a changed manifest and confirm it is paused before an expensive first dispatch.
