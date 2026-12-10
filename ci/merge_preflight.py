"""Check that a PR's passing CI tested a base containing live main."""

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys


REPO = "BalootX/balootx-platform"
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


def checkout_sha(log: str, pr: int) -> str:
    # actions/checkout logs the checked-out object immediately after git log -1 --format=%H.
    # Only accept it in the pinned checkout step for this PR's synthetic merge ref.
    lines = [line.partition(" ")[2] for line in log.splitlines()]
    checkout_steps = [i for i, line in enumerate(lines) if re.fullmatch(
        r"##\[group\]Run actions/checkout@[0-9a-f]{40}", line,
    )]
    if len(checkout_steps) != 1:
        raise Refused("ci-gate has no unique pinned checkout log")
    start = checkout_steps[0] + 1
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("##[group]Run ")), len(lines))
    checkout = lines[start:end]
    ref = f"[command]/usr/bin/git checkout --progress --force refs/remotes/pull/{pr}/merge"
    reports = [i for i, line in enumerate(checkout) if line == "[command]/usr/bin/git log -1 --format=%H"]
    if checkout.count(ref) != 1 or len(reports) != 1 or not checkout.index(ref) < reports[0] < len(checkout) - 1:
        raise Refused("ci-gate checkout SHA could not be proved for this PR; start fresh CI")
    return sha(checkout[reports[0] + 1])


def api(request, path: str, permissions: str = "actions=read", *flags: str):
    return json.loads(request(permissions, *flags, f"repos/{REPO}/{path}"))


def tested_base(request, pr: int, head: str) -> str:
    pages = api(
        request, f"actions/workflows/ci.yml/runs?event=pull_request&status=completed&head_sha={head}&per_page=100",
        "actions=read", "--paginate", "--slurp",
    )
    listed_runs = [run for page in pages for run in page["workflow_runs"]]
    if not pages or pages[0]["total_count"] != len(listed_runs):
        raise Refused("GitHub returned an incomplete CI run list")
    runs = [run for run in listed_runs if any(pull["number"] == pr for pull in run["pull_requests"])]
    if not runs:
        raise Refused(f"no completed pull_request ci run for PR #{pr} at {head}")
    run = max(runs, key=lambda row: row["run_number"])
    run_id, attempt = run["id"], run["run_attempt"]
    if not all(type(value) is int and value > 0 for value in (run_id, attempt)) or (
        run["event"], run["status"], run["head_sha"], run["conclusion"]
    ) != ("pull_request", "completed", head, "success"):
        raise Refused(f"newest completed ci run for PR #{pr} did not succeed at {head}")

    response = api(request, f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
    jobs = response["jobs"]
    gates = [job for job in jobs if job["name"] == "ci-gate"]
    if response["total_count"] != len(jobs) or len(gates) != 1:
        raise Refused("ci run has no unique ci-gate result")
    gate = gates[0]
    job_id = gate["id"]
    if type(job_id) is not int or job_id < 1 or (
        gate["run_id"], gate["run_attempt"], gate["head_sha"], gate["status"], gate["conclusion"]
    ) != (run_id, attempt, head, "completed", "success"):
        raise Refused("ci-gate did not succeed at the exact head and run attempt")

    log = request(
        "actions=read", "--allow-escape-sequences", f"repos/{REPO}/actions/jobs/{job_id}/logs",
    )
    merge = checkout_sha(log, pr)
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
