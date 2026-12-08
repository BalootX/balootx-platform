"""Verify referenced Bugs and pytest receipts against GitHub's read-only API."""

import argparse
from datetime import datetime
from functools import lru_cache
from hashlib import sha256
from html import escape
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
from zipfile import BadZipFile, ZipFile

from ci import flaky_quarantine

_SHARD = re.compile(r"(?P<job>python-(?:fast-run|backend-run|heavy))-(?P<python>[0-9]+\.[0-9]+)-[1-9][0-9]*")
_AFFECTED = re.compile(r"python-affected-results-(?P<python>[0-9]+\.[0-9]+)")
_NODE_RECEIPT = re.compile(r"execution(?:-[1-9][0-9]*)?\.json")
_SHA = re.compile(r"[0-9a-f]{40}")
_MAX_RECEIPT_BYTES = 64 * 1024 * 1024
_WORKFLOW = ".github/workflows/ci.yml"
_PUBLISHER = "tree-publisher"
_BOARD_QUERY = """query($owner: String!, $name: String!, $issue: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $issue) {
      projectItems(first: 100) {
        pageInfo { hasNextPage }
        nodes {
          project { number owner { ... on Organization { login } } }
          kind: fieldValueByName(name: "Kind") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
          priority: fieldValueByName(name: "Priority") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
          owner: fieldValueByName(name: "Owner") { ... on ProjectV2ItemFieldTextValue { text } }
          due: fieldValueByName(name: "Due") { ... on ProjectV2ItemFieldDateValue { date } }
        }
      }
    }
  }
}"""


def api(path: str, *, binary: bool = False, fields=()):
    try:
        response = subprocess.check_output(["gh", "api", "--hostname", "github.com", path, *fields], timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"GitHub evidence unavailable at {path}") from exc
    return response if binary else json.loads(response)


def _reference(pattern, link: str, repo: str) -> int:
    match = pattern.fullmatch(link)
    if not match or match["repo"].casefold() != repo.casefold():
        raise ValueError("Bug and run links must belong to this repository")
    return int(match["id"])


def _triage_text(issue: int) -> str:
    return f"Flaky quarantine triage v1: issue #{issue} is a High Bug with Owner and Due set."


def board_attestation(repo: str, issue: int, root: Path = flaky_quarantine.ROOT) -> str:
    """Read the governing project with the publishing App's board-read token."""
    owner, name = repo.split("/", 1)
    link = re.search(r"https://github\.com/orgs/([\w.-]+)/projects/([1-9][0-9]*)\)",
                     (root / "AGENTS.md").read_text(encoding="utf-8"))
    if not link or link[1].casefold() != owner.casefold():
        raise ValueError("could not identify the governing project in AGENTS.md")
    response = api("graphql", fields=("-f", f"query={_BOARD_QUERY}", "-f", f"owner={owner}",
                                      "-f", f"name={name}", "-F", f"issue={issue}"))
    if response.get("errors"):
        raise ValueError("GitHub did not confirm the Bug's board fields")
    project_items = response["data"]["repository"]["issue"]["projectItems"]
    rows = [item for item in project_items["nodes"] if item and item["project"]["number"] == int(link[2])
            and item["project"]["owner"]["login"].casefold() == owner.casefold()]
    if project_items["pageInfo"]["hasNextPage"] or len(rows) != 1:
        raise ValueError("expected one issue item on the governing project")
    item = rows[0]
    if ((item["kind"] or {}).get("name") != "Bug" or (item["priority"] or {}).get("name") != "High"
            or not (item["owner"] or {}).get("text", "").strip() or not (item["due"] or {}).get("date")):
        raise ValueError("board item must be a High Bug with Owner and Due set")
    return _triage_text(issue)


