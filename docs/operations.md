# Operating TrialFleet

Installing, releasing, connecting devices, HTTPS, and day-to-day operation. For a project overview, see the [README](../README.md).

Installs from before the rename keep working: when the new data folder doesn't exist yet, the apps keep using the legacy `PPA Coordinator` (Windows) or `ppa-coordinator` (Linux) folder. `TRIALFLEET_HOME` overrides the location, and the older `PPA_DESKTOP_HOME` is still honoured. Packages are now named `trialfleet-coordinator` and `trialfleet-worker`, so the first upgrade from 0.2.x is a manual replacement of the app folder.

## Desktop apps and updates

Each window has a guided tour that starts the first time you open it: what files you need, what to enter in each field, how to start and what you'll see. Replay it any time with **? Take the tour**. On the demo campaign, the dashboard tour ends with **Start the demo**, which starts a local mock worker and dispatch.

Closing an app never leaves work running in the background. If trials are running, the app asks first. It then stops them, reports them to the coordinator as interrupted so they can be handed out again, and ends every process it started. On Windows this holds even if the app crashes, because its processes share a job that Windows closes with the app.

The **Coordinator** and **Worker** are available as Windows x64 ZIP and Linux x64 TAR.GZ packages. Extract the whole archive and run its main executable. The helper engine and runtime folders stay beside it. The Linux packages are built on Ubuntu 24.04. Custom workloads can run natively with their local tools installed. On Windows, the Worker can also launch a Custom workload inside WSL2.

The Coordinator launcher browses for a campaign JSON, results database, shared worker registry, worker-test JSON, and an optional trusted Python policy. A policy defines `propose(campaign, trials, now, candidates)` and returns `(parameters, phase)` or `None`. Candidates are pairs of a configuration fingerprint and its parameter dictionary. Keep the policy quick and deterministic. The coordinator checks proposals against the configured space, phase, deadline, and trials already assigned. Changing the policy or qualification file requires a fresh results database. From source, run `python coordinator_app.py` or `python worker_app.py`.

The Worker offers **Mock** and **Custom**. A custom worker JSON supplies `adapter`, `argv`, optional `env`, optional `wsl_distribution` on Windows, optional `preflight` arguments, and optional `cleanup` patterns relative to each attempt. The Worker validates the executable and direct Python script and imports before contacting the Coordinator. If `preflight` is defined, the Worker instead runs the short project check by appending its arguments to `argv`. Read **Connection log** for setup errors. Double-click a trial in **Monitor** to open its details and log.

**Windows loopback bridge for WSL** uses a Windows helper when a Worker inside WSL NAT needs to reach the Coordinator at `http://127.0.0.1` on the same PC. Leave it off for HTTPS join codes or when WSL can already reach Windows localhost directly.

**Logical CPUs** are the processors visible to the Worker, including hardware threads. **Evaluator threads per trial** sets the parallelism requested from the workload. The operating system schedules those threads.

Use the Coordinator's **Settings** tab to set the listen address, TLS files, worker poll interval, lease duration, offline threshold, and retry delays. These settings apply the next time you open a campaign and are sent to workers on their next successful poll. Campaign resource limits and trial deadlines remain part of the campaign JSON.

Desktop app data defaults to `%LOCALAPPDATA%\TrialFleet` on Windows and `$XDG_STATE_HOME/trialfleet` or `~/.local/state/trialfleet` on Linux. If workers are already enrolled through the source app, select its existing `Agent/.state/workers.sqlite` in the Coordinator launcher instead of creating a new registry. Choose existing files when resuming a campaign. Windows WSL worker state defaults to the Linux user's home filesystem.

To make a release, update `VERSION` and run the following on each build OS:

```bash
python -m pip install -r requirements-build.txt
python build_desktop.py native --feed https://YOUR-DOWNLOAD-HOST/releases.json --public-key release-public.pem
```

Use the private repoâ€™s **Desktop packages** workflow to build both platforms, or place the native platform folders together under `dist/`. Generate the release site with the signing key kept outside the repository:

```bash
python build_desktop.py site --signing-key /path/to/release-signing.private.pem
```

Publish the generated website, `releases.json`, and `releases.json.sig` on a stable HTTPS host. Keep the same manifest URL across releases and publish its new version once all archives are available. You can serve archives alongside the website or use a Drive folder. To use Drive, upload each immutable versioned archive there, then give `build_desktop.py site --asset-urls links.json` a JSON object mapping each archive filename to its direct HTTPS download link. Use Drive's direct download link (`webContentLink`), rather than its preview URL. Test every link from a clean browser session and a client without Google credentials. The desktop updater needs the actual file bytes without a sign-in or confirmation page.

