"""Measure agent instructions and enforce the pull request context budget."""

import json
import os
from pathlib import Path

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


def check_pr_growth(pull_request, read_git=git):
    checkout, base = pull_request_merge(read_git, pull_request["head"]["sha"])
    if base != pull_request["base"]["sha"]:
        raise ValueError("Context budget checkout does not match the PR event base.")

    labels = {entry["name"] for entry in pull_request["labels"]}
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
        check_pr_growth(event["pull_request"])
    except ValueError as error:
        raise SystemExit(str(error)) from error
