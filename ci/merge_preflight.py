"""Check that a PR's passing CI tested a base containing live main."""

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ci.tier3 import CI_WORKFLOW, complete_page, require_unique_ids


REPO = "BalootX/balootx-platform"
COMMIT_SCREEN = f"{REPO}/.github/workflows/commit-screen.yml"
RUN_PAGE_SIZE = 100
SHA = re.compile(r"[0-9a-f]{40}")
PR_SNAPSHOT = """
query($owner: String!, $repo: String!, $pr: Int!) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $pr) { state baseRefName headRefOid autoMergeRequest { enabledAt } }
    ref(qualifiedName: "refs/heads/main") { target { oid } }
  }
}
"""


class Refused(ValueError):
    """The provider evidence does not authorize a merge."""


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise Refused("expected a positive PR number and --app-helper PATH")


def github(app_helper: Path, permissions: str, *args: str) -> str:
    org, repo = REPO.split("/")
    command = [
        sys.executable, "-I", str(app_helper), "--org", org, "--repo", repo,
        "--permissions", permissions, "gh", "api", "--hostname", "github.com", *args,
    ]
    try:
        return subprocess.run(command, check=True, capture_output=True, encoding="utf-8", timeout=30).stdout
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise Refused("GitHub evidence request failed; check App access and try again") from exc


def sha(value: str) -> str:
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise Refused("GitHub did not return a full commit SHA")
    return value


def snapshot(request, pr: int) -> tuple[str, str]:
    org, repo = REPO.split("/")
    data = json.loads(request(
        "contents=read,pull_requests=read", "graphql", "-f", f"query={PR_SNAPSHOT}",
        "-f", f"owner={org}", "-f", f"repo={repo}", "-F", f"pr={pr}",
    ))["data"]["repository"]
    pull = data["pullRequest"]
    if pull["state"] != "OPEN" or pull["baseRefName"] != "main":
        raise Refused(f"PR #{pr} must be open and target main")
    if pull["autoMergeRequest"] is not None:
        raise Refused(f"auto-merge is armed for PR #{pr}; disarm it and rerun")
    return sha(pull["headRefOid"]), sha(data["ref"]["target"]["oid"])


def api(request, path: str, permissions: str = "actions=read", *flags: str):
    return json.loads(request(permissions, *flags, f"repos/{REPO}/{path}"))


def tested_merge(request, pr: int, run: dict) -> str:
    record = api(request, f"actions/runs/{run['id']}/attempts/{run['run_attempt']}")
    identity = ("id", "run_attempt", "workflow_id", "path", "event", "head_sha", "status", "conclusion")
    if any(record[key] != run[key] for key in identity):
        raise Refused("GitHub workflow evidence is from a different CI run or attempt")

    # Relative calls resolve to the caller's commit and carry both @SHA and the caller ref.
    # Absolute calls retain their requested path suffix. SHA-pinned calls omit the ref.
    # Check every call so a nested workflow cannot introduce an alternate source.
    ref = f"refs/pull/{pr}/merge"
    references = record["referenced_workflows"] or []
    screen = [row for row in references if row["path"].partition("@")[0] == COMMIT_SCREEN]
    if len(screen) != 1:
        raise Refused("CI attempt has no unique commit-screen provenance for the PR merge ref")
    merge = sha(screen[0]["sha"])
    local_source = re.compile(rf"{re.escape(REPO)}/\.github/workflows/[\w.-]+@{merge}")
    if any(
        row.get("ref") != ref or row["sha"] != merge or not local_source.fullmatch(row["path"])
        for row in references
    ):
        raise Refused("CI attempt's reusable workflow sources disagree with the PR merge ref")
    return merge


def tested_base(request, pr: int, head: str) -> str:
    pages = api(
        request, f"actions/workflows/ci.yml/runs?event=pull_request&status=completed&head_sha={head}"
        f"&per_page={RUN_PAGE_SIZE}",
        "actions=read", "--paginate", "--slurp",
    )
    try:
        listed_runs = complete_page(pages, "workflow_runs", page_size=RUN_PAGE_SIZE)
        require_unique_ids(listed_runs, "CI runs")
    except ValueError as exc:
        raise Refused(str(exc)) from exc
    runs = [run for run in listed_runs if any(pull["number"] == pr for pull in run["pull_requests"])]
    if not runs:
        raise Refused(f"no completed pull_request ci run for PR #{pr} at {head}")
    run = max(runs, key=lambda row: row["run_number"])
    run_id, attempt = run["id"], run["run_attempt"]
    if type(attempt) is not int or attempt < 1 or (
        run["path"], run["event"], run["status"], run["head_sha"], run["conclusion"]
    ) != (CI_WORKFLOW, "pull_request", "completed", head, "success"):
        raise Refused(f"newest completed ci run for PR #{pr} did not succeed at {head}")

    jobs = complete_page(api(request, f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100"), "jobs")
    require_unique_ids(jobs, "workflow jobs")
    gates = [job for job in jobs if job["name"] == "ci-gate"]
    if len(gates) != 1:
        raise Refused("ci run has no unique ci-gate result")
    gate = gates[0]
    if (
        gate["run_id"], gate["run_attempt"], gate["head_sha"], gate["status"], gate["conclusion"]
    ) != (run_id, attempt, head, "completed", "success"):
        raise Refused("ci-gate did not succeed at the exact head and run attempt")

    merge = tested_merge(request, pr, run)
    commit = api(request, f"git/commits/{merge}", "contents=read")
    parents = commit["parents"]
    if commit["sha"] != merge or len(parents) != 2 or parents[1]["sha"] != head:
        raise Refused("ci-gate did not test a two-parent merge commit for the live PR head")
    return sha(parents[0]["sha"])


def preflight(request, pr: int) -> tuple[str, str, str]:
    head, main = snapshot(request, pr)
    base = tested_base(request, pr, head)
    if main != base:
        comparison = api(request, f"compare/{main}...{base}?per_page=1", "contents=read")
        if comparison["status"] != "ahead" or comparison["merge_base_commit"]["sha"] != main:
            raise Refused(f"CI tested stale base {base}, current main is {main}; update the PR and rerun CI")

    live_head, live_main = snapshot(request, pr)
    if live_head != head:
        raise Refused(f"PR #{pr} head moved during preflight; rerun for {live_head}")
    if live_main != main:
        raise Refused(f"main moved during preflight to {live_main}; rerun preflight")
    return head, base, main


def main(argv: list[str] | None = None) -> int:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("pr", type=int)
    parser.add_argument("--app-helper", type=Path, required=True, help="path to the project's App-token helper")
    try:
        args = parser.parse_args(argv)
        if args.pr < 1:
            raise Refused("PR number must be positive")
        head, base, live_main = preflight(lambda *call: github(args.app_helper, *call), args.pr)
    except Refused as exc:
        print(f"MERGE_PREFLIGHT: REFUSE {exc}")
        return 1
    except (KeyError, TypeError, ValueError):
        print("MERGE_PREFLIGHT: REFUSE GitHub returned incomplete or invalid evidence")
        return 1
    print(f"MERGE_PREFLIGHT: PASS {args.pr} {head} base={base} main={live_main}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