Each app checks the release feed when it starts. If a newer version exists, the update is required: **Update now** downloads it, verifies the feed's Ed25519 signature and the package's signed size and SHA-256, swaps the app folder and restarts; **Quit** closes the app. The download shows a percentage of the signed package size. Verification, extraction, installation, and restart show their current stage. Any folder name works, including the one Windows **Extract All** creates. If the feed can't be reached (offline), the app opens normally. The previous version is kept beside the app, and the updater restores it if the new app fails to start. The Worker offers **Move data and update** when its configured files are inside the install folder. Its updater keeps the old directory as a backup and restores files outside the package inventory to their original paths before launching. Finish active trials before updating. If a new package needs a path occupied by a user file, the update rolls back. Keep Coordinator databases and configuration outside its install folder. If v0.3.19 reports that data is inside the Worker app folder, close it and extract v0.3.20 into a separate folder. Start the new Worker with the same data folder and credentials. The feed URL and trusted key are under the coordinator's **Settings** tab and the worker's **Show advanced settings**.

The private signing key stays with the release publisher. Never upload it beside the manifest. The bundled public key is safe to distribute with the apps. If using your own release key, generate a pair with `python build_desktop.py keys --private-key /safe/outside/release-signing.private.pem --public-key release-public.pem`, then build with that public key or select it through **Trusted update key**. Keep a backup of the signing key.

To preview the download site locally, run `python -m http.server 8000 --bind 127.0.0.1 --directory dist/site` and open `http://127.0.0.1:8000`. That local preview can also be used as an update feed at `http://127.0.0.1:8000/releases.json`.

## Quick demo

Install Python 3.12 or newer, with Tk support on the coordinator. Windows Python normally includes Tk. Ubuntu and Debian provide it through `python3-tk`. Git is needed for the optional journal. Run these commands from this folder. On Linux, use `python3` when `python` is unavailable.

```powershell
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python app.py
```

Open **Devices â†’ Start local mock worker**, then **Start dispatch**. The mock evaluates a finite surface with a known optimum of cost 1 and latency 2. Try **View attempt and logs**, **View device**, **Trade-offs**, and **Export best**. Reopen with the same database to resume.

## Add a worker

You only need the two apps. No files, tokens or certificates to copy by hand.

1. **On the coordinator computer**, choose **This computer**, **Local network** (including a VPN), or **Internet** under **Worker connections**, then open the campaign. If Windows prompts for network access in Local network mode, choose **Allow**.
2. Go to **Devices â†’ Add device**, type a name for the worker computer and click **Create join code**, then **Copy join code**. Send the code privately: it works like a password for that one worker.
3. **On the worker computer**, install and open **TrialFleet Worker**. Paste the code into **Join code**, choose the workload, and click **Start worker**.

The worker appears **Online** in the Devices tab within a few seconds. If the campaign has a worker test, select the device and click **Test worker**. Make one join code per computer. **Remove** a device to revoke its code; its active trials are requested again.

In Internet mode, TrialFleet starts Cloudflare Quick Tunnel and localhost.run in parallel. Cloudflare uses a checksum-verified helper downloaded on first use. localhost.run uses OpenSSH if available and verifies the server's published host key. Both provide temporary tunnels without a provider account or token. [Cloudflare Quick Tunnels](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/) · [localhost.run](https://localhost.run/docs)

The first public HTTPS address that answers the Worker API probe becomes available in **Add device**. With address discovery configured, localhost.run can serve as a temporary bridge while Cloudflare continues starting in the background. Once Cloudflare answers the probe and the discovery service confirms the signed address, TrialFleet switches to Cloudflare and stops the bridge. Workers reuse their join code and resume from their acknowledged upload offsets. If Cloudflare is unavailable, the bridge stays in service and TrialFleet retries Cloudflare. Without discovery, the first usable address stays active for the session. Workers paste the usual join code. The provider terminates public HTTPS and only forwards the loopback Worker API, which requires per-worker credentials.

If system DNS cannot resolve a Quick Tunnel hostname, TrialFleet tries two public DNS resolvers and still validates HTTPS against the original hostname. Workers retry interrupted evidence transfers from the Coordinator's recorded offset. Uploads reduce the chunk size when a tunnel slows down and start adapting again after an address change. A result only passes after the Coordinator verifies its required artifact.

When address discovery is configured, Internet join codes include the Coordinator's public discovery key and service address. After a disconnect the Coordinator starts a new tunnel, checks the public Worker API and publishes a signed address. Workers look it up and reconnect with their existing credential. Pending uploads resume from the Coordinator's saved offset. Campaigns using the same Worker registry also share the discovery address. Discovery-enabled codes from earlier releases keep working if their original campaign discovery keys are present. Codes created without discovery need one updated code. A WSL Worker needs the `cryptography` Python dependency in its Linux environment.

