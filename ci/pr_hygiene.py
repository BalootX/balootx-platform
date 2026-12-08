"""Validate CI settings and check open PRs against the configured lane cap."""

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import subprocess

from jsonschema import Draft202012Validator


ROOT = Path(__file__).resolve().parents[1]


def settings() -> dict:
    config = json.loads((ROOT / ".github/ci-settings.json").read_bytes())
    schema = json.loads((ROOT / "ci/ci-settings.schema.json").read_bytes())
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(config)
    return config


def check_lane(config: dict, pulls: list[dict], number: int) -> None:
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
    limit = config["open_pr_limit"]
    if counts[lane] > limit:
        raise ValueError(f"{lane} has {counts[lane]} open PRs including drafts. Its limit is {limit}.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pr", type=int)
    args = parser.parse_args()
    config = settings()
    if args.pr is not None:
        repo = os.environ["GITHUB_REPOSITORY"]
        output = subprocess.check_output(
            ["gh", "api", "--paginate", "--slurp", f"repos/{repo}/pulls?state=open&per_page=100"],
            timeout=30,
        )
        pulls = [pr for page in json.loads(output) for pr in page]
        check_lane(config, pulls, args.pr)


if __name__ == "__main__":
    main()
