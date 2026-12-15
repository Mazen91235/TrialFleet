<div align="center">

<img src="site/favicon.svg" width="76" alt="TrialFleet logo">

# TrialFleet

**Turn every spare machine into one optimizer.**

Distributed, fault-tolerant experiment search for ML training, chip-design flows, simulations, and anything else you can run and score.
Windows and Linux desktop apps · GPU-aware workers · Bayesian (TPE) search · verified results

<img src="site/og-image.jpg" width="820" alt="TrialFleet: coordinator dashboard during a PyTorch hyper-parameter search on two workers">

</div>

---

## Why

Tuning anything expensive, like a neural network, an OpenROAD flow or a CFD solver, comes down to running many independent trials and keeping the best one. Most teams do this by hand on one machine, while laptops and GPU boxes sit idle and a lucky result gets mistaken for a real one.

TrialFleet runs those trials on **every machine your team owns**. A coordinator proposes each next trial with a Bayesian model that learns from every result, failures included. Workers run your evaluator, wherever it lives, and stream back metrics, logs and artifacts. A new best only counts after it is **re-run on a second machine**.

<table>
<tr>
<td width="50%"><img src="docs/images/coordinator.png" alt="Coordinator dashboard"><br><sub><b>Coordinator.</b> Live KPIs, trials, devices, Pareto trade-offs and the verified best result. This is a real run: 40 PyTorch trials on 2 workers in about 5 minutes, reaching 0.981 validation accuracy.</sub></td>
<td width="50%"><img src="docs/images/worker.png" alt="Worker app"><br><sub><b>Worker.</b> Connect a machine by pasting one join code. It runs the mock, VLSI (WSL2) or any custom evaluator and shows its own jobs and logs.</sub></td>
</tr>
</table>

## Features

| | |
|---|---|
| **Search that learns** | Tree-structured Parzen Estimator with adaptive per-point kernels, a shrinking trust region around the best result, and space-filling startup. It handles choice lists, integer and float ranges, log scales, and spaces too large to enumerate. Grid, random and local search are built in, and you can plug in your own `propose()`. |
| **Any workload** | The evaluator is a command that reads `request.json` and writes `result.json`, in any language or toolchain. The optional [Python SDK](trialfleet_sdk.py) turns it into a single `evaluate(trial)` function. |
| **GPU-aware** | A campaign can require `gpus: N` per trial. Each worker gives every trial its own devices through `CUDA_VISIBLE_DEVICES` / `HIP_VISIBLE_DEVICES` and only takes work it can place. |
| **Multi-objective** | Minimise or maximise any number of metrics, with scales, weights, hard constraints and a Pareto front. |
| **Trustworthy results** | Worker tests check every machine against a known answer before it gets real work. Promising results are re-run on a second machine. Non-finite metrics are rejected, and artifacts carry SHA-256 checksums. |
| **Fault tolerant** | Leases expire and are reassigned, and lost workers back off and reconnect. OOM halves a worker's slots, like a TCP congestion window. Nothing is lost or counted twice, as the fleet benchmark shows under a worker outage. |
| **Desktop apps** | Tk apps for Windows and Linux (WSL2-aware), plus a headless CLI. Add a worker by pasting one join code. Built-in guided tours walk new users through every step. Updates are required at startup, signed with Ed25519 and checksummed, then applied with automatic rollback. |

## How it works

```mermaid
flowchart LR
    C[campaign.json<br/>space · objectives · budget] --> P
    subgraph Coordinator
      P[TPE proposer] --> L[Lease scheduler]
      L --> J[(SQLite journal)]
      J --> V[Verify & export]
    end
    L -- HTTPS leases --> W1[Worker · Windows + GPU]
    L -- HTTPS leases --> W2[Worker · Linux 32 cores]
    L -- HTTPS leases --> W3[Worker · WSL2]
    W1 & W2 & W3 -- metrics · logs · artifacts --> J
```

1. **Describe the search.** Write a campaign JSON with knobs, objectives, constraints and a budget.
2. **Plug in your evaluator.** Use any command, or `trialfleet_sdk.run(evaluate)`.
3. **Add machines.** Create a join code in the coordinator and paste it into the Worker app. Each worker passes a worker test, then pulls trials.
4. **Get a verified winner.** Export the best run with artifacts, logs and checksums.

## Quickstart

```bash
git clone <this repository> trialfleet && cd trialfleet
python -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt

python app.py                                      # coordinator with the mock campaign
```

In the coordinator, open **Devices → Start local mock worker**, then **Start dispatch**. To try a real deep-learning search, install PyTorch and scikit-learn, then:

```bash
python app.py --campaign examples/ml-pytorch/campaign.json --db .state/ml.sqlite
```

Then in the coordinator click **Devices → Add device → Create join code**, and in the Worker app paste the code, choose **Custom** with `examples/ml-pytorch/worker.json`, and click **Start worker**.

Prebuilt apps are on the download site, which `build_desktop.py site` generates. See [docs/operations.md](docs/operations.md) for devices, HTTPS, resuming, releases and updates.