Keep the campaign's `<results-db>.discovery.key` beside the results database when moving or restoring a campaign. The key identifies this campaign's Coordinator to enrolled Workers. Keep it private. The discovery service only stores signed address records. Worker credentials, trials, logs and artifacts travel through the HTTPS tunnel.

Temporary providers can still disconnect or throttle uploads. If no provider connects, check the provider-specific logs under `internet/` in the Coordinator's app data folder. With discovery disabled, reopen the campaign and use **Reconfigure** if its temporary address changes. [localhost.run free tier](https://localhost.run/docs/free-tier)

When the address changes, select an active device and click **Reconfigure**. Generate a replacement join code and send it privately to that worker. The old code expires immediately. In the Worker app, stop the previous connection if it is still running, paste the new code and click **Start worker** using the same data folder. The device ID, verification, Coordinator history, and queued local evidence carry over. Wait for active work to finish before replacing a reachable Worker's code. An optimization attempt whose lease already expired follows the usual late-result rules.

When a campaign opens in **Internet** mode, its results database keeps unconfirmed attempts reserved for their original Workers across Coordinator restarts. If an attempt stops renewing its lease, **Trials and attempts** and the **Trial pool** show **Awaiting worker**. Other trials can still dispatch. A Worker that reconnects can renew the same attempt and upload a saved result. If the Worker is permanently unavailable and you accept the risk of duplicating its run, select the held trial and click **Requeue held trial**.

To permanently delete a device, first remove it, then open **Removed devices**, select it and click **Delete**. Confirm to erase its enrollment, verification and attempt evidence from the Coordinator registry and linked campaign databases. Any historical best run blocks deletion. Campaigns are linked when opened with the same worker registry. Open older campaigns with that registry before deleting, and keep linked database files accessible. Exported copies and files on the Worker computer are managed separately.

For a stable address, provision a named Cloudflare Tunnel pointing to the Coordinatorâ€™s loopback HTTP port. Save `internet/managed.json` in the Coordinatorâ€™s app data folder with `{"url":"https://your-hostname","token":"your tunnel token"}`, or provide `TRIALFLEET_TUNNEL_URL` and `TRIALFLEET_TUNNEL_TOKEN` in its environment. Keep the token private. Add device inserts the stable hostname. Existing workers can switch from a temporary URL by editing Coordinator address once and retaining their credential.

For Local network mode, workers must reach the Coordinator over your LAN, VPN, or an SSH tunnel. If the suggested address is wrong, edit **Coordinator address** before creating the code.

### Behind the scenes

When other computers are allowed, the coordinator listens on all interfaces over HTTPS with a self-signed certificate it creates on first use. The join code carries the coordinator address, that worker's credential and the certificate, so the worker trusts exactly this coordinator. The worker saves them in its data folder. The coordinator stores only a hash of each credential.

### Command-line workers

On servers, WSL2 or Codespaces without the desktop app, open **Command-line setup** in the Add device window. It shows the address, the credential to save as `device.token` (`chmod 600` on Linux) and the exact command:

```bash
python3 worker.py --endpoint https://192.168.1.20:8765 --credential-file device.token --ca coordinator-ca.pem --state "$HOME/trialfleet-worker" --slots 1 --threads 4 --adapter-name my-workload --adapter-command python3 /path/to/evaluator.py
```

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

### Your own HTTPS certificate

The launcher's automatic certificate is enough for most teams. To use your own instead, the coordinator needs a reachable address and a certificate for the hostname that workers use. Configure firewall access for the agreed network and keep the private key on the coordinator.

```powershell
python app.py --campaign campaigns/mock.json --db .state/mock.sqlite --bind 0.0.0.0 --port 8765 --cert coordinator.crt --key coordinator.key
```

Set the worker endpoint to `https://coordinator.example:8765`. Pass `--ca team-ca.pem` for a private signing CA. Both ends require TLS for direct remote connections. A disabled worker can still upload late logs from attempts it owned. Late outcomes cannot affect rankings.

## Monitor, resume and finish