def _verify_bug(row: dict, repo: str, read) -> None:
    issue_id = _reference(flaky_quarantine.ISSUE, row["bug"], repo)
    issue = read(f"repos/{repo}/issues/{issue_id}")
    if issue["number"] != issue_id or "pull_request" in issue:
        raise ValueError("triage must reference a repository issue")
    identity = json.loads((flaky_quarantine.ROOT / "ci/commit-identities.json").read_bytes())
    publisher = f"{_PUBLISHER}[bot]"
    ids = {int(entry["email"].split("+", 1)[0]) for entry in identity["identities"] if entry["name"] == publisher}
    approved = ids.intersection(identity["pullRequestOpenerIds"])
    comment_id = row["bugTriage"]
    comment = read(f"repos/{repo}/issues/comments/{comment_id}")
    user = comment["user"]
    created = comment["created_at"]
    if (comment["id"] != comment_id or comment["html_url"].casefold() != f"{row['bug']}#issuecomment-{comment_id}".casefold()
            or (comment["performed_via_github_app"] or {}).get("slug") != _PUBLISHER
            or user["type"] != "Bot" or user["login"] != publisher or user["id"] not in approved
            or comment["body"].strip() != _triage_text(issue_id) or created != comment["updated_at"]
            or not created.endswith("Z") or datetime.fromisoformat(created).date().isoformat() != row["added"]):
        raise ValueError("missing verified High Bug, Owner and Due attestation for the enrollment date")


def _artifact(artifact_id: int, metadata: dict, download) -> ZipFile:
    size = metadata["size_in_bytes"]
    if (metadata["id"] != artifact_id or metadata["expired"] is not False
            or type(size) is not int or not 0 < size <= _MAX_RECEIPT_BYTES):
        raise ValueError(f"artifact {artifact_id} is expired, too large, or mismatched")
    archive = download()
    if len(archive) != size or metadata["digest"] != "sha256:" + sha256(archive).hexdigest():
        raise ValueError(f"artifact {artifact_id} has the wrong size or digest")
    return ZipFile(BytesIO(archive))


def _receipt(archive: ZipFile, node: str, job: str) -> dict:
    fast_receipt = Path(node.split("::", 1)[0]).stem + ".execution.json"
    files = [info for info in archive.infolist() if (
        info.filename == fast_receipt if job in {"python-fast-run", "python-affected"} else _NODE_RECEIPT.fullmatch(info.filename)
    )]
    if not files or sum(info.file_size for info in files) > _MAX_RECEIPT_BYTES:
        raise ValueError("missing or oversized execution receipts")
    receipts = [json.loads(archive.read(info)) for info in files]
    matches = [receipt for receipt in receipts if node in receipt["reports"]]
    if len(matches) != 1:
        raise ValueError("expected exactly one execution receipt for the quarantined node")
    return matches[0]


def _observe(node: str, run: dict, metadata: dict, artifact_id: int, download, outcome: str, reason: dict) -> tuple:
    shard = _SHARD.fullmatch(metadata["name"])
    affected = _AFFECTED.fullmatch(metadata["name"])
    source = metadata["workflow_run"]
    if not (shard or affected) or source["id"] != run["id"] or source["head_sha"] != run["head_sha"]:
        raise ValueError("artifact does not belong to the referenced run and commit")
    job = shard["job"] if shard else "python-affected"
    version = (shard or affected)["python"]
    with _artifact(artifact_id, metadata, download) as archive:
        receipt = _receipt(archive, node, job)
    provider = receipt["provider"]
    if (provider["runId"] != str(run["id"]) or provider["runAttempt"] != str(run["run_attempt"])
            or not _SHA.fullmatch(provider["head"]) or provider["job"] != job
            or provider["python"].rsplit(".", 1)[0] != version):
        raise ValueError("receipt does not match the workflow run, attempt, commit and Python shard")
    if (receipt["exitstatus"] not in (0, 1) or receipt["collectionIssues"] or receipt["deselected"]
            or receipt["collected"].count(node) != 1):
        raise ValueError("receipt does not show a complete collection")
    phases = receipt["reports"][node]
    if ([(event["phase"], event["outcome"], event["xfail"]) for event in phases] != [
        ("setup", "passed", False), ("call", outcome, False), ("teardown", "passed", False),
    ] or (outcome == "failed" and (receipt["exitstatus"] != 1
                                  or phases[1].get("failureSignature") != reason["signature"]))):
        raise ValueError(f"receipt does not prove the exact {outcome} call and failure signature")
    return provider["head"], (provider["job"], provider["python"])


def _checkout(run: dict, tested: str, repo: str, read) -> tuple[str, tuple | None]:
    if run["event"] != "pull_request" and tested != run["head_sha"]:
        raise ValueError("receipt checkout does not match the run head")
    if run["event"] in {"push", "schedule"}:
        return tested, None
    commit = read(f"repos/{repo}/commits/{tested}")
    tree = commit["commit"]["tree"]["sha"]
    if commit["sha"] != tested or not _SHA.fullmatch(tree):
        raise ValueError("provider could not bind the tested checkout tree")
    if run["event"] != "pull_request":
        return tree, None
    pr, = run["pull_requests"]
    base = pr["base"]["sha"]
    if (pr["head"]["sha"] != run["head_sha"] or pr["base"]["ref"] != "main"
            or pr["base"]["repo"]["id"] != run["repository"]["id"] or not _SHA.fullmatch(base)
            or [parent["sha"] for parent in commit["parents"]] != [base, run["head_sha"]]):
        raise ValueError("receipt does not bind the pull request merge checkout to the recorded base and head")
    return tree, (pr["number"], base)


