"""Validate a trusted custom evaluator before the Worker accepts leases."""
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

PYTHON = re.compile(r"python(?:w|(?:\d+(?:\.\d+)*))?(?:\.exe)?$", re.IGNORECASE)
CHECK_IMPORTS = """
import ast
import sys
import tokenize
from pathlib import Path

source = Path(sys.argv[1])
sys.path.insert(0, str(source.parent))
with tokenize.open(source) as file:
    tree = ast.parse(file.read(), filename=str(source))
compile(tree, str(source), "exec")
if sys.argv[2] == "imports":
    imports = [item for item in tree.body if isinstance(item, (ast.Import, ast.ImportFrom))]
    scope = {"__file__": str(source), "__name__": "_trialfleet_check"}
    exec(compile(ast.Module(body=imports, type_ignores=[]), str(source), "exec"), scope)
"""


def check_evaluator(command, preflight, env=None, creationflags=0):
    path_env = (os.environ if env is None else env).get("PATH")
    if not shutil.which(command[0], path=path_env):
        raise ValueError(f"Evaluator executable not found: {command[0]}")
    with tempfile.TemporaryDirectory(prefix="trialfleet-evaluator-") as directory:
        def check(argv, timeout):
            try:
                result = subprocess.run(argv, cwd=directory, env=env, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        text=True, errors="replace", timeout=timeout, creationflags=creationflags)
            except subprocess.TimeoutExpired as exc:
                raise ValueError(f"Evaluator check timed out after {timeout} seconds") from exc
            if result.returncode:
                detail = result.stdout.strip()[-4000:]
                raise ValueError(f"Evaluator check exited with code {result.returncode}" +
                                 (f"\n{detail}" if detail else ""))

        executable = Path(command[0]).name
        if PYTHON.fullmatch(executable) or executable.lower() in {"py", "py.exe"}:
            # Preserve Python/launcher switches before the script.
            options = iter(enumerate(command[1:], 1))
            for index, argument in options:
                if argument in {"-W", "-X", "--check-hash-based-pycs"}:
                    next(options, None)
                    continue
                if argument == "-c":
                    break
                if argument == "-m":
                    module = next(options, (None, ""))[1]
                    check([*command[:index], "-c",
                           "import importlib.util, sys; "
                           "assert importlib.util.find_spec(sys.argv[1]), f'Module not found: {sys.argv[1]}'",
                           module], 30)
                    break
                if argument == "--":
                    _, argument = next(options, (None, ""))
                elif argument.startswith("-"):
                    continue
                script = Path(argument)
                if not script.is_absolute() or not script.is_file():
                    raise ValueError(f"Use an existing absolute Python evaluator path: {argument}")
                if script.suffix.lower() in {"", ".py", ".pyw"}:
                    mode = "syntax" if preflight else "imports"
                    check([*command[:index], "-c", CHECK_IMPORTS, str(script), mode], 30)
                break

        if preflight:
            check([*command, *preflight], 240)
