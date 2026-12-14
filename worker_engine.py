"""Console helper for the packaged worker, evaluator and Windows loopback relay."""
import os
import sys

import evaluate
import worker
from desktop_runtime import FROZEN
from protocol import WINDOWS_LOOPBACK


def main():
    mode, *args = sys.argv[1:]
    if mode == "loopback":
        exec(WINDOWS_LOOPBACK, {})
    elif mode == "worker":
        worker.main(args)
    elif mode == "evaluate":
        # Restore the host library search path for the external course tools.
        if FROZEN and sys.platform.startswith("linux"):
            original = os.environ.pop("LD_LIBRARY_PATH_ORIG", None)
            os.environ.pop("LD_LIBRARY_PATH", None)
            if original:
                os.environ["LD_LIBRARY_PATH"] = original
        evaluate.main(args)
    elif mode == "update":
        from update_install import run_update
        run_update(*args)
    else:
        raise SystemExit(f"Unknown engine command: {mode}")


if __name__ == "__main__":
    main()
