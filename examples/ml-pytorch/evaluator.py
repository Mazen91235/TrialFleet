"""Train a small PyTorch classifier and report validation accuracy and training time.

Runs on the GPU the worker assigned (CUDA_VISIBLE_DEVICES), or on CPU when none was.
Uses scikit-learn's bundled handwritten-digits dataset, so nothing is downloaded.

    pip install torch scikit-learn
"""
import sys
import time
from pathlib import Path

# trialfleet_sdk.py lives at the repository root. Copy it beside this file on a worker.
sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[2])]
from trialfleet_sdk import Trial, run  # noqa: E402


def evaluate(trial: Trial):
    try:
        import torch
        from sklearn.datasets import load_digits
        from sklearn.model_selection import train_test_split
    except ImportError as exc:
        trial.environment(f"Install torch and scikit-learn on this worker: {exc}")

    p, s = trial.params, trial.settings
    seed = s.get("seed", 0)
    torch.manual_seed(seed)
    torch.set_num_threads(trial.threads)
    device = torch.device("cuda" if trial.gpus and torch.cuda.is_available() else "cpu")
    trial.log(f"device={device} params={p}")

    data = load_digits()
    x = torch.tensor(data.data / 16.0, dtype=torch.float32)
    y = torch.tensor(data.target)
    # A fixed split: trials compare on validation data. The test split is only reported.
    x_rest, x_test, y_rest, y_test = train_test_split(x, y, test_size=.2, random_state=seed, stratify=y)
    x_train, x_val, y_train, y_val = train_test_split(x_rest, y_rest, test_size=.25, random_state=seed,
                                                      stratify=y_rest)
    x_train, y_train = x_train.to(device), y_train.to(device)

    model = torch.nn.Sequential(
        torch.nn.Linear(64, p["hidden"]), torch.nn.ReLU(), torch.nn.Dropout(p["dropout"]),
        torch.nn.Linear(p["hidden"], p["hidden"]), torch.nn.ReLU(), torch.nn.Dropout(p["dropout"]),
        torch.nn.Linear(p["hidden"], 10)).to(device)
    optimizers = {"adam": torch.optim.Adam, "sgd": lambda params, lr, weight_decay: torch.optim.SGD(
        params, lr=lr, momentum=.9, weight_decay=weight_decay)}
    optimizer = optimizers[p["optimizer"]](model.parameters(), lr=p["lr"], weight_decay=p["weight_decay"])
    loss_fn = torch.nn.CrossEntropyLoss()

    started = time.perf_counter()
    epochs = s.get("epochs", 30) if trial.verify else s.get("screen_epochs", 8)
    for _ in range(epochs):
        model.train()
        order = torch.randperm(len(x_train), device=device)
        for start in range(0, len(order), p["batch_size"]):
            batch = order[start:start + p["batch_size"]]
            optimizer.zero_grad()
            loss = loss_fn(model(x_train[batch]), y_train[batch])
            if not torch.isfinite(loss):
                trial.fail("Training diverged (non-finite loss)")
            loss.backward()
            optimizer.step()
    if device.type == "cuda":
        torch.cuda.synchronize()
    seconds = time.perf_counter() - started

    model.eval()
    with torch.no_grad():
        val_accuracy = (model(x_val.to(device)).argmax(1).cpu() == y_val).float().mean().item()
        test_accuracy = (model(x_test.to(device)).argmax(1).cpu() == y_test).float().mean().item()
    trial.log(f"val_accuracy={val_accuracy:.4f} test_accuracy={test_accuracy:.4f} seconds={seconds:.2f}")
    # Held-out accuracy is recorded for the final report, never used to choose trials.
    trial.report(device=str(device), test_accuracy=test_accuracy, torch=torch.__version__)
    if trial.verify:
        trial.check(val_accuracy > .5, "Verification run failed to learn")
        checkpoint = trial.folder / "model.pt"
        torch.save(model.state_dict(), checkpoint)
        trial.add_artifact(checkpoint)
    return {"val_accuracy": val_accuracy, "train_seconds": seconds}


if __name__ == "__main__":
    if sys.argv[1:] == ["check-config"]:
        import sklearn
        import torch
        print(f"Evaluator can import PyTorch {torch.__version__} and scikit-learn {sklearn.__version__}.")
    else:
        run(evaluate)
