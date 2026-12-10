"""Validate hosted test budgets and their expiry dates."""

import argparse
from datetime import UTC, date, datetime, timedelta
import json
import math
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


def measured_seconds(record: dict) -> float:
    if "upper_bound_seconds" in record:
        return record["upper_bound_seconds"]
    return record["p95_seconds"]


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
        if added > today or not added < expires <= added + timedelta(days=30):
            raise ValueError(f"{node} must have an added date and expire within 30 days.")
        if today >= expires:
            raise ValueError(f"{node} expired on {expires}. Remove the exception after fixing the test.")
        if measured_seconds(record) <= budget["layers"][layer_for_case(budget, node)]["p95_seconds"]:
            raise ValueError(f"{node} has no timing evidence above its layer target.")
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
    if slow:
        seconds = measured_seconds(slow)
        if seconds > standard:
            return math.ceil(seconds * 1.25)
    return standard


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base")
    args = parser.parse_args()
    validate(load(), datetime.now(UTC).date(), base_budget(args.base) if args.base else None)


if __name__ == "__main__":
    main()
