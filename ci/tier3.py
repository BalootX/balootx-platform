"""Bind native CodeQL and runtime evidence to a scheduled protected revision."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import ci_scope


MAIN = "refs/heads/main"
MANAGED_WORKFLOW = "dynamic/github-code-scanning/codeql"
BUILD_MODES = {
    "actions": "none",
    "c-cpp": "none",
    "go": "autobuild",
    "javascript-typescript": "none",
    "python": "none",
}


def identity() -> dict:
    context = {
        "event": os.environ["GITHUB_EVENT_NAME"],
        "ref": os.environ["GITHUB_REF"],
        "runId": os.environ["GITHUB_RUN_ID"],
        "runAttempt": os.environ["GITHUB_RUN_ATTEMPT"],
        "head": os.environ["GITHUB_SHA"],
    }
    checkout, tree = subprocess.check_output(
        ["git", "rev-parse", "HEAD", "HEAD^{tree}"],
        text=True,
        timeout=10,
    ).splitlines()
    if (
        context["event"] != "schedule"
        or context["ref"] != MAIN
        or os.environ["GITHUB_REF_PROTECTED"] != "true"
        or checkout != context["head"]
    ):
        raise ValueError("LKGR requires the exact scheduled checkout of protected main")
    return {**context, "tree": tree}


def api(path: str, **params) -> dict | list:
    repo = os.environ["GITHUB_REPOSITORY"]
    suffix = f"?{urlencode(params)}" if params else ""
    try:
        response = subprocess.check_output(
            ["gh", "api", "--hostname", "github.com", f"repos/{repo}/{path}{suffix}"],
            timeout=20,
        )
        return json.loads(response)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        raise ValueError(
            f"GitHub did not provide usable Tier 3 evidence from {path}"
        ) from exc


def require_current_main(head: str) -> None:
    branch = api("branches/main")
    if branch["protected"] is not True or branch["commit"]["sha"] != head:
        raise ValueError("protected main differs from the scheduled head")


def complete_page(response: dict, key: str) -> list[dict]:
    rows = response[key]
    count = response["total_count"]
    if not isinstance(rows, list) or type(count) is not int or count != len(rows):
        raise ValueError("incomplete managed CodeQL Actions response")
    return rows


def latest_managed_attempt(head: str) -> tuple[int, int]:
    runs = complete_page(
        api("actions/runs", event="dynamic", head_sha=head, per_page=100),
        "workflow_runs",
    )
    candidates = [
        run
        for run in runs
        if (run["event"], run["path"], run["head_branch"], run["head_sha"])
        == ("dynamic", MANAGED_WORKFLOW, "main", head)
    ]
    if not candidates:
        raise ValueError("no default CodeQL run for the exact scheduled head")
    run = max(
        candidates,
        key=lambda item: (item["created_at"], item["id"], item["run_attempt"]),
    )
    if (run["status"], run["conclusion"]) != ("completed", "success"):
        raise ValueError("latest default CodeQL run is incomplete or failed")
    return run["id"], run["run_attempt"]


def require_managed_attempt(head: str, run_id: int, attempt: int) -> None:
    if latest_managed_attempt(head) != (run_id, attempt):
        raise ValueError(
            "latest default CodeQL run or attempt changed during qualification"
        )


def managed_evidence(head: str) -> dict:
    require_current_main(head)
    run_id, attempt = latest_managed_attempt(head)
    jobs = complete_page(
        api(f"actions/runs/{run_id}/attempts/{attempt}/jobs", per_page=100), "jobs"
    )
    by_name = {job["name"]: job for job in jobs}
    if len(jobs) != len(BUILD_MODES) or set(by_name) != {
        f"Analyze ({language})" for language in BUILD_MODES
    }:
        raise ValueError(
            "default run must contain exactly the five configured CodeQL jobs"
        )
    analyses = api("code-scanning/analyses", ref=MAIN, tool_name="CodeQL", per_page=100)
    if not isinstance(analyses, list):
        raise ValueError("invalid CodeQL analyses response")
    receipts = []
    for language, build_mode in BUILD_MODES.items():
        job = by_name[f"Analyze ({language})"]
        if (
            job["head_sha"],
            job["run_id"],
            job["run_attempt"],
            job["status"],
            job["conclusion"],
        ) != (head, run_id, attempt, "completed", "success"):
            raise ValueError(
                f"default CodeQL job is incomplete, failed or from a different input: {language}"
            )
        category = f"/language:{language}"
        matches = [
            row
            for row in analyses
            if (row["commit_sha"], row["ref"], row["category"], row["analysis_key"])
            == (head, MAIN, category, f"{MANAGED_WORKFLOW}:analyze")
        ]
        if not matches:
            raise ValueError(
                f"missing managed CodeQL analysis for the scheduled head: {language}"
            )
        analysis = max(matches, key=lambda row: (row["created_at"], row["id"]))
        created = datetime.fromisoformat(analysis["created_at"])
        if (
            (analysis["error"], analysis["warning"], analysis["tool"]["name"])
            != ("", "", "CodeQL")
            or type(analysis["rules_count"]) is not int
            or analysis["rules_count"] <= 0
            or not datetime.fromisoformat(job["started_at"])
            <= created
            <= datetime.fromisoformat(job["completed_at"])
        ):
            raise ValueError(
                f"failed, incomplete or stale managed CodeQL analysis: {language}"
            )
        environment = json.loads(analysis["environment"])
        if (
            environment["language"],
            environment["category"],
            environment["build-mode"],
        ) != (language, category, build_mode):
            raise ValueError(f"managed CodeQL configuration differs: {language}")
        receipts.append(
            {
                "category": category,
                "buildMode": build_mode,
                "analysisId": analysis["id"],
                "jobId": job["id"],
            }
        )

    for severity in ("high", "critical"):
        if (
            api(
                "code-scanning/alerts",
                ref=MAIN,
                state="open",
                severity=severity,
                per_page=1,
            )
            != []
        ):
            raise ValueError(
                f"open {severity} code-scanning alerts or invalid alert evidence on protected main"
            )
    require_managed_attempt(head, run_id, attempt)
    require_current_main(head)
    return {
        "head": head,
        "runId": run_id,
        "runAttempt": attempt,
        "analyses": receipts,
        "openAlerts": {"high": 0, "critical": 0},
        "verifiedAt": datetime.now(timezone.utc).isoformat(),
    }


def verify_full_suite(source: dict, full: dict) -> None:
    if (
        any(full.get(key) != value for key, value in source.items())
        or full.get("eventHead") != source["head"]
        or (full.get("profile"), full.get("result")) != ("full", "success")
    ):
        raise ValueError(
            "full-suite receipt is missing, failed, or from a different source or attempt"
        )
    producers = full.get("producers")
    if not isinstance(producers, dict) or "plan" not in producers:
        raise ValueError("full-suite receipt is missing its producer results")
    results = {name: {"result": conclusion} for name, conclusion in producers.items()}
    results["plan"]["outputs"] = {
        key: json.dumps(value)
        for key, value in ci_scope.current_plan("schedule").items()
    }
    ci_scope.validate_results("schedule", results)


def verify_runtime_provenance(source: dict, verified: list) -> None:
    if not isinstance(verified, list) or len(verified) != 1:
        raise ValueError("LKGR requires exactly one verified runtime attestation")
    predicate = verified[0]["verificationResult"]["statement"]["predicate"]
    invocation = (
        f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}"
        f"/actions/runs/{source['runId']}/attempts/{source['runAttempt']}"
    )
    if (
        predicate["runDetails"]["metadata"]["invocationId"] != invocation
        or predicate["buildDefinition"]["internalParameters"]["github"]["event_name"]
        != source["event"]
    ):
        raise ValueError(
            "runtime attestation does not match the scheduled run and attempt"
        )


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def main() -> None:
    mode = sys.argv[1]
    source = identity()
    work = Path(os.environ["RUNNER_TEMP"])
    full = json.loads((work / "tier3-full/nightly-full-result.json").read_bytes())
    verify_full_suite(source, full)
    security = work / "tier3-codeql.json"
    if mode == "security":
        receipt = {**source, "managed": managed_evidence(source["head"])}
        destination = security
    elif mode == "lkgr":
        checked = json.loads(security.read_bytes())
        codeql = checked["managed"]
        if (
            any(checked.get(key) != value for key, value in source.items())
            or codeql["head"] != source["head"]
        ):
            raise ValueError(
                "CodeQL evidence does not match the scheduled source and attempt"
            )
        verified = json.loads((work / "tier3-runtime-provenance.json").read_bytes())
        verify_runtime_provenance(source, verified)
        artifact_id = os.environ["FOUNDRY_ARTIFACT_ID"]
        if not re.fullmatch(r"[1-9][0-9]*", artifact_id):
            raise ValueError("LKGR requires the tested Foundry artifact ID")
        receipt = {
            **source,
            "kind": "lkgr",
            "fullSuite": full,
            "codeql": codeql,
            "foundryArtifactId": artifact_id,
            "runtimeSha256": digest(work / "dev-runtime.tar.gz"),
            "attestationSha256": digest(work / "dev-runtime.intoto.jsonl"),
        }
        require_managed_attempt(source["head"], codeql["runId"], codeql["runAttempt"])
        require_current_main(source["head"])
        destination = work / "tier3-lkgr.json"
    else:
        raise ValueError(f"unknown Tier 3 receipt mode: {mode}")
    destination.write_text(json.dumps(receipt, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
