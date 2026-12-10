"""Select pytest cases when the verifier has their required inputs."""

import ast
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
QUARANTINE_FLAG = "BALOOT_CI_FLAKY_QUARANTINE"
ARCHIVE_VERIFICATION_FLAG = "BALOOT_VERIFY_ARCHIVE"
GIT_CHECKOUT_MARK = "requires_git_checkout"
WITHOUT_GIT_CHECKOUT = f"not {GIT_CHECKOUT_MARK}"


def repository_test_files(root: Path) -> set[str]:
    return {path.relative_to(root).as_posix() for path in (root / "tests").glob("test_*.py")}


def _requires_git(mark: ast.AST) -> bool:
    if isinstance(mark, (ast.List, ast.Tuple)):
        return any(_requires_git(item) for item in mark.elts)
    if isinstance(mark, ast.Call):
        mark = mark.func
    return ast.unparse(mark) == f"pytest.mark.{GIT_CHECKOUT_MARK}"


def git_checkout_tests(root: Path, files: set[str]) -> tuple[set[str], set[str]]:
    """Read module and test markers without importing tests in a Git-free checkout."""
    checkout_files, checkout_nodes = set(), set()
    for file in sorted(files):
        source = (root / file).read_bytes()
        if GIT_CHECKOUT_MARK.encode("ascii") not in source:
            continue
        statements = ast.parse(source, filename=file).body
        if any(
            isinstance(statement, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "pytestmark" for target in statement.targets)
            and _requires_git(statement.value)
            for statement in statements
        ):
            checkout_files.add(file)
            continue
        for statement in statements:
            if (
                isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef))
                and statement.name.startswith("test_")
                and any(_requires_git(mark) for mark in statement.decorator_list)
            ):
                checkout_nodes.add(f"{file}::{statement.name}")
    return checkout_files, checkout_nodes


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
    files = repository_test_files(ROOT)
    source_only = []
    if argv and argv[0] == "--no-git":
        argv = argv[1:]
        checkout_files, _ = git_checkout_tests(ROOT, files)
        source_only = ["-m", WITHOUT_GIT_CHECKOUT, *(f"--ignore={file}" for file in sorted(checkout_files))]
    holds = historical_holds(ROOT, files)
    for node, reason in holds.items():
        print(f"HOLD {node}: {reason}", flush=True)
    raise SystemExit(subprocess.call([sys.executable, "-m", "pytest", *argv, *source_only,
                                     *(f"--deselect={node}" for node in holds)], cwd=ROOT,
                                    env=blocking_test_environment()))
