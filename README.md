# PPA Coordinator

Run a finite experiment campaign across your machine and teammates’ machines. The coordinator proposes trials, allocates leases, stores results and publishes a Pareto front. Workers execute a locally configured evaluator and return resource telemetry, logs and artifacts.

## Desktop downloads and updates

The **Coordinator** and **Worker** are available as Windows x64 ZIP and Linux x64 TAR.GZ packages. Extract the whole archive and run its main executable. The helper engine and runtime folders stay beside it. The Linux packages are built on Ubuntu 24.04. Windows runs the mock workload locally and can launch PPA in WSL2 with the course tools and Python installed there. The Linux GUI runs PPA with an existing Linux course installation and system Python.

The Coordinator launcher browses for a campaign JSON, results database, shared worker registry, worker-test JSON, and an optional trusted Python policy. A policy defines `propose(campaign, trials, now, candidates)` and returns `(parameters, phase)` or `None`. Candidates are pairs of a configuration fingerprint and its parameter dictionary. Keep the policy quick and deterministic. The coordinator checks proposals against the configured space, phase, deadline, and trials already assigned. Changing the policy or qualification file requires a fresh results database. From source, run `python coordinator_app.py` or `python worker_app.py`.

The Worker launcher takes an endpoint, a local device credential file, and a worker state directory. For other projects, select **Custom** and browse to a local evaluator JSON that declares the adapter name and command. On Windows choose **PPA (WSL2)** for course runs and specify the Ubuntu distribution and accelerator checkout. Enable the Windows loopback bridge only when reaching the coordinator on the same Windows host through WSL NAT. The **Monitor** tab shows the execution environment, current jobs, local best verified result, and attempt logs. A token can be explicitly revealed from **View credential**.

Use the Coordinator's **Settings** tab to set the listen address, TLS files, worker poll interval, lease duration, offline threshold, and retry delays. These settings apply the next time you open a campaign and are sent to workers on their next successful poll. Campaign resource limits and trial deadlines remain part of the campaign JSON.

Desktop app data defaults to `%LOCALAPPDATA%\PPA Coordinator` on Windows and `$XDG_STATE_HOME/ppa-coordinator` or `~/.local/state/ppa-coordinator` on Linux. If workers are already enrolled through the source app, select its existing `Agent/.state/workers.sqlite` in the Coordinator launcher instead of creating a new registry. Choose existing files when resuming a campaign. Windows WSL worker state defaults to the Linux user's home filesystem.

To make a release, update `VERSION` and run the following on each build OS:

```bash
python -m pip install -r requirements-build.txt
python build_desktop.py native --feed https://YOUR-DOWNLOAD-HOST/releases.json --public-key release-public.pem
```

Use the private repo’s **Desktop packages** workflow to build both platforms, or place the native platform folders together under `dist/`. Generate the release site with the signing key kept outside the repository:

```bash
python build_desktop.py site --signing-key /path/to/release-signing.private.pem
```

Publish the generated website, `releases.json`, and `releases.json.sig` on a stable HTTPS host. Keep the same manifest URL across releases and publish its new version once all archives are available. You can serve archives alongside the website or use a Drive folder. To use Drive, upload each immutable versioned archive there, then give `build_desktop.py site --asset-urls links.json` a JSON object mapping each archive filename to its direct HTTPS download link. Use Drive's direct download link (`webContentLink`), rather than its preview URL. Test every link from a clean browser session and a client without Google credentials. The desktop updater needs the actual file bytes without a sign-in or confirmation page.

The installed app checks the configured feed at startup and every 15 minutes while open. Use **Check for updates** any time or **Download update** when one is available. The app verifies the feed signature with its trusted Ed25519 public key. After confirmation, it downloads the package, checks its signed length and SHA-256, stages the replacement, and restarts. The updater restores the previous version if the new app fails to start. Keep databases, credentials and custom project files outside the extracted app folder. Let active jobs finish and stop the Worker before updating. The first upgrade from the 0.1.0 packages is a manual replacement because those packages only offered a browser download.

The private signing key stays with the release publisher. Never upload it beside the manifest. The bundled public key is safe to distribute with the apps. If using your own release key, generate a pair with `python build_desktop.py keys --private-key /safe/outside/release-signing.private.pem --public-key release-public.pem`, then build with that public key or select it through **Trusted update key**. Keep a backup of the signing key.

