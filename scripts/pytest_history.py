"""Select the optional historical comparisons when approved inputs are on the host."""

import ast
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
QUARANTINE_FLAG = "BALOOT_CI_FLAKY_QUARANTINE"
ARCHIVE_VERIFICATION_FLAG = "BALOOT_VERIFY_ARCHIVE"
SOURCE_ONLY_FILES = {"tests/test_performance_evidence.py", "tests/test_security_report.py"}
SOURCE_ONLY_NODES = {
    "tests/test_repository_structure.py::test_localization_history_receipt_copies_are_marked_generated",
    "tests/test_repository_structure.py::test_runtime_and_build_directories_are_not_tracked",
    "tests/test_repository_structure.py::test_workspace_root_is_the_repository_root",
}


def history_hold(variable: str, *, host_inputs: bool) -> str | None:
    if not isinstance(variable, str) or not re.fullmatch(r"BALOOT[A-Z0-9_]+", variable):
        raise ValueError("historical comparison requires a named input")
    if not host_inputs:
        return "optional history runs only in the host verifier with approved inputs"
    if variable not in os.environ:
        return f"optional historical input {variable} is unset"
    return None


def blocking_test_environment() -> dict[str, str]:
    return {name: value for name, value in os.environ.items() if name != QUARANTINE_FLAG}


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
                if mark.keywords or len(mark.args) != 1 or not isinstance(mark.args[0], ast.Constant):
                    raise ValueError(f"{node}: historical comparison requires a named input")
                if reason := history_hold(mark.args[0].value, host_inputs=host_inputs):
                    holds[node] = reason
    return holds


if __name__ == "__main__":
    argv = sys.argv[1:]
    source_only = []
    if argv and argv[0] == "--no-git":
        argv = argv[1:]
        source_only = [*(f"--ignore={file}" for file in sorted(SOURCE_ONLY_FILES)),
                       *(f"--deselect={node}" for node in sorted(SOURCE_ONLY_NODES))]
    files = {path.relative_to(ROOT).as_posix() for path in (ROOT / "tests").glob("test_*.py")}
    holds = historical_holds(ROOT, files)
    for node, reason in holds.items():
        print(f"HOLD {node}: {reason}", flush=True)
    raise SystemExit(subprocess.call([sys.executable, "-m", "pytest", *argv, *source_only,
                                     *(f"--deselect={node}" for node in holds)], cwd=ROOT,
                                    env=blocking_test_environment()))
