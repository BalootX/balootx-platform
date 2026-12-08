"""Select the optional historical comparisons when approved inputs are on the host."""

import ast
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def historical_holds(root: Path, files: set[str], *, host_inputs: bool = False) -> dict[str, str]:
    holds = {}
    for file in sorted(files):
        source = (root / file).read_bytes()
        if b"requires_private_inputs" not in source:
            continue
        for test in ast.parse(source, filename=file).body:
            if not isinstance(test, (ast.FunctionDef, ast.AsyncFunctionDef)) or not test.name.startswith("test_"):
                continue
            for mark in test.decorator_list:
                if not isinstance(mark, ast.Call) or ast.unparse(mark.func) != "pytest.mark.requires_private_inputs":
                    continue
                node = f"{file}::{test.name}"
                if (mark.keywords or len(mark.args) != 1 or not isinstance(mark.args[0], ast.Constant)
                        or not isinstance(mark.args[0].value, str)
                        or not re.fullmatch(r"BALOOT[A-Z0-9_]+", mark.args[0].value)):
                    raise ValueError(f"{node}: historical comparison requires a named input")
                variable = mark.args[0].value
                supplied = os.environ.get(variable)
                if not host_inputs:
                    holds[node] = "optional history runs only in the host verifier with approved inputs"
                elif not supplied or not Path(supplied).exists():
                    holds[node] = f"optional historical input {variable} is unavailable"
    return holds


if __name__ == "__main__":
    files = {path.relative_to(ROOT).as_posix() for path in (ROOT / "tests").glob("test_*.py")}
    holds = historical_holds(ROOT, files)
    for node, reason in holds.items():
        print(f"HOLD {node}: {reason}", flush=True)
    raise SystemExit(subprocess.call([sys.executable, "-m", "pytest", *sys.argv[1:],
                                     *(f"--deselect={node}" for node in holds)], cwd=ROOT))