To preview the download site locally, run `python -m http.server 8000 --bind 127.0.0.1 --directory dist/site` and open `http://127.0.0.1:8000`. That local preview can also be used as an update feed at `http://127.0.0.1:8000/releases.json`.

## Quick demo

Install Python 3.12 or newer, with Tk support on the coordinator. Windows Python normally includes Tk. Ubuntu and Debian provide it through `python3-tk`. Git is needed for the optional journal and the PPA adapter. Run these commands from this folder. On Linux, use `python3` when `python` is unavailable.

```powershell
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python app.py
```

Open **Devices → Start local mock worker**, then **Start dispatch**. The mock evaluates a finite surface with a known optimum of cost 1 and latency 2. Try **View attempt and logs**, **View device**, **Trade-offs**, and **Export best**. Reopen with the same database to resume.

## Prepare the accelerator campaign

The supplied campaign uses the completed `dev` revision `e88f905088d6398b7e7e3e898a2dea737873b1ca`. Every worker needs that commit in its own clone. Keep the clone and worker spool on the Linux filesystem when using WSL2. The desktop can run on Windows.

Copy this `Agent` folder to the worker. In its Linux login shell, point the evaluator to the existing course installation. The shell path is optional if LibreLane 3.0.14 is already on PATH. The PDK path defaults to the Ciel layout below. The course adapter requires Icarus and VVP 12.

```bash
cd ~/Agent
export AGENT_PPA_REPO="$HOME/Systolic-Convolution-Accelerator"
export AGENT_PDK_ROOT="$HOME/.ciel/ciel/sky130/versions/8afc8346a57fe1ab7934ba5a6056ea8b43078e71"
export LIBRELANE_SHELL="$HOME/librelane/shell.nix"
python3 evaluate.py preflight e88f905088d6398b7e7e3e898a2dea737873b1ca
```

If Icarus resolves to a different installation, set `IVERILOG` and `VVP` to the version 12 executables. Pass preflight on each machine before adding it. Start each machine with one slot and up to four threads. The campaign has dispatch floors of 8 GiB available RAM and disk. The flow's actual peaks and retained runs may need substantially more space.

Start the PPA desktop on the coordinator in paused mode using a dedicated database.

```powershell
python app.py --campaign campaigns/ppa-dev.json --db .state/ppa-dev-qualified.sqlite
```

The sample budgets 20 logical trials across clock period, synthesis strategy, placement density and macro-safe die presets. It allows up to four hours per verified trial, including unit and RTL system tests, course signoff checks, and gate-level public, regression and reference tests. It ranks verified configurations by the mean of their baseline-relative time, area and energy, and shows the Pareto trade-offs. Course grading also depends on the comparison cohort and the grader’s hidden tests.

Optionally set an ISO 8601 `deadline` with an explicit offset in a copy of the manifest before the first launch. The coordinator stops offering trials when their configured runtime allowance no longer fits. A changed space, baseline weights or source revision needs a fresh database. An RTL variant can use a separate campaign pinned to its reviewed commit. The evaluator modifies the configuration in an isolated source snapshot. Relative geometry presets resolve to explicit die coordinates while preserving baseline SRAM placements and halos. Changing die dimensions can change routing, timing and power. The scored area counts standard-cell and macro instances.

## Qualify workers and run the clock probe

Open the gated clock probe with a fresh database. Its three optimization trials vary only `CLOCK_PERIOD` at 20, 18 and 17 ns. The 25 ns baseline is a separate per-worker test. The standard PPA campaign above uses the same worker qualification.

```powershell
python app.py --campaign campaigns/ppa-clock-probe.json --db .state/ppa-clock-probe-qualified.sqlite
```

1. Have each worker pass PPA preflight. Enroll and connect them with one slot and four threads. Select each device in **Devices** and click **Test worker**. Each test runs on the selected device, and the tests can run in parallel while optimization dispatch is paused.
2. The coordinator automatically requires a full verified run and an intact artifact, checks the pinned revision and toolchain, and compares the published `base_p25` metrics. It requires exactly 20,693 cycles, with effective period, time, instance area and energy within 0.1% of 17.387 ns, 0.3598 ms, 0.962504 mm² and 7.016 µJ. Inspect failing comparisons, logs and failed attempts under **Trials and attempts → View attempt and logs**. Fix the problem and click **Test worker** again.
3. Select **Start dispatch** when ready. Only workers marked **Verified** can receive optimization jobs. The enrolled credential and its verification are saved in the shared worker registry. A replacement machine needs its own enrollment and test. Use **Test worker** if you intentionally want to requalify an existing machine after a tool change. A new test blocks new optimization jobs for that worker until it passes. Qualification evidence is available in attempt history and separate from the optimization budget and winner.

