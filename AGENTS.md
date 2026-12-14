# TrialFleet agent notes

- Read [the adaptation skill](skills/adapt-coordinator/SKILL.md) when integrating a new project's evaluator, search space, validation or benchmarking.
- Run the tests with `python -m unittest discover -s tests -q` before and after changes. Search changes should also be checked with `python benchmark.py --quick`.
- Keep `device.token` files, release signing keys and team data out of Git.
