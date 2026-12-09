"""Validate a quarantine policy and the linked pytest outcomes."""

from datetime import UTC, date, datetime
from hashlib import sha256
from html import escape
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from zipfile import BadZipFile, ZipFile

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ci import flaky_quarantine

_FILE_ARTIFACT = re.compile(r"python-(?:fast-run-3\.[0-9]+-[1-9][0-9]*|affected-results-3\.[0-9]+)")
_NODE_ARTIFACT = re.compile(r"python-(?:backend-run|heavy)-3\.[0-9]+-[1-9][0-9]*")
_NODE_RECEIPT = re.compile(r"execution(?:-[1-9][0-9]*)?\.json")
_MAX_RECEIPT_BYTES = 64 * 1024 * 1024


def api(path: str, *, binary: bool = False):
    try:
        response = subprocess.check_output(["gh", "api", "--hostname", "github.com", path], timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"GitHub run evidence unavailable at {path}") from exc
    return response if binary else json.loads(response)


def _require_execution(archive: bytes, name: str, node: str, outcome: str, signature: dict) -> tuple[str, str]:
    node_file = Path(node.split("::", 1)[0]).stem + ".execution.json"
    with ZipFile(BytesIO(archive)) as bundle:
        if _FILE_ARTIFACT.fullmatch(name):
            receipts = [info for info in bundle.infolist() if info.filename == node_file]
        elif _NODE_ARTIFACT.fullmatch(name):
            receipts = [info for info in bundle.infolist() if _NODE_RECEIPT.fullmatch(info.filename)]
        else:
            raise ValueError("expected a Python CI receipt artifact")
        if not receipts or sum(info.file_size for info in receipts) > _MAX_RECEIPT_BYTES:
            raise ValueError("missing or oversized execution receipts")
        executions = []
        for info in receipts:
            receipt = json.loads(bundle.read(info))
            if node in receipt["collected"]:
                executions.append(receipt)
        if len(executions) != 1:
            raise ValueError("expected one pytest execution for the named node")
        receipt, = executions
        revision = receipt["testedRevision"]
        if (not re.fullmatch(r"[0-9a-f]{40}", revision) or receipt["collected"].count(node) != 1
                or node in receipt["deselected"] or receipt["collectionIssues"]
                or receipt["exitstatus"] not in ({1} if outcome == "failed" else {0, 1})):
            raise ValueError("pytest execution has no valid tested revision or complete collection")
        phases = receipt["reports"].get(node, ())
        if ([(event["phase"], event["outcome"]) for event in phases] !=
                [("setup", "passed"), ("call", outcome), ("teardown", "passed")]
                or any(event["xfail"] is not False for event in phases)):
            raise ValueError(f"expected passing setup and teardown and one {outcome} pytest call")
        if outcome == "failed" and phases[1].get("failureSignature") != signature:
            raise ValueError("failed pytest call does not match reason.signature")
        # Artifact names include the Python version and may end in a shard number.
        return revision, re.sub(r"-[1-9][0-9]*$", "", name)


def verify(entries: dict, repo: str, *, admitted_at: datetime) -> None:
    for node, row in entries.items():
        try:
            executions = []
            for outcome in ("passed", "failed"):
                reason = row["reason"]
                reference = flaky_quarantine.RUN.fullmatch(reason[outcome + "Run"])
                artifact_id = reason[outcome + "Artifact"]
                if (not reference or reference["repo"].casefold() != repo.casefold()
                        or type(artifact_id) is not int or artifact_id < 1):
                    raise ValueError("expected a run of this repository and a Python receipt artifact ID")
                run_id = int(reference["id"])
                run = api(f"repos/{repo}/actions/runs/{run_id}")
                head = run["head_sha"]
                if (run["id"] != run_id or run["repository"]["full_name"].casefold() != repo.casefold()
                        or run["path"] != ".github/workflows/ci.yml" or run["status"] != "completed"
                        or not re.fullmatch(r"[0-9a-f]{40}", head)):
                    raise ValueError(f"run {run_id} is not a completed CI run of this repository")
                path = f"repos/{repo}/actions/artifacts/{artifact_id}"
                artifact = api(path)
                size = artifact["size_in_bytes"]
                if (artifact["id"] != artifact_id or artifact["workflow_run"]["id"] != run_id
                        or artifact["workflow_run"]["head_sha"] != head
                        or artifact["expired"] is not False or type(size) is not int
                        or not 0 < size <= _MAX_RECEIPT_BYTES):
                    raise ValueError(f"artifact {artifact_id} is unavailable or does not belong to run {run_id}")
                artifact_expiry = datetime.fromisoformat(artifact["expires_at"])
                if artifact_expiry.tzinfo is None or artifact_expiry <= admitted_at:
                    raise ValueError(f"artifact {artifact_id} was unavailable at admission")
                data = api(f"{path}/zip", binary=True)
                if len(data) != size or artifact["digest"] != "sha256:" + sha256(data).hexdigest():
                    raise ValueError(f"artifact {artifact_id} has the wrong size or digest")
                tested_revision, lane = _require_execution(data, artifact["name"], node, outcome, reason["signature"])
                executions.append((head, tested_revision, lane))
            if executions[0] != executions[1]:
                raise ValueError("passing and failing receipts must share one revision and Python lane")
        except (BadZipFile, KeyError, TypeError, AttributeError, ValueError) as exc:
            raise ValueError(f"{node}: {exc}") from exc


def expiry_summary(entries: dict, today: date) -> str:
    return "".join(
        f"- Flaky quarantine **expired** on {row['expires']} UTC. Failures block for <code>{escape(node)}</code>.\n"
        for node, row in entries.items() if date.fromisoformat(row["expires"]) <= today
    )


def main(checkout: Path, base_policy: Path) -> None:
    now = datetime.now(UTC)
    today = now.date()
    entries = flaky_quarantine.load(checkout=checkout, today=today)
    if expiry := expiry_summary(entries, today):
        print(expiry, end="")
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
            summary.write(expiry)
    base = {row["nodeid"]: row for row in json.loads(base_policy.read_bytes())["tests"]}
    admissions = {node: row for node, row in entries.items()
                  if row["active"] and row != (base.get(node, {}) | {"active": True})}
    if admissions:
        if not os.environ.get("GH_TOKEN"):
            raise ValueError("the CI read-only GitHub token is unavailable")
        verify(admissions, os.environ["GITHUB_REPOSITORY"], admitted_at=now)


if __name__ == "__main__":
    try:
        main(Path(sys.argv[1]), Path(sys.argv[2]))
    except (IndexError, KeyError, OSError, TypeError, ValueError) as exc:
        sys.exit(f"Quarantine run evidence failed: {exc}")
