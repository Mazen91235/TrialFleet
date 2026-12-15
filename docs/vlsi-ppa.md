# Example: VLSI power, performance and area (PPA)

TrialFleet began as a way to tune a systolic convolution accelerator through the OpenLane/LibreLane flow on SKY130. This is the campaign set the course team used. It is the most complete real-world example in the repository: a pinned RTL commit, worker tests that reproduce a known-good flow, a clock-period probe, then flow-knob tuning.

Use `ppa-clock-probe.json`, `ppa-dev.json` and `ppa-base-p25.json` under [campaigns](../campaigns). Set up the Worker as **Custom** with the [PPA worker example](../examples/vlsi-ppa/worker.json), which runs [the example evaluator](../examples/vlsi-ppa/evaluator.py). The saved settings of workers that used the old PPA preset are migrated automatically.

## Where the score comes from

For this design, `time = cycles Ã— (clock period âˆ’ slack)`, and `energy = power Ã— time`. Area counts standard-cell instances; the SRAM macros are fixed. The biggest wins therefore come from RTL changes that cut cycles. Next comes the tightest clock period that closes timing. Flow knobs come last. A practical loop has three levels: generate RTL variants (by hand or with an LLM agent), pin one campaign per promising commit, probe the clock, then tune the flow with TPE.

In the coordinator app the headline card reads **Combined vs baseline**. Time, area and energy have equal weights and each is divided by its baseline value, so the combined score is 1.0 at the 25 ns baseline. "12.0% better" means the best trial's average of the three ratios is 0.88. The **Trade-offs** tab lists every trial that no other trial beats on all three metrics at once.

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

The coordinator defaults to the shared registry `.state/workers.sqlite`. Keep that file and the coordinator endpoint the same when you change `--campaign` and `--db`. Existing device tokens, worker state directories, and passing tests carry over. Use `--workers-db PATH` if you keep the registry elsewhere. The campaign database holds its own optimization trials, lease history, artifacts, and rankings.

For a new RTL variant, change the campaign's `settings.revision` and use a fresh results database. Keep the same qualification file reference. Each worker needs access to both commits. A changed qualification specification has its own tests in the same registry and does not reuse passes from an older specification. If the new RTL commit is missing from one worker, fix its checkout and click **Reconnect** to clear the hold for that campaign. Its enrollment and other qualifications are retained.

When updating from the version that stored workers inside campaign databases, open the existing campaign with its original manifest and database once. The app moves its enrollments, active reconnect requests and qualification evidence into the shared registry. Repeat for any other old campaign databases with workers you want to preserve. Existing optimization results stay in their original databases. Subsequent launches reuse the shared registry automatically. Keep the registry private and back it up with the coordinator closed.

Run one coordinator per worker registry. Before switching campaigns, pause dispatch and let active optimization trials finish and upload their results. Close the coordinator, then reopen it on the new campaign. Workers can reconnect with their existing credential files.

## Monitor, resume and finish

- **Trials and attempts** lists completed, failed and reassigned work. Open an attempt for settings, validation evidence and its live log tail. Export a history CSV for analysis. **Trade-offs** lists nondominated, verified attempts.
- **Devices** refreshes regularly. Open a worker to see its latest resource sample, processes, history and best verified attempt. Linux provides process-tree CPU, RSS and observed I/O through procfs or `psutil`. On Windows, install optional `psutil` for process counters. NVIDIA inventory and utilization describe the entire GPU. Per-process VRAM is shown when `nvidia-smi` exposes an allocation for a PID in the trial. Process-tree CPU uses 100% per logical core. Observed I/O may drop when child processes exit.
- **Pause dispatch** lets in-flight evaluations finish. Workers reconnect at 30, 60, 120, 240, 480, 960 and then 1920 seconds. To skip the remaining delay for a worker that is reachable again, select it under **Devices** and click **Reconnect**. An updated, running worker checks for that request every few seconds during backoff. The request stays queued until its next normal poll. If the machine or worker process stopped, restart the worker with its existing credential and state directory. OOM failures lower slot limits and retry with fewer threads. Three successes permit a one-slot increase up to the worker's configured cap. The thresholds gate scheduling. Host or cgroup policy controls hard resource enforcement.
- Reopen the app with the same manifest, results database and worker registry after reboot. Restart each worker with the same credential and spool. SQLite preserves campaign decisions, received logs, verified artifacts, rankings and journal state. A live worker can renew its lease if it reconnects before expiry. Work interrupted after expiry goes back to the pool and starts its flow from the beginning. To keep the coordinator reachable with the desktop closed, enable dispatch and reopen the same command with `--headless`. Arrange OS startup separately if needed.
- **Commit verified improvements to local Git journal** records accepted improvements in a separate Git repository beside the database. Enabling it also records earlier improvements already in SQLite. Journal commits contain manifests, scores and artifact hashes. Verified archives live in the coordinator database and worker spool. The coordinator saves up to 64 MiB of log per attempt. Keep room for SQLite, exported archives and retained worker flow directories.
- **Export best** writes an integrity-checked archive, outcome manifest and log. You can also export a verified Pareto point. For submission, unpack the approved archive in a scratch directory. Review and copy its `config/config.json` and `final/` into the accelerator's `dev` checkout. Use its `ppa.json` evidence to update results and docs. Review Git and LFS status, then commit and push with the team's intended attribution.

