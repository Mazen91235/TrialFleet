# VLSI power, performance and area example

TrialFleet began as a way to tune a systolic convolution accelerator through the OpenLane/LibreLane flow on SKY130. This is the campaign set the course team used. It is the most complete real-world example in the repository: a pinned RTL commit, worker tests that reproduce a known-good flow, a clock-period probe, then flow-knob tuning.

Use the [clock-probe campaign](../../campaigns/ppa-clock-probe.json), the [17 ns flow-tuning campaign](../../campaigns/ppa-flow-17ns.json), and the [25 ns worker test](../../campaigns/ppa-base-p25.json). Set up the Worker as **Custom** with [worker.json](worker.json), which runs [the example evaluator](evaluator.py). For assisted setup, use the [Worker setup prompt](initial_prompt.txt).

### Worker JSON in practice

Copy `evaluator.py` and the appropriate Worker JSON to any local directory. The evaluator is standalone and uses standard Python modules. Set the absolute evaluator path in `argv` and set `AGENT_PPA_REPO` to the local accelerator clone. In [worker-wsl.json](worker-wsl.json), use Linux paths and set `wsl_distribution` to the exact name shown by `wsl -l -v`. The Worker starts the evaluator through a WSL login shell, so a multi-user Nix installation can be on `PATH`.

Both templates run `evaluator.py check-config` before the Worker connects. This checks the accelerator checkout, Python entry point, LibreLane, Icarus/VVP and the pinned PDK. If the tools are installed elsewhere, configure `AGENT_PDK_ROOT`, `LIBRELANE_SHELL`, `IVERILOG` or `VVP` as needed. Use **Connection log** for startup errors. The pinned-revision check below is useful before a specific campaign starts.

Add these to `env` only if your install differs:

- `AGENT_PDK_ROOT` when the PDK is not in `~/.ciel/ciel/sky130/versions/<revision>`.
- `LIBRELANE_SHELL` when LibreLane's `shell.nix` is not `~/librelane/shell.nix`.
- `IVERILOG` / `VVP` when the first Icarus found is not version 12.
- `GIT_CONFIG_COUNT=1`, `GIT_CONFIG_KEY_0=safe.directory` and `GIT_CONFIG_VALUE_0=<clone path>` when the clone sits on `/mnt/c` and Git reports "dubious ownership".

Each clone must contain the pinned commit. Check it with `git cat-file -e <revision>^{commit}`, then run the preflight shown below before you click **Test worker**.

## Where the score comes from

For this design, `time = cycles Ã— (clock period âˆ’ slack)`, and `energy = power Ã— time`. Area counts standard-cell instances; the SRAM macros are fixed. The biggest wins therefore come from RTL changes that cut cycles. Next comes the tightest clock period that closes timing. Flow knobs come last. A practical loop has three levels: generate RTL variants (by hand or with an LLM agent), pin one campaign per promising commit, probe the clock, then tune the flow with TPE.

In the coordinator app the headline card reads **Combined vs baseline**. Time, area and energy have equal weights and each is divided by its baseline value, so the combined score is 1.0 at the 25 ns baseline. "12.0% better" means the best trial's average of the three ratios is 0.88. The **Trade-offs** tab lists every trial that no other trial beats on all three metrics at once.

### Why the flow campaign holds 17 ns

The reported power is measured at the target clock. Across runs it scales almost exactly with 1/period: 19.50 mW at 25 ns and 28.66 mW at 17 ns. Energy is power × cycles × effective period, so a tighter target raises energy unless the effective period falls enough to pay for it. With the score's weights, each 1 ns cut in the target has to cut the effective period by about 0.45 ns to break even. The probe measured about 0.43 ns per ns (17.39, 13.69 and 12.40 ns effective at 25, 20 and 17 ns). Going below 17 ns is therefore close to neutral, and the flow campaign holds the clock fixed and tunes placement, synthesis and routing instead. The 17 ns point is the fastest verified clock. It is not a proven limit: setup slack was still 4.6 ns.

The campaign tries only the area synthesis strategies (`default`, which is `AREA 0`, and `AREA 1`). On `dev` at 17 ns, `DELAY 0` gave 28% more standard-cell area and its synthesis netlist failed gate-level simulation with X output pixels, so every `DELAY 0` trial would spend a full flow and then fail. Check any new strategy or RTL revision first with the accelerator's `scripts/quick_gls.py`: about 10 minutes instead of 3 hours.

## Prepare the accelerator campaign

The supplied campaign uses the completed `dev` revision `e88f905088d6398b7e7e3e898a2dea737873b1ca`. Every worker needs that commit in its own clone. Keep the clone and worker spool on the Linux filesystem when using WSL2. The desktop can run on Windows.

Copy this `Agent` folder to the worker. In its Linux login shell, point the evaluator to the existing course installation. The shell path is optional if LibreLane 3.0.14 is already on PATH. The PDK path defaults to the Ciel layout below. The course adapter requires Icarus and VVP 12.

```bash
cd ~/Agent
export AGENT_PPA_REPO="$HOME/Systolic-Convolution-Accelerator"
export AGENT_PDK_ROOT="$HOME/.ciel/ciel/sky130/versions/8afc8346a57fe1ab7934ba5a6056ea8b43078e71"
export LIBRELANE_SHELL="$HOME/librelane/shell.nix"
python3 examples/vlsi-ppa/evaluator.py preflight e88f905088d6398b7e7e3e898a2dea737873b1ca
```

If Icarus resolves to a different installation, set `IVERILOG` and `VVP` to the version 12 executables. Pass preflight on each machine before adding it. Start each machine with one slot and up to four threads. The campaign has dispatch floors of 8 GiB available RAM and disk. The flow's actual peaks and retained runs may need substantially more space.

