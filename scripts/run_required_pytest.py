"""Run explicitly selected pytest nodes and require a passing phase receipt for each."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from scripts.run_heavy_pytest import validate_execution
from scripts.windows_pytest import windows_bases, windows_inventory

ROOT = Path(__file__).resolve().parents[1]


def validate_windows_coverage(receipts: Path, head: str, root: Path = ROOT) -> dict:
    expected, _ = windows_inventory(root)
    result = {}
    for profile, selectors in expected.items():
        record = json.loads((receipts / f"python-{profile}" / "windows-execution.json").read_bytes())
        if record["head"] != head or record["profile"] != profile or record["selectors"] != sorted(selectors):
            raise ValueError(f"stale or incomplete Windows receipt for {profile}")
        nodes = record["nodes"]
        if not nodes or len(nodes) != len(set(nodes)) or windows_bases(nodes) != selectors:
            raise ValueError(f"missing or unexpected Windows nodes for {profile}")
        validate_execution(nodes, record["execution"])
        result[profile] = len(nodes)
    return {"head": head, "executed": sum(result.values()), "profiles": result}


def main() -> int:
    nodes = sys.argv[1:]
    profile = nodes[1] if len(nodes) == 2 and nodes[0] == "--platform" else None
    if profile is not None:
        nodes = sorted(windows_inventory(ROOT)[0][profile])
    selectors = set(nodes)
    if (not nodes or len(nodes) != len(set(nodes))
            or any(not node.startswith("tests/") or "::" not in node for node in nodes)):
        raise ValueError("expected unique, explicit repository pytest node IDs")
    with tempfile.TemporaryDirectory(prefix="baloot-required-") as runtime:
        receipt = Path(runtime) / "execution.json"
        env = {name: value for name, value in os.environ.items() if not name.startswith("PYTEST_")}
        env.update(BALOOT_CI_NODE_RECEIPT=str(receipt), PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
        command = [sys.executable, "-m", "pytest", "-q", "-o", "addopts=", "-p", "scripts.run_heavy_pytest"]
        if profile is not None:
            result = subprocess.run([*command, "--collect-only", *nodes], env=env, check=False)
            if result.returncode:
                return result.returncode
            collection = json.loads(receipt.read_bytes())
            receipt.unlink()
            nodes = collection["collected"]
            if (collection["exitstatus"] or collection["collectionIssues"] or collection["deselected"]
                    or len(nodes) != len(set(nodes)) or windows_bases(nodes) != selectors):
                raise ValueError("Windows collection did not cover every declared test")
        result = subprocess.run([*command, *nodes], env=env, check=False)
        if result.returncode:
            return result.returncode
        execution = json.loads(receipt.read_bytes())
        validate_execution(nodes, execution)
        if profile is not None:
            output = Path(os.environ["RUNNER_TEMP"]) / f"python-{profile}"
            output.mkdir(parents=True, exist_ok=True)
            record = {"head": os.environ["GITHUB_SHA"], "profile": profile, "selectors": sorted(selectors),
                      "nodes": nodes, "execution": execution}
            (output / "windows-execution.json").write_text(json.dumps(record) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