def _verify_run(run: dict, run_id: int, outcome: str, reason: dict, repo: str) -> None:
    kind = reason["kind"]
    if kind == "sameCommit":
        source = run["event"] in {"push", "schedule"} and run["head_branch"] == "main"
    elif kind == "prRepeat" or (kind == "prIndependent" and outcome == "failed"):
        source = run["event"] == "pull_request"
    else:
        source = kind == "prIndependent" and run["event"] == "workflow_dispatch"
    require_head = kind != "prIndependent" or outcome == "failed"
    if (not source or run["id"] != run_id or run["path"] != _WORKFLOW
            or run["head_repository"]["full_name"].casefold() != repo.casefold()
            or (require_head and run["head_sha"] != reason["commit"]) or run["status"] != "completed"
            or run["conclusion"] not in {"success", "failure"}
            or (outcome == "failed" and run["conclusion"] != "failure")):
        raise ValueError(f"run {run_id} does not match the claimed proof kind and commit")


def verify(entries: dict, repo: str) -> None:
    read = lru_cache(maxsize=60)(api)
    for node, row in entries.items():
        try:
            _verify_bug(row, repo, read)
            reason = row["reason"]
            observations = []
            for outcome in ("passed", "failed"):
                run_id = _reference(flaky_quarantine.RUN, reason[outcome + "Run"], repo)
                run = read(f"repos/{repo}/actions/runs/{run_id}")
                _verify_run(run, run_id, outcome, reason, repo)
                artifact_id = reason[outcome + "Artifact"]
                path = f"repos/{repo}/actions/artifacts/{artifact_id}"
                tested, environment = _observe(node, run, read(path), artifact_id,
                                               lambda: api(f"{path}/zip", binary=True), outcome, reason)
                tree, pr = _checkout(run, tested, repo, read)
                observations.append((tested, tree, pr, environment))
            passed, failed = observations
            if passed[1] != failed[1] or passed[3] != failed[3]:
                raise ValueError("pass and fail receipts must use the same tested tree, Python lane and version")
            if reason["kind"] == "prRepeat" and passed[2] != failed[2]:
                raise ValueError("PR repeat data must bind the same pull request and base")
            if reason["kind"] == "prIndependent":
                dispatch_workflow = read(f"repos/{repo}/contents/{_WORKFLOW}?ref={passed[0]}")["sha"]
                base_workflow = read(f"repos/{repo}/contents/{_WORKFLOW}?ref={failed[2][1]}")["sha"]
                if not _SHA.fullmatch(base_workflow) or dispatch_workflow != base_workflow:
                    raise ValueError("the independent dispatch must use the workflow from the PR base")
        except (ValueError, KeyError, TypeError, AttributeError, BadZipFile) as exc:
            raise ValueError(f"{node}: {exc}") from exc


def expiry_summary(entries: dict) -> str:
    return "".join(
        f"- Flaky quarantine **expired** on {row['expires']} UTC. Failures block for <code>{escape(node)}</code>.\n"
        for node, row in entries.items() if not row["active"]
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--attest-bug", nargs=2, metavar=("REPO", "ISSUE"))
    args = parser.parse_args()
    try:
        if args.attest_bug:
            repo, issue = args.attest_bug
            if not os.environ.get("GH_TOKEN"):
                raise ValueError("the publishing App's board-read token is unavailable")
            print(board_attestation(repo, int(issue)))
            return
        entries = flaky_quarantine.load()
        if expiry := expiry_summary(entries):
            print(expiry, end="")
            with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
                summary.write(expiry)
        if entries:
            if not os.environ.get("GH_TOKEN"):
                raise ValueError("the CI read-only GitHub token is unavailable")
            verify(entries, os.environ["GITHUB_REPOSITORY"])
    except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
        raise SystemExit(f"Quarantine evidence failed: {exc}") from exc


if __name__ == "__main__":
    main()
