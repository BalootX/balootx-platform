"""Verify referenced Bugs and pytest receipts against GitHub's read-only API."""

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
_NODE_RECEIPT = re.compile(r"execution(?:-[1-9][0-9]*)?\.json")
_MAX_RECEIPT_BYTES = 64 * 1024 * 1024


def api(path: str, *, binary: bool = False):
    try:
        response = subprocess.check_output(["gh", "api", "--hostname", "github.com", path], timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"GitHub evidence unavailable at {path}") from exc
    return response if binary else json.loads(response)


def _reference(pattern, link: str, repo: str) -> int:
    match = pattern.fullmatch(link)
    if not match or match["repo"].casefold() != repo.casefold():
        raise ValueError("Bug and run links must belong to this repository")
    return int(match["id"])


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
        info.filename == fast_receipt if job == "python-fast-run" else _NODE_RECEIPT.fullmatch(info.filename)
    )]
    if not files or sum(info.file_size for info in files) > _MAX_RECEIPT_BYTES:
        raise ValueError("missing or oversized execution receipts")
    receipts = [json.loads(archive.read(info)) for info in files]
    matches = [receipt for receipt in receipts if node in receipt["reports"]]
    if len(matches) != 1:
        raise ValueError("expected exactly one execution receipt for the quarantined node")
    return matches[0]


def _observe(node: str, run: dict, metadata: dict, artifact_id: int, download, outcome: str, reason: dict) -> str:
    shard = _SHARD.fullmatch(metadata["name"])
    source = metadata["workflow_run"]
    if not shard or source["id"] != run["id"] or source["head_sha"] != reason["commit"]:
        raise ValueError("artifact does not belong to the referenced run and commit")
    with _artifact(artifact_id, metadata, download) as archive:
        receipt = _receipt(archive, node, shard["job"])
    provider = receipt["provider"]
    if (provider["runId"] != str(run["id"]) or provider["runAttempt"] != str(run["run_attempt"])
            or provider["head"] != reason["commit"] or provider["job"] != shard["job"]
            or provider["python"].rsplit(".", 1)[0] != shard["python"]):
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
    return f"{provider['job']} {provider['python']}"


def verify(entries: dict, repo: str) -> None:
    read = lru_cache(maxsize=60)(api)
    for node, row in entries.items():
        try:
            issue_id = _reference(flaky_quarantine.ISSUE, row["bug"], repo)
            issue = read(f"repos/{repo}/issues/{issue_id}")
            labels = {label["name"].casefold() for label in issue["labels"]}
            issue_type = (issue.get("type") or {}).get("name", "").casefold()
            if (issue["number"] != issue_id or "pull_request" in issue
                    or not ("bug" in labels or issue_type == "bug")):
                raise ValueError("issue is not a Bug")
            reason = row["reason"]
            environments = []
            for outcome in ("passed", "failed"):
                run_id = _reference(flaky_quarantine.RUN, reason[outcome + "Run"], repo)
                run = read(f"repos/{repo}/actions/runs/{run_id}")
                if (run["id"] != run_id or run["path"] != ".github/workflows/ci.yml"
                        or run["event"] not in {"push", "schedule"} or run["head_branch"] != "main"
                        or run["head_repository"]["full_name"].casefold() != repo.casefold()
                        or run["head_sha"] != reason["commit"] or run["status"] != "completed"
                        or run["conclusion"] not in {"success", "failure"}
                        or (outcome == "failed" and run["conclusion"] != "failure")):
                    raise ValueError(f"run {run_id} is not a completed BalootX CI observation of that commit on main")
                artifact_id = reason[outcome + "Artifact"]
                path = f"repos/{repo}/actions/artifacts/{artifact_id}"
                metadata = read(path)
                environments.append(_observe(node, run, metadata, artifact_id,
                                             lambda: api(f"{path}/zip", binary=True), outcome, reason))
            if environments[0] != environments[1]:
                raise ValueError("pass and fail receipts must use the same Python lane and version")
        except (ValueError, KeyError, TypeError, AttributeError, BadZipFile) as exc:
            raise ValueError(f"{node}: {exc}") from exc


def expiry_summary(entries: dict) -> str:
    return "".join(
        f"- Flaky quarantine **expired** on {row['expires']} UTC. Failures block for <code>{escape(node)}</code>.\n"
        for node, row in entries.items() if not row["active"]
    )


def main() -> None:
    try:
        entries = flaky_quarantine.load()
        if expiry := expiry_summary(entries):
            print(expiry, end="")
            with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
                summary.write(expiry)
        if entries:
            if not os.environ.get("GH_TOKEN"):
                raise ValueError("the CI read-only GitHub token is unavailable")
            verify(entries, os.environ["GITHUB_REPOSITORY"])
    except (ValueError, OSError, KeyError) as exc:
        raise SystemExit(f"Quarantine evidence failed: {exc}") from exc


if __name__ == "__main__":
    main()
