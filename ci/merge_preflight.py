"""Check that a PR's passing CI tested a base containing live main."""

import argparse
from datetime import datetime
import json
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ci.tier3 import CI_WORKFLOW, complete_page, require_unique_ids, utc_timestamp


REPO = "BalootX/balootx-platform"
COMMIT_SCREEN = f"{REPO}/.github/workflows/commit-screen.yml"
RUN_PAGE_SIZE = 100
RUN_IDENTITY = ("id", "run_number", "run_attempt", "workflow_id", "path", "event", "head_sha", "status", "conclusion")
SHA = re.compile(r"[0-9a-f]{40}")
PR_SNAPSHOT = """
query($owner: String!, $repo: String!, $pr: Int!) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $pr) {
      state baseRefName headRefOid autoMergeRequest { enabledAt }
      timelineItems(itemTypes: [BASE_REF_CHANGED_EVENT], last: 1) {
        nodes { ... on BaseRefChangedEvent { id createdAt currentRefName } }
      }
    }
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


def snapshot(request, pr: int) -> tuple[str, str, tuple[str, datetime] | None]:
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
    changes = pull["timelineItems"]["nodes"]
    if not isinstance(changes, list) or len(changes) > 1:
        raise Refused("GitHub returned incomplete or invalid evidence")
    target_change = None
    if changes:
        change, = changes
        if change["currentRefName"] != "main":
            raise Refused("PR target history disagrees with live main")
        if not isinstance(change["id"], str) or not change["id"]:
            raise Refused("GitHub returned incomplete or invalid evidence")
        target_change = (change["id"], utc_timestamp(change["createdAt"]))
    return sha(pull["headRefOid"]), sha(data["ref"]["target"]["oid"]), target_change


def api(request, path: str, permissions: str = "actions=read", *flags: str):
    return json.loads(request(permissions, *flags, f"repos/{REPO}/{path}"))


def tested_merge(request, pr: int, run: dict) -> str:
    record = api(request, f"actions/runs/{run['id']}/attempts/{run['run_attempt']}")
    if any(record[key] != run[key] for key in RUN_IDENTITY):
        raise Refused("GitHub workflow evidence is from a different CI run or attempt")

    # Relative calls resolve to the caller's commit and carry both @SHA and the caller ref.
    # Absolute calls retain their requested path suffix. SHA-pinned calls omit the ref.
    # Check every call so a nested workflow cannot introduce an alternate source.
    ref = f"refs/pull/{pr}/merge"
    references = record["referenced_workflows"] or []
    if not isinstance(references, list) or any(not isinstance(row["path"], str) for row in references):
        raise Refused("GitHub returned incomplete or invalid evidence")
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


def latest_run(request, pr: int, head: str) -> dict:
    pages = api(
        request, f"actions/workflows/ci.yml/runs?event=pull_request&head_sha={head}"
        f"&per_page={RUN_PAGE_SIZE}",
        "actions=read", "--paginate", "--slurp",
    )
    try:
        listed_runs = complete_page(pages, "workflow_runs", page_size=RUN_PAGE_SIZE)
        require_unique_ids(listed_runs, "CI runs")
    except ValueError as exc:
        raise Refused(str(exc)) from exc
    # An unassociated run at this head could supersede the recorded success.
    runs = [run for run in listed_runs if not run["pull_requests"] or any(
        pull["number"] == pr for pull in run["pull_requests"]
    )]
    if not runs:
        raise Refused(f"no pull_request ci run for PR #{pr} at {head}")
    run_numbers = [run["run_number"] for run in runs]
    if any(type(number) is not int or number < 1 for number in run_numbers) or len(set(run_numbers)) != len(runs):
        raise Refused("GitHub did not establish the order of CI runs")
    run = max(runs, key=lambda row: row["run_number"])
    pulls = [pull for pull in run["pull_requests"] or [] if pull["number"] == pr]
    if len(pulls) != 1 or pulls[0]["base"]["ref"] != "main":
        raise Refused(f"the latest ci run at {head} has no unique association with PR #{pr} targeting main")
    attempt = run["run_attempt"]
    if type(attempt) is not int or attempt < 1 or (
        run["path"], run["event"], run["status"], run["head_sha"], run["conclusion"]
    ) != (CI_WORKFLOW, "pull_request", "completed", head, "success"):
        raise Refused(f"latest ci run for PR #{pr} did not succeed at {head}")
    return run


def tested_base(request, pr: int, head: str, run: dict, target_changed_at: datetime | None) -> str:
    run_id, attempt = run["id"], run["run_attempt"]
    response = api(request, f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
    try:
        jobs = complete_page(response, "jobs")
        require_unique_ids(jobs, "workflow jobs")
    except ValueError as exc:
        raise Refused(str(exc)) from exc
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
    # A rerun can still use a synthetic merge from before the PR targeted main.
    if target_changed_at is not None and utc_timestamp(commit["committer"]["date"]) <= target_changed_at:
        raise Refused("the tested merge predates or coincides with the PR retarget; start fresh CI on main")
    return sha(parents[0]["sha"])


def preflight(request, pr: int) -> tuple[str, str, str]:
    head, main, target_change = snapshot(request, pr)
    run = latest_run(request, pr, head)
    base = tested_base(request, pr, head, run, target_change[1] if target_change else None)
    if base != main:
        raise Refused(f"CI tested a different base {base}, current main is {main}; update the PR and rerun CI")

    live_run = latest_run(request, pr, head)
    if any(live_run[key] != run[key] for key in RUN_IDENTITY):
        raise Refused(f"CI run or attempt changed during preflight for PR #{pr}; rerun preflight")

    live_head, live_main, live_target_change = snapshot(request, pr)
    if live_head != head:
        raise Refused(f"PR #{pr} head moved during preflight; rerun for {live_head}")
    if live_main != main:
        raise Refused(f"main moved during preflight to {live_main}; rerun preflight")
    if live_target_change != target_change:
        raise Refused(f"PR #{pr} target changed during preflight; rerun preflight")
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
    except (KeyError, TypeError, ValueError, RecursionError):
        print("MERGE_PREFLIGHT: REFUSE GitHub returned incomplete or invalid evidence")
        return 1
    print(f"MERGE_PREFLIGHT: PASS {args.pr} {head} base={base} main={live_main}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