## Switch campaigns with the same workers

The coordinator defaults to the shared registry `.state/workers.sqlite`. Keep that file and the coordinator endpoint the same when you change `--campaign` and `--db`. Existing device tokens, worker state directories, and passing tests carry over. Use `--workers-db PATH` if you keep the registry elsewhere. The campaign database holds its own optimization trials, lease history, artifacts, and rankings.

For a new RTL variant, change the campaign's `settings.revision` and use a fresh results database. Keep the same qualification file reference. Each worker needs access to both commits. A changed qualification specification has its own tests in the same registry and does not reuse passes from an older specification. If the new RTL commit is missing from one worker, fix its checkout and click **Reconnect** to clear the hold for that campaign. Its enrollment and other qualifications are retained.

When updating from the version that stored workers inside campaign databases, open the existing campaign with its original manifest and database once. The app moves its enrollments, active reconnect requests and qualification evidence into the shared registry. Repeat for any other old campaign databases with workers you want to preserve. Existing optimization results stay in their original databases. Subsequent launches reuse the shared registry automatically. Keep the registry private and back it up with the coordinator closed.

Run one coordinator per worker registry. Before switching campaigns, pause dispatch and let active optimization trials finish and upload their results. Close the coordinator, then reopen it on the new campaign. Workers can reconnect with their existing credential files.

## Add a device

1. Open **Devices → Add device**, enter its name and create a credential. **Show worker setup** expands instructions for Linux, WSL2 and Codespaces.
2. Send the Agent folder and that device's credential privately. Create a plain-text `device.token` on the worker containing the copied value. On Linux run `chmod 600 device.token`.
3. Choose a loopback/SSH route or a verified HTTPS endpoint.
4. From the worker's regular shell, run:

```bash
python3 worker.py --endpoint http://127.0.0.1:8765 --credential-file device.token --adapter ppa --state "$HOME/agent-worker" --slots 1 --threads 4
```

Check that the device goes **Online** and reports resources above the campaign floors. For PPA, qualify the worker as described above. Removing a device revokes its active leases and permits its optimization trials to be assigned again. Enroll it again to issue a new credential.

### Loopback and SSH

On a Linux coordinator, another terminal on the same machine can use loopback. Windows and WSL2 can use loopback directly when mirrored networking allows the Linux process to reach the Windows service. For a Windows coordinator and a WSL2 worker on the **same physical machine** in NAT mode, append `--windows-python /mnt/c/Python312/python.exe` to the worker command. Change the path to match the host's Python installation. This uses WSL interop to reach the Windows coordinator's loopback and needs no listener on the LAN. For remote teammates, use SSH or HTTPS. A teammate with authorized SSH access to the coordinator can run this on their worker:

```bash
ssh -N -L 8765:127.0.0.1:8765 user@coordinator
```

If the coordinator has SSH access to the worker, run the reverse tunnel on the coordinator:

```bash
ssh -N -R 127.0.0.1:8765:127.0.0.1:8765 user@worker
```

For a private Codespace that you already have access to, run the reverse tunnel from the coordinator using GitHub CLI. Then use the ordinary loopback worker command in the Codespace. Keep its spool under a persistent `/workspaces` directory and account for Codespace suspension.

```bash
gh codespace ssh -c YOUR_CODESPACE -- -N -R 127.0.0.1:8765:127.0.0.1:8765
```

### HTTPS

For direct LAN or private-network access, the coordinator needs a reachable address and a certificate for the hostname that workers use. Configure firewall access for the agreed network and keep the private key on the coordinator.

```powershell
python app.py --campaign campaigns/ppa-clock-probe.json --db .state/ppa-clock-probe-qualified.sqlite --bind 0.0.0.0 --port 8765 --cert coordinator.crt --key coordinator.key
```