- **Trials and attempts** lists completed, failed and reassigned work. Open an attempt for settings, validation evidence and its live log tail. Export a history CSV for analysis. **Trade-offs** lists nondominated, verified attempts.
- **Devices** refreshes regularly. Open a worker to see its latest resource sample, processes, history and best verified attempt. Linux provides process-tree CPU, RSS and observed I/O through procfs or `psutil`. On Windows, install optional `psutil` for process counters. NVIDIA inventory and utilization describe the entire GPU. Per-process VRAM is shown when `nvidia-smi` exposes an allocation for a PID in the trial. Process-tree CPU uses 100% per logical core. Observed I/O may drop when child processes exit.
- **Pause dispatch** lets in-flight evaluations finish. Workers reconnect at 30, 60, 120, 240, 480, 960 and then 1920 seconds. To skip the remaining delay for a worker that is reachable again, select it under **Devices** and click **Reconnect**. An updated, running worker checks for that request every few seconds during backoff. The request stays queued until its next normal poll. If the machine or worker process stopped, restart the worker with its existing credential and state directory. Workers start at their configured maximum simultaneous trials. An out-of-memory result reduces the allowed slots and retries the affected trial with fewer threads. A passing run assigned at the reduced concurrency restores one slot, up to the configured maximum. The Devices tab shows the current allowance beside that maximum. The thresholds gate scheduling. Host or cgroup policy controls hard resource enforcement.
- Reopen the app with the same campaign and databases. Restart each worker with the same credential and spool. Optimization leases default to five minutes. An expired optimization job can be reassigned. A worker test stays assigned across disconnects, and completed evidence can be uploaded when its worker reconnects. The **Trial pool** shows queued, running, and finished trials plus planned seeds. Use **Run again** for a fresh trial with the same settings, **Interrupt trial** to stop a running attempt, or **Skip trial** to cancel queued work. The Coordinator selects the new entry after **Run again**. When an eligible Worker polls with a free slot, dispatch assigns queued work automatically. If a Worker claims a trial during **Skip trial** confirmation, the Coordinator names the assigned Worker. Earlier attempts and logs remain visible. If the dashboard cannot refresh, it flags stale data, clears its summary counters, and retries automatically.
- **Verify worker** lets the Coordinator operator approve an enrolled worker for the current qualification baseline after confirmation. It records manual approval without metrics or an artifact. Select **Test worker** later to require a measured test.
- The Worker uses its attempt spool as a durable outbox. Log and artifact uploads resume from the byte offset acknowledged by the Coordinator. During reporting, the Worker and Coordinator show the percentage of log and artifact bytes acknowledged. The trial remains in reporting until the result receipt is recorded. Switching to a new campaign with the same registry parks results belonging to the original results database. The Worker can accept new jobs and resumes parked uploads when their results database is reopened. Keep the same worker spool and Coordinator databases when reconnecting. An optimization evaluator can continue during a disconnect until its normal timeout. If its lease expires, a passing result that satisfies the usual validation can still win while the trial is queued or its replacement is running. The Coordinator tells the superseded Worker to stop on its next poll. Once the trial is settled, additional reports are recorded as late evidence and do not affect rankings.
- The Coordinator accepts up to 512 MiB of logs per attempt by default. Set `log_limit_mb` in the campaign to a value from 1 to 65,536 MiB. The local Worker log is retained when the Coordinator reaches that cap. Keep enough space for the logs, artifacts, SQLite and its transaction journals.
- **Commit verified improvements to local Git journal** records accepted improvements in a separate Git repository beside the database. Enabling it also records earlier improvements already in SQLite. Journal commits contain manifests, scores and artifact hashes.
- Configure automatic cleanup in the Worker JSON. It runs after the Coordinator confirms receipt of the result or late evidence. The Worker preserves logs, results, final artifacts and upload checkpoints. It retries cleanup failures and resumes unfinished cleanup after a restart. See **Connection log** in the Worker app for cleanup errors. Windows inhibits automatic sleep while a trial is active. Linux requests an inhibit lock through systemd when available.
- **Export best** writes an integrity-checked archive, outcome manifest and log. You can also export a verified Pareto point.


## Hosting the website on Vercel

The repository root holds a `vercel.json`. Vercel runs `scripts/build-site.sh`, which copies `site/`, the examples, the SDK and the benchmark charts into `public/`. It also turns the link-preview image into an absolute URL on the production domain.

1. In Vercel, choose **Add New â†’ Project** and import the `TrialFleet` repository.
2. Leave **Framework Preset** on *Other* and **Root Directory** at the repository root. The build settings come from `vercel.json`.
3. Deploy. Every push to `main` redeploys the site.

Releases are published on GitHub. For each version:

1. Bump `VERSION`, push, and run the **Desktop packages** workflow with the feed `https://github.com/Mazen91235/TrialFleet/releases/latest/download/releases.json`.
2. Download the `windows-x64` and `linux-x64` artifacts, then run `python build_desktop.py site --input <each packages.json> --asset-urls links.json --signing-key <private key>`. In `links.json`, map each archive name to `https://github.com/Mazen91235/TrialFleet/releases/download/vX.Y.Z/<name>`.
3. Create the GitHub release `vX.Y.Z` with the four archives plus `releases.json` and `releases.json.sig`.
4. Copy `releases.json`, `releases.json.sig` and `release-data.js` into `site/` and push, so the website's download buttons follow the new version. Set `SITE_URL` when building elsewhere, for example `SITE_URL=https://example.com sh scripts/build-site.sh`.
