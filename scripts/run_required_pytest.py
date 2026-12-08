"""Run explicitly selected pytest nodes and require a passing phase receipt for each."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from scripts.run_heavy_pytest import validate_execution
from scripts.run_isolated_pytest import ROOT, planned_deselections, windows_selectors


def main() -> int:
    nodes = sys.argv[1:]
    profile = nodes[1] if len(nodes) == 2 and nodes[0] == "--platform" else None
    if profile is not None:
        nodes = sorted(windows_selectors(ROOT)[profile])
    if (not nodes or len(nodes) != len(set(nodes))
            or any(not node.startswith("tests/") or "::" not in node for node in nodes)):
        raise ValueError("expected unique, explicit repository pytest node IDs")
    with tempfile.TemporaryDirectory(prefix="baloot-required-") as runtime:
        receipt = Path(runtime) / "execution.json"
        env = {name: value for name, value in os.environ.items() if not name.startswith("PYTEST_")}
        env.update(BALOOT_CI_NODE_RECEIPT=str(receipt), PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
        command = [sys.executable, "-m", "pytest", "-q", "-o", "addopts=", "-p", "scripts.run_heavy_pytest"]
        if profile is not None:
            collection = subprocess.run([*command, "--collect-only", *nodes], env=env, check=False)
            if collection.returncode:
                return collection.returncode
            evidence = json.loads(receipt.read_bytes())
            receipt.unlink()
            collected = evidence["collected"]
            if (evidence["exitstatus"] or evidence["collectionIssues"] or evidence["deselected"]
                    or planned_deselections(collected, set(nodes)) != set(collected)
                    or {node.split("[", 1)[0] for node in collected} != set(nodes)):
                raise ValueError("platform collection did not cover every declared test")
            nodes = collected
        result = subprocess.run([*command, *nodes], env=env, check=False)
        if result.returncode:
            return result.returncode
        validate_execution(nodes, json.loads(receipt.read_bytes()), allow_quarantine=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