Set the worker endpoint to `https://coordinator.example:8765`. Pass `--ca team-ca.pem` for a private signing CA. Both ends require TLS for direct remote connections. A disabled worker can still upload late logs from attempts it owned. Late outcomes cannot affect rankings.

## Monitor, resume and finish

- **Trials and attempts** lists completed, failed and reassigned work. Open an attempt for settings, validation evidence and its live log tail. Export a history CSV for analysis. **Trade-offs** lists nondominated, verified attempts.
- **Devices** refreshes regularly. Open a worker to see its latest resource sample, processes, history and best verified attempt. Linux provides process-tree CPU, RSS and observed I/O through procfs or `psutil`. On Windows, install optional `psutil` for process counters. NVIDIA inventory and utilization describe the entire GPU. Per-process VRAM is shown when `nvidia-smi` exposes an allocation for a PID in the trial. Process-tree CPU uses 100% per logical core. Observed I/O may drop when child processes exit.
- **Pause dispatch** lets in-flight evaluations finish. Workers reconnect at 30, 60, 120, 240, 480, 960 and then 1920 seconds. To skip the remaining delay for a worker that is reachable again, select it under **Devices** and click **Reconnect**. An updated, running worker checks for that request every few seconds during backoff. The request stays queued until its next normal poll. If the machine or worker process stopped, restart the worker with its existing credential and state directory. OOM failures lower slot limits and retry with fewer threads. Three successes permit a one-slot increase up to the worker's configured cap. The thresholds gate scheduling. Host or cgroup policy controls hard resource enforcement.
- Reopen the app with the same manifest, results database and worker registry after reboot. Restart each worker with the same credential and spool. SQLite preserves campaign decisions, received logs, verified artifacts, rankings and journal state. A live worker can renew its lease if it reconnects before expiry. Work interrupted after expiry goes back to the pool and starts its flow from the beginning. To keep the coordinator reachable with the desktop closed, enable dispatch and reopen the same command with `--headless`. Arrange OS startup separately if needed.
- **Commit verified improvements to local Git journal** records accepted improvements in a separate Git repository beside the database. Enabling it also records earlier improvements already in SQLite. Journal commits contain manifests, scores and artifact hashes. Verified archives live in the coordinator database and worker spool. The coordinator saves up to 64 MiB of log per attempt. Keep room for SQLite, exported archives and retained worker flow directories.
- **Export best** writes an integrity-checked archive, outcome manifest and log. You can also export a verified Pareto point. For submission, unpack the approved archive in a scratch directory. Review and copy its `config/config.json` and `final/` into the accelerator's `dev` checkout. Use its `ppa.json` evidence to update results and docs. Review Git and LFS status, then commit and push with the team's intended attribution.

## Adapt the project

Use the [team setup guide](site/skills/team-setup.md), the [generic example](site/examples/), and the [repo-local onboarding skill](skills/adapt-coordinator/SKILL.md). An operator can advertise a custom evaluator using the Worker app's local evaluator JSON or `--adapter-name NAME --adapter-command ...`. Put `--adapter-command` after the worker's own options and follow it with the evaluator's command and flags. The trusted local argv receives an absolute `request.json` path as its final argument. The request includes parameters, phase, source settings, trial ID, wall-time limit and thread budget. The current directory is the attempt spool. Write `result.json` atomically and use stdout/stderr for logs.

- Report `status` as `passed`, `failed`, `oom`, `timeout`, `environment`, or `interrupted`. Include a `reason` for failures and named finite `metrics` for a pass. For `verify`, set `validated: true` when the campaign's correctness tests pass.
- For artifact-backed verification, write `artifact.tar.gz` beside the request and pass its SHA-256 as `artifact_sha`. Include effective settings and build/test evidence. For ML, score search trials on validation data and reserve held-out test reporting for the chosen setup.
- Compare equal-budget search policies against random and grid over multiple seeds. Report best-so-far, Pareto results and time to target. For coordinator throughput, hold work constant and compare verified trials/hour, utilization, reassignments and time to recover for one versus several workers. Include a modest real workload before claiming real compute savings.

Run `python benchmark.py --seeds 12 --budget 32` for a reproducible synthetic comparison. The output includes the per-policy hit rate for a known optimum and median best-so-far curve. This workload measures proposal quality on one synthetic surface.
