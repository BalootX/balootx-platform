"""Validate CI settings and check open PRs against the configured lane cap."""

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import subprocess

from jsonschema import Draft202012Validator


ROOT = Path(__file__).resolve().parents[1]


def load_config(path: str, schema_path: str) -> dict:
    config = json.loads((ROOT / path).read_bytes())
    schema = json.loads((ROOT / schema_path).read_bytes())
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(config)
    return config


def settings() -> dict:
    config = load_config(".github/ci-settings.json", "ci/ci-settings.schema.json")
    task_names = [row["name"] for row in config.get("tasks", [])]
    if len(task_names) != len(set(task_names)):
        raise ValueError("CI setting tasks must have unique names.")
    return config


def limits() -> dict:
    return load_config("ci/hosted-limits.json", "ci/hosted-limits.schema.json")


def check_lane(config: dict, limit: int, pulls: list[dict], number: int) -> None:
    allowed = {f"lane:{lane}" for lane in config["lanes"]}
    by_number = {
        pr["number"]: [label["name"] for label in pr["labels"] if label["name"].startswith("lane:")]
        for pr in pulls
    }
    if len(by_number) != len(pulls) or number not in by_number:
        raise ValueError(f"Open pull request census is incomplete for #{number}")
    labels = by_number[number]
    if len(labels) != 1 or labels[0] not in allowed:
        raise ValueError(f"PR #{number} requires exactly one configured lane label.")
    counts = Counter(label for labels in by_number.values() for label in set(labels) & allowed)
    lane = labels[0]
    if counts[lane] > limit:
        raise ValueError(f"{lane} has {counts[lane]} open PRs including drafts. Its limit is {limit}.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pr", type=int)
    args = parser.parse_args()
    config = settings()
    limit = limits()["open_pr_limit"]
    if args.pr is not None:
        repo = os.environ["GITHUB_REPOSITORY"]
        output = subprocess.check_output(
            ["gh", "api", "--paginate", "--slurp", f"repos/{repo}/pulls?state=open&per_page=100"],
            timeout=30,
        )
        pulls = [pr for page in json.loads(output) for pr in page]
        check_lane(config, limit, pulls, args.pr)


if __name__ == "__main__":
    main()
