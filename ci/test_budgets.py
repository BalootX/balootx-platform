"""Validate test budgets and report timings from the existing pytest receipts."""

import argparse
from datetime import UTC, date, datetime, timedelta
import json
import math
import os
from pathlib import Path
import re
import subprocess


ROOT = Path(__file__).resolve().parents[1]
BUDGETS = ".github/test-budgets.json"


def load() -> dict:
    return json.loads((ROOT / BUDGETS).read_bytes())


def validate(budget: dict, today: date, base: dict | None = None) -> None:
    from jsonschema import Draft202012Validator, FormatChecker

    schema = json.loads((ROOT / "ci/test-budgets.schema.json").read_bytes())
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(budget)
    measured = date.fromisoformat(budget["measured_on"])
    expires = date.fromisoformat(budget["expires_on"])
    slow = budget["slow_tests"]
    if not measured <= today or not measured < expires <= measured + timedelta(days=30):
        raise ValueError("Slow-test evidence must be current and expire within 30 days of measurement.")
    if slow and today >= expires:
        raise ValueError(f"Slow-test budget expired on {expires}. Remove the exceptions after fixing the tests.")
    for name, layer in budget["layers"].items():
        if layer["p95_seconds"] > layer["timeout_seconds"]:
            raise ValueError(f"{name} p95 exceeds its timeout.")
    for node, record in slow.items():
        if record["p95_seconds"] <= budget["layers"][record["layer"]]["p95_seconds"]:
            raise ValueError(f"{node} does not exceed its p95 target.")
    if base is not None:
        if budget["layers"] != base["layers"] or expires > date.fromisoformat(base["expires_on"]):
            raise ValueError("Existing test limits and expiry cannot be relaxed.")
        if any(base["slow_tests"].get(node) != record for node, record in slow.items()):
            raise ValueError("The existing slow-test list can only shrink.")
        for path in budget["python_files"].keys() | base["python_files"].keys():
            if python_timeout(budget, path) > python_timeout(base, path):
                raise ValueError(f"{path} cannot move to a slower layer.")


def base_budget(sha: str) -> dict | None:
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("Test budget validation requires the exact pull request base SHA.")
    git = ["git", "--no-replace-objects", "-C", str(ROOT)]
    if not subprocess.check_output([*git, "ls-tree", sha, "--", BUDGETS], timeout=10):
        return None
    return json.loads(subprocess.check_output([*git, "show", f"{sha}:{BUDGETS}"], timeout=10))


def python_timeout(budget: dict, node: str) -> int:
    layer = budget["python_files"].get(node.partition("::")[0], "integration")
    slow = budget["slow_tests"].get(node)
    if slow is None:
        return budget["layers"][layer]["timeout_seconds"]
    standard = budget["layers"][slow["layer"]]["timeout_seconds"]
    if slow["p95_seconds"] <= standard:
        return standard
    return math.ceil(slow["p95_seconds"] * 1.25)


def slowest_pytest(receipts: Path) -> list[tuple[float, str]]:
    batches = [*receipts.glob("*/*.execution.json"), *receipts.glob("*/execution-*.json")]
    timings = {}
    for batch in batches:
        for node, phases in json.loads(batch.read_bytes())["reports"].items():
            if any(phase["phase"] == "call" for phase in phases):
                seconds = sum(phase["seconds"] for phase in phases)
                timings[node] = max(timings.get(node, 0), seconds)
    if not timings:
        raise ValueError("The shards did not produce pytest case timings.")
    return sorted(((seconds, node) for node, seconds in timings.items()), reverse=True)[:10]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base")
    parser.add_argument("--summarize", type=Path)
    args = parser.parse_args()
    if args.summarize is not None:
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as output:
            print("### Ten slowest cases in the main Python shards\n", file=output)
            for seconds, node in slowest_pytest(args.summarize):
                print(f"- {seconds:.3f}s `{node}`", file=output)
        return
    validate(load(), datetime.now(UTC).date(), base_budget(args.base) if args.base else None)


if __name__ == "__main__":
    main()