## Bring your own project

```python
# evaluator.py
from trialfleet_sdk import run

def evaluate(trial):
    acc, secs = train(lr=trial.params["lr"], hidden=trial.params["hidden"],
                      threads=trial.threads)          # GPUs already pinned
    trial.add_artifact("model.pt")
    return {"val_accuracy": acc, "train_seconds": secs}

if __name__ == "__main__":
    run(evaluate)
```

```jsonc
// campaign.json
{
  "adapter": "ml-pytorch",
  "space": {
    "lr":        {"type": "float", "low": 1e-4, "high": 0.3, "log": true},
    "hidden":    {"type": "int",   "low": 16,   "high": 512, "log": true},
    "optimizer": ["adam", "sgd"]
  },
  "objectives": {
    "val_accuracy":  {"direction": "max", "scale": 0.05},
    "train_seconds": {"direction": "min", "scale": 10, "weight": 0.25}
  },
  "constraints": {"val_accuracy": {"min": 0.5}},
  "score_label": "Best val accuracy", "score_metric": "val_accuracy",
  "gpus": 1, "budget": 40, "seconds": 600, "threads": 4
}
```

| Example | What it shows |
|---|---|
| [`examples/quickstart`](examples/quickstart) | The smallest complete setup: campaign, worker test, worker config and a pure-Python evaluator. |
| [`examples/ml-pytorch`](examples/ml-pytorch) | PyTorch MLP tuning with log-scaled ranges, two objectives, a constraint, CPU and one-GPU-per-trial variants, and a model artifact. Test accuracy is reported but never optimised. |
| [`examples/vlsi-ppa`](examples/vlsi-ppa) | Power, performance and area tuning of a systolic convolution accelerator through LibreLane on SKY130. Includes a clock probe, a 25 ns worker test, and an example evaluator. |

The full contract is in the [team setup guide](site/skills/team-setup.md). It is written so you can hand it to a coding assistant along with your repository.

## Benchmarks

All numbers come from `python benchmark.py`, which writes [`docs/benchmarks/results.json`](docs/benchmarks/results.json) and the charts below. Search problems report the median, over 20 seeds, of the best regret after 50 trials (lower is better).

| Problem | TPE (default) | Local search | Random |
|---|---:|---:|---:|
| Mixed hyper-parameters (choice + int + log-float) | **0.043** | 0.074 | 0.727 |
| Branin (2-D continuous) | **0.014** | 0.023 | 0.874 |
| Hartmann-6 (6-D continuous) | 0.687 | **0.567** | 1.677 |
| Flow tuning with a region where runs crash | **0.114** | 0.114 | 0.241 |
| Deceptive 16×16 grid, two basins (hit rate for the global optimum) | **100%** | 80% | 25% (grid 0%) |

<p>
<img src="docs/benchmarks/hyperparameters.svg" width="49%" alt="Mixed hyper-parameter benchmark">
<img src="docs/benchmarks/fleet.svg" width="49%" alt="Fleet scaling benchmark">
</p>

**Fleet scaling** uses the real coordinator store on a simulated clock: 64 ten-minute trials on workers of mixed speed, with worker 0 (the fastest) offline from 0.5 h to 1.0 h.

| Workers | Wall-clock | Speed-up | Utilisation | Leases reassigned | Trials finished |
|---:|---:|---:|---:|---:|---:|
| 1 | 11.0 h | 1.0× | 100% | 0 | 64 / 64 |
| 2 | 6.7 h | 1.6× | 95% | 1 | 64 / 64 |
| 4 | 3.7 h | 3.0× | 93% | 1 | 64 / 64 |
| 8 | 2.0 h | **5.6×** | 92% | 1 | 64 / 64 |

Speed-up is below linear because the added workers are 1–1.6× slower than worker 0, which is also the one that drops out. No trial is lost or counted twice.

## Project layout

| Path | Purpose |
|---|---|
| `app.py`, `coordinator_app.py` | Coordinator HTTP service, desktop dashboard and launcher |
| `worker.py`, `worker_app.py` | Worker engine (leases, GPU pinning, OOM back-off, reconnect) and desktop app |
| `search.py` | Search spaces, TPE, grid, random and local policies, scoring, Pareto |
| `store.py` | SQLite journal: trials, leases, attempts, verification, worker registry |
| `trialfleet_sdk.py` | Python evaluator SDK |
| `build_desktop.py`, `update_install.py` | PyInstaller packages, signed release feed, self-update |
| `site/` | Landing page, downloads and docs |
| `benchmark.py` | Search-quality and fleet-throughput benchmarks |

Run the 36 tests with `python -m unittest discover -s tests -q`.

## Security notes

Each device has its own bearer credential, and the coordinator stores only a hash of it. Keep `device.token` files out of chat, logs and Git. Workers on other computers connect over HTTPS with a certificate the coordinator creates and the join code pins ([guide](docs/operations.md#add-a-worker)). Release manifests are signed with an Ed25519 key that never leaves the publisher's machine. Evaluator commands are configured locally on each worker, so the coordinator can send parameters but never commands.
