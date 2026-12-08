"""Measure agent instructions and enforce the pull request context budget."""

import json
import os
from pathlib import Path
import subprocess
import sys

from ci.critical_review import git, pull_request_merge

CONTEXT_FILES = ("AGENTS.md", "CLAUDE.md")
BUDGET = Path("ci/agent-context-budget.json")
GROWTH_LABEL = "context-increase"


def utf8_sizes(read_file):
    sizes = {}
    for path in CONTEXT_FILES:
        content = read_file(path)
        content.decode("utf-8")
        sizes[path] = len(content)
    return sizes


def live_pr_labels(live, number, base, head):
    if type(number) is not int or number < 1:
        raise ValueError("The context budget requires a valid PR number.")
    reason = "Live PR labels are unavailable or do not match the checked PR head and base."
    try:
        labels = live["labels"]
        if (
            live["number"] != number
            or live["state"] != "open"
            or live["base"]["sha"] != base
            or live["head"]["sha"] != head
            or not isinstance(labels, list)
            or any(not isinstance(label["name"], str) or not label["name"] for label in labels)
        ):
            raise ValueError(reason)
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError(reason) from error
    return {label["name"] for label in labels}


def check_pr_growth(pull_request, live, read_git=git):
    checkout, base = pull_request_merge(read_git, pull_request["head"]["sha"])
    if base != pull_request["base"]["sha"]:
        raise ValueError("Context budget checkout does not match the PR event base.")

    labels = live_pr_labels(live, pull_request["number"], base, pull_request["head"]["sha"])
    previous = utf8_sizes(lambda path: read_git("show", f"{base}:{path}"))
    proposed = utf8_sizes(lambda path: read_git("show", f"{checkout}:{path}"))
    before, after = sum(previous.values()), sum(proposed.values())
    if after > before and GROWTH_LABEL not in labels:
        raise ValueError(
            f"Agent context grew from {before} to {after} UTF-8 bytes. "
            f"Reduce the total or apply the {GROWTH_LABEL} PR label."
        )
    print(f"Agent context (UTF-8 bytes): base={previous}, proposed={proposed}")


if __name__ == "__main__":
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
        live = json.loads(Path(sys.argv[1]).read_bytes())
        check_pr_growth(event["pull_request"], live)
    except (IndexError, KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error)) from error