Start the PPA desktop on the coordinator in paused mode using a dedicated database.

```powershell
python app.py --campaign campaigns/ppa-dev.json --db .state/ppa-dev-qualified.sqlite
```

The sample budgets 20 logical trials across clock period, synthesis strategy, placement density and macro-safe die presets. It allows up to four hours per verified trial, including unit and RTL system tests, course signoff checks, and gate-level public, regression and reference tests. It ranks verified configurations by the mean of their baseline-relative time, area and energy, and shows the Pareto trade-offs. Course grading also depends on the comparison cohort and the graderâ€™s hidden tests.

Optionally set an ISO 8601 `deadline` with an explicit offset in a copy of the manifest before the first launch. The coordinator stops offering trials when their configured runtime allowance no longer fits. A changed space, baseline weights or source revision needs a fresh database. An RTL variant can use a separate campaign pinned to its reviewed commit. The evaluator modifies the configuration in an isolated source snapshot. Relative geometry presets resolve to explicit die coordinates while preserving baseline SRAM placements and halos. Changing die dimensions can change routing, timing and power. The scored area counts standard-cell and macro instances.

## Qualify workers and run the clock probe

Open the gated clock probe with its own database. It tries 20, 18 and 17 ns; 25 ns is the separate worker test. A setup-only signoff failure in a finite clock-only probe prunes faster settings. This is a search policy to save compute because individual flow runs can still vary with the period.

```powershell
python app.py --campaign campaigns/ppa-clock-probe.json --db .state/ppa-clock-probe-qualified.sqlite
```

1. Have each worker pass PPA preflight and join the Coordinator. In the Worker app choose **Custom** and select the local PPA worker JSON. Fill in the evaluator and accelerator checkout paths. On Windows include `"wsl_distribution": "Ubuntu-24.04"` with the installed distro name and Linux paths. Start with one trial slot and four threads. Select the device under **Devices** and click **Test worker**. Tests can run while optimization dispatch is paused.
2. The coordinator automatically requires a full verified run and an intact artifact, checks the pinned revision and toolchain, and compares the published `base_p25` metrics. It requires exactly 20,693 cycles, with effective period, time, instance area and energy within 0.1% of 17.387 ns, 0.3598 ms, 0.962504 mmÂ² and 7.016 ÂµJ. Inspect failing comparisons, logs and failed attempts under **Trials and attempts â†’ View attempt and logs**. Fix the problem and click **Test worker** again.
3. Select **Start dispatch** when ready. Only workers marked **Verified** can receive optimization jobs. The enrolled credential and its verification are saved in the shared worker registry. A replacement machine needs its own enrollment and test. Use **Test worker** if you intentionally want to requalify an existing machine after a tool change. A new test blocks new optimization jobs for that worker until it passes. Qualification evidence is available in attempt history and separate from the optimization budget and winner.

## Switch campaigns with the same workers

For the first flow-tuning round, open the [17 ns flow campaign](../../campaigns/ppa-flow-17ns.json) with a fresh results database such as `.state/ppa-flow-17ns.sqlite`. Use the same Worker registry and qualification test. The seeds reproduce the 17 ns control and vary placement density, synthesis strategy, global routing adjustment, or repair wire length one at a time. Later trials can combine those settings within the 12-trial budget. The dashboard compares results with the measured 17 ns control while retaining the original objective scales for ranking.

```powershell
python app.py --campaign campaigns/ppa-flow-17ns.json --db .state/ppa-flow-17ns.sqlite --workers-db .state/workers.sqlite
```

The same [native Worker JSON](worker.json) works for clock probing and flow tuning. On Windows use the [WSL Worker template](worker-wsl.json) with your actual distro name and Linux paths. Each Worker must be able to read the pinned accelerator commit and the 25 ns qualification commit from its local checkout.

The coordinator defaults to the shared registry `.state/workers.sqlite`. Keep that file and the coordinator endpoint the same when you change `--campaign` and `--db`. Existing device tokens, worker state directories, and passing tests carry over. Use `--workers-db PATH` if you keep the registry elsewhere. The campaign database holds its own optimization trials, lease history, artifacts, and rankings.

For a new RTL variant, change the campaign's `settings.revision` and use a fresh results database. Keep the same qualification file reference. Each worker needs access to both commits. A changed qualification specification has its own tests in the same registry and does not reuse passes from an older specification. If the new RTL commit is missing from one worker, fix its checkout and click **Reconnect** to clear the hold for that campaign. Its enrollment and other qualifications are retained.

When updating from the version that stored workers inside campaign databases, open the existing campaign with its original manifest and database once. The app moves its enrollments, active reconnect requests and qualification evidence into the shared registry. Repeat for any other old campaign databases with workers you want to preserve. Existing optimization results stay in their original databases. Subsequent launches reuse the shared registry automatically. Keep the registry private and back it up with the coordinator closed.

Run one coordinator per worker registry. Before switching campaigns, pause dispatch and let active optimization trials finish and upload their results. Close the coordinator, then reopen it on the new campaign. Workers can reconnect with their existing credential files.

## Export the accelerator result

For monitoring, reconnection, and resuming campaigns, see the [operations guide](../../docs/operations.md).

Use **Export best** to save the verified archive, outcome manifest, and log. For the course submission, unpack the approved archive in a scratch directory. Review its `config/config.json` and `final/` before copying them into the accelerator's `dev` checkout. Use the included `ppa.json` to update the accelerator results and check Git and LFS status before committing.
