import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# The "app" starts a child that itself starts a grandchild, prints both PIDs, then ends abruptly or normally.
APP = r"""
import os, subprocess, sys, time
sys.path.insert(0, sys.argv[1])
from desktop_runtime import spawn_child
child = spawn_child([sys.executable, "-c",
    "import subprocess, sys, time; g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)']);"
    "print(g.pid, flush=True); time.sleep(120)"], stdout=subprocess.PIPE, text=True)
grandchild = int(child.stdout.readline())
print(child.pid, grandchild, flush=True)
if sys.argv[2] == "helper":
    from desktop_runtime import outlive_app_flags
    helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, creationflags=outlive_app_flags() | 0x00000008)
    print(helper.pid, flush=True)
os._exit(0) if sys.argv[2] in ("crash", "helper") else sys.exit(0)
"""


def alive(pid):
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return not Path(f"/proc/{pid}/status").exists() or "zombie" not in Path(f"/proc/{pid}/status").read_text()


class ChildProcessTests(unittest.TestCase):
    def run_app(self, mode):
        result = subprocess.run([sys.executable, "-c", APP, str(ROOT), mode], capture_output=True, text=True,
                                timeout=60)
        pids = [int(value) for value in result.stdout.split()]
        if mode == "helper":
            time.sleep(1)
            self.assertTrue(alive(pids.pop()), "the update helper must outlive the app")
        self.assertEqual(len(pids), 2, result.stderr)
        until = time.monotonic() + 10
        while any(alive(pid) for pid in pids) and time.monotonic() < until:
            time.sleep(0.2)
        self.assertFalse([pid for pid in pids if alive(pid)], f"left running after the app ended ({mode})")

    def test_children_stop_when_the_app_exits(self):
        self.run_app("exit")

    @unittest.skipUnless(os.name == "nt", "Windows job objects end children even after a crash")
    def test_children_stop_even_when_the_app_crashes(self):
        self.run_app("crash")

    @unittest.skipUnless(os.name == "nt", "Only Windows needs the update helper to leave the job")
    def test_update_helper_outlives_the_app(self):
        self.run_app("helper")


if __name__ == "__main__":
    unittest.main()
