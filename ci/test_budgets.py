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


def layer_for_case(budget: dict, node: str) -> str:
    path = node.partition("::")[0]
    if path.endswith(".py"):
        return budget["python_cases"].get(node, budget["python_files"].get(path, "integration"))
    return "browser"


def validate(budget: dict, today: date, base: dict | None = None) -> None:
    from jsonschema import Draft202012Validator, FormatChecker

    schema = json.loads((ROOT / "ci/test-budgets.schema.json").read_bytes())
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(budget)
    for name, layer in budget["layers"].items():
        if layer["p95_seconds"] > layer["timeout_seconds"]:
            raise ValueError(f"{name} p95 exceeds its timeout.")
    for node, record in budget["tests"].items():
        added = date.fromisoformat(record["added"])
        expires = date.fromisoformat(record["expires"])
        if not added <= today or not added <= expires <= added + timedelta(days=30):
            raise ValueError(f"{node} must have an added date and expire within 30 days.")
        if expires < today:
            raise ValueError(f"{node} expired on {expires}. Remove the exception after fixing the test.")
        if record["p95_seconds"] <= budget["layers"][layer_for_case(budget, node)]["p95_seconds"]:
            raise ValueError(f"{node} does not exceed its p95 target.")
    if base is not None:
        if budget["layers"] != base["layers"]:
            raise ValueError("Existing layer limits cannot be changed.")
        if any(base["tests"].get(node) != record for node, record in budget["tests"].items()):
            raise ValueError("The existing slow-test list can only shrink.")
        selectors = set().union(*(config[key] for config in (base, budget)
                                  for key in ("python_files", "python_cases", "tests")))
        for selector in sorted(selectors):
            if selector.startswith("tests/") and python_timeout(budget, selector) > python_timeout(base, selector):
                raise ValueError(f"{selector} cannot have a longer test deadline.")


def base_budget(sha: str) -> dict | None:
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("Test budget validation requires the exact pull request base SHA.")
    git = ["git", "--no-replace-objects", "-C", str(ROOT)]
    if not subprocess.check_output([*git, "ls-tree", sha, "--", BUDGETS], timeout=10):
        return None
    return json.loads(subprocess.check_output([*git, "show", f"{sha}:{BUDGETS}"], timeout=10))


def python_timeout(budget: dict, node: str) -> int:
    standard = budget["layers"][layer_for_case(budget, node)]["timeout_seconds"]
    slow = budget["tests"].get(node)
    if slow and slow["p95_seconds"] > standard:
        return math.ceil(slow["p95_seconds"] * 1.25)
    return standard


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
