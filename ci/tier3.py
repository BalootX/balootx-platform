"""Bind native CodeQL and runtime evidence to a scheduled protected revision."""

from datetime import datetime, timezone
import hashlib
from itertools import product
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlencode
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import ci_scope


MAIN = "refs/heads/main"
CI_WORKFLOW = ".github/workflows/ci.yml"
MANAGED_WORKFLOW = "dynamic/github-code-scanning/codeql"
PYTHON_MATRIX = re.compile(
    r"\$\{\{\s*fromJSON\(github\.event_name == 'pull_request' && '[^']+' \|\| '([^']+)'\)\s*\}\}"
)
UTC_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|\+00:00)"
)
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


def api(path: str, *, paginate: bool = False, **params) -> dict | list:
    repo = os.environ["GITHUB_REPOSITORY"]
    suffix = f"?{urlencode(params)}" if params else ""
    command = ["gh", "api", "--hostname", "github.com"]
    if paginate:
        command.extend(("--paginate", "--slurp"))
    try:
        response = subprocess.check_output(
            [*command, f"repos/{repo}/{path}{suffix}"],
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


def complete_page(response: dict | list[dict], key: str, *, page_size: int | None = None) -> list[dict]:
    error = f"incomplete GitHub response for {key}"
    if page_size is None and isinstance(response, dict):
        pages = [response]
    elif page_size is not None and isinstance(response, list) and response:
        pages = response
    else:
        raise ValueError(error)
    count = pages[0]["total_count"]
    rows = []
    for page in pages:
        batch = page[key]
        if not isinstance(batch, list) or type(page["total_count"]) is not int or page["total_count"] != count:
            raise ValueError(error)
        if page_size is not None and len(batch) != min(page_size, count - len(rows)):
            raise ValueError(error)
        rows.extend(batch)
    if len(rows) != count or (page_size is not None and len(pages) != max(1, (count + page_size - 1) // page_size)):
        raise ValueError(error)
    return rows


def require_unique_ids(rows: list[dict], label: str) -> None:
    ids = [row["id"] for row in rows]
    if any(type(value) is not int or value <= 0 for value in ids) or len(
        set(ids)
    ) != len(ids):
        raise ValueError(f"{label} must have positive, unique provider IDs")


def utc_timestamp(value: str) -> datetime:
    if not isinstance(value, str) or not UTC_TIMESTAMP.fullmatch(value):
        raise ValueError("provider timestamps must be explicit UTC")
    return datetime.fromisoformat(value)


def job_interval(job: dict) -> tuple[datetime, datetime]:
    start = utc_timestamp(job["started_at"])
    end = utc_timestamp(job["completed_at"])
    if start > end:
        raise ValueError(f"invalid provider job interval: {job['name']}")
    return start, end


def attempt_jobs(run_id: int, attempt: int) -> list[dict]:
    jobs = complete_page(
        api(f"actions/runs/{run_id}/attempts/{attempt}/jobs", per_page=100), "jobs"
    )
    require_unique_ids(jobs, "workflow jobs")
    return jobs


def require_successful_job(job: dict, head: str, run_id: int, attempt: int) -> None:
    if (
        type(job["run_id"]) is not int
        or type(job["run_attempt"]) is not int
        or (
            job["head_sha"],
            job["head_branch"],
            job["run_id"],
            job["run_attempt"],
            job["status"],
            job["conclusion"],
        )
        != (
            head,
            "main",
            run_id,
            attempt,
            "completed",
            "success",
        )
    ):
        raise ValueError(
            f"provider job is incomplete, failed or from a different run or attempt: {job['name']}"
        )


def scheduled_inventory(jobs: dict, gate_name: str) -> dict[str, list[str]]:
    """Expand the scheduled gate's prerequisites from the workflow that owns their matrices."""
    inventory = {"ci-gate": [gate_name]}
    pending = list(jobs["ci-gate"]["needs"])
    while pending:
        key = pending.pop()
        if key in inventory:
            continue
        job = jobs[key]
        needs = job.get("needs", [])
        pending.extend([needs] if isinstance(needs, str) else needs)
        name = job.get("name", key)
        if not isinstance(name, str) or not name or "${{" in name:
            raise ValueError(f"unsupported provider job name for {key}")
        matrix = job.get("strategy", {}).get("matrix")
        if matrix is None:
            inventory[key] = [name]
            continue
        if set(matrix) == {"include"}:
            legs = [tuple(row.values()) for row in matrix["include"]]
        else:
            if {"include", "exclude"} & matrix.keys():
                raise ValueError(f"unsupported scheduled matrix shape for {key}")
            axes = []
            for axis in matrix.values():
                if isinstance(axis, str) and (match := PYTHON_MATRIX.fullmatch(axis)):
                    axis = json.loads(match[1])
                if not isinstance(axis, list) or not axis:
                    raise ValueError(f"unsupported scheduled matrix axis for {key}")
                axes.append(axis)
            legs = list(product(*axes))
        names = []
        for leg in legs:
            if not leg or any(type(value) not in (str, int) for value in leg):
                raise ValueError(f"unsupported scheduled matrix leg for {key}")
            # Actions omits empty matrix values from its default displayed job name.
            label = ", ".join(str(value) for value in leg if value != "")
            if not label:
                raise ValueError(f"empty scheduled matrix label for {key}")
            names.append(f"{name} ({label})")
        inventory[key] = names
    require_inventory(inventory)
    return inventory


def require_inventory(inventory: dict) -> None:
    if not isinstance(inventory, dict) or any(
        not isinstance(names, list)
        or not names
        or any(not isinstance(name, str) or not name for name in names)
        for names in inventory.values()
    ):
        raise ValueError("invalid scheduled provider inventory")
    names = [name for legs in inventory.values() for name in legs]
    if len(set(names)) != len(names):
        raise ValueError("ambiguous scheduled provider inventory")


def require_ci_attempt(source: dict) -> None:
    run_id, attempt = int(source["runId"]), int(source["runAttempt"])
    run = api(f"actions/runs/{run_id}")
    require_unique_ids([run], "scheduled CI run")
    if (
        type(run["run_attempt"]) is not int
        or run["run_attempt"] <= 0
        or (
            run["id"],
            run["run_attempt"],
            run["event"],
            run["path"],
            run["head_branch"],
            run["head_sha"],
        )
        != (run_id, attempt, "schedule", CI_WORKFLOW, "main", source["head"])
    ):
        raise ValueError(
            "current provider CI run or attempt differs from the scheduled source"
        )


def ci_attempt_evidence(
    source: dict, full: dict, inventory: dict, artifact_id: int, artifact_name: str
) -> dict:
    require_inventory(inventory)
    if inventory.keys() != full["producers"].keys() | {"ci-gate"}:
        raise ValueError(
            "scheduled provider inventory differs from the complete rollup"
        )
    required = {
        "ci-gate",
        *(
            key
            for key, conclusion in full["producers"].items()
            if conclusion == "success"
        ),
    }
    expected = {name for key in required for name in inventory[key]}
    run_id, attempt = int(source["runId"]), int(source["runAttempt"])
    require_ci_attempt(source)
    jobs = {}
    for job in attempt_jobs(run_id, attempt):
        name = job["name"]
        if name in expected:
            if name in jobs:
                raise ValueError(f"ambiguous scheduled provider job: {name}")
            require_successful_job(job, source["head"], run_id, attempt)
            job_interval(job)
            jobs[name] = job
    if expected != jobs.keys():
        raise ValueError(
            f"scheduled attempt is missing required provider jobs: {sorted(expected - jobs.keys())}"
        )

    artifacts = complete_page(
        api(f"actions/runs/{run_id}/artifacts", name=artifact_name, per_page=100),
        "artifacts",
    )
    require_unique_ids(artifacts, "Foundry artifacts")
    if len(artifacts) != 1:
        raise ValueError(
            "scheduled attempt requires exactly one Foundry artifact with its attempt name"
        )
    artifact = artifacts[0]
    run = artifact["workflow_run"]
    foundry = jobs[inventory["foundry"][0]]
    start, end = job_interval(foundry)
    if (
        len(inventory["foundry"]) != 1
        or (artifact["id"], artifact["name"]) != (artifact_id, artifact_name)
        or artifact["expired"] is not False
        or type(run["id"]) is not int
        or (run["id"], run["head_branch"], run["head_sha"])
        != (run_id, "main", source["head"])
        or not start <= utc_timestamp(artifact["created_at"]) <= end
    ):
        raise ValueError(
            "Foundry artifact does not match the successful scheduled job and attempt"
        )
    return {
        "jobs": {name: jobs[name]["id"] for name in sorted(jobs)},
        "foundryArtifact": {
            "id": artifact["id"],
            "name": artifact["name"],
            "jobId": foundry["id"],
        },
    }


def latest_record(records: list[tuple[datetime, dict]], label: str) -> dict:
    when, latest = max(records, key=lambda record: record[0])
    if sum(timestamp == when for timestamp, _ in records) != 1:
        raise ValueError(f"ambiguous latest {label}")
    return latest


def managed_attempt_time(run: dict, created: datetime) -> datetime:
    if run["run_attempt"] == 1:
        return created

    attempt = api(f"actions/runs/{run['id']}/attempts/{run['run_attempt']}")
    require_unique_ids([attempt], "managed CodeQL attempt records")
    fields = (
        "id",
        "run_attempt",
        "event",
        "path",
        "head_branch",
        "head_sha",
        "status",
        "conclusion",
        "run_started_at",
    )
    if type(attempt["run_attempt"]) is not int or any(
        attempt.get(field) != run.get(field) for field in fields
    ):
        raise ValueError("managed CodeQL attempt changed or could not be confirmed")
    attempt_created = utc_timestamp(attempt["created_at"])
    if attempt_created < created:
        raise ValueError("provider cannot establish managed CodeQL rerun order")
    started = attempt.get("run_started_at")
    if started is not None:
        started = utc_timestamp(started)
        if started < created:
            raise ValueError("provider cannot establish managed CodeQL rerun order")
    # GitHub can report the rerun's creation before it has a start time.
    effective = attempt_created if attempt_created > created else started
    if effective is None or effective <= created:
        raise ValueError("provider cannot establish managed CodeQL rerun order")
    return effective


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
    require_unique_ids(candidates, "managed CodeQL runs")
    created_runs = []
    for run in candidates:
        if type(run["run_attempt"]) is not int or run["run_attempt"] <= 0:
            raise ValueError("managed CodeQL run requires a positive provider attempt")
        created_runs.append((utc_timestamp(run["created_at"]), run))

    latest_run = latest_record(created_runs, "managed CodeQL run")
    if (latest_run["status"], latest_run["conclusion"]) != ("completed", "success"):
        raise ValueError("latest default CodeQL run is incomplete or failed")
    attempts = [
        (managed_attempt_time(run, created), run) for created, run in created_runs
    ]
    latest_record(attempts, "managed CodeQL attempt")
    selected_at = next(when for when, run in attempts if run is latest_run)
    if any(
        when >= selected_at
        and (run["status"], run["conclusion"]) != ("completed", "success")
        for when, run in attempts
    ):
        raise ValueError("latest default CodeQL attempt is incomplete or failed")
    # A later rerun can veto promotion, but cannot supply jobs for the latest run.
    return latest_run["id"], latest_run["run_attempt"]


def managed_jobs(head: str, run_id: int, attempt: int) -> dict[str, int]:
    jobs = attempt_jobs(run_id, attempt)
    expected = {f"Analyze ({language})" for language in BUILD_MODES}
    if len(jobs) != len(expected) or {job["name"] for job in jobs} != expected:
        raise ValueError(
            "default run must contain exactly the five configured CodeQL jobs"
        )
    for job in jobs:
        require_successful_job(job, head, run_id, attempt)
        job_interval(job)
    return {job["name"]: job["id"] for job in jobs}


def code_scanning_analyses() -> list[dict]:
    path = "code-scanning/analyses"
    page_size = 100
    query = {"ref": MAIN, "sort": "created", "direction": "desc", "per_page": page_size}
    pages = api(path, paginate=True, **query)
    if (
        not isinstance(pages, list)
        or not pages
        or any(not isinstance(page, list) or len(page) > page_size for page in pages)
        or any(len(page) != page_size for page in pages[:-1])
        or (len(pages) > 1 and not pages[-1])
    ):
        raise ValueError("incomplete CodeQL analysis pagination")
    # A numeric terminal probe detects an omitted Link or a skipped page.
    if api(path, page=len(pages) + 1, **query) != []:
        raise ValueError("incomplete CodeQL analysis pagination at the final page")

    rows = [row for page in pages for row in page]
    require_unique_ids(rows, "code-scanning analyses")
    timestamps = [utc_timestamp(row["created_at"]) for row in rows]
    if any(older > newer for newer, older in zip(timestamps, timestamps[1:])):
        raise ValueError("ambiguous CodeQL analysis pagination order")
    return rows


def managed_analyses(head: str) -> list[dict]:
    expected = {f"/language:{language}": mode for language, mode in BUILD_MODES.items()}
    categories = {category: [] for category in expected}
    for row in code_scanning_analyses():
        if (row["commit_sha"], row["ref"], row["analysis_key"]) != (
            head,
            MAIN,
            f"{MANAGED_WORKFLOW}:analyze",
        ):
            continue
        if row["category"] not in expected:
            raise ValueError("unexpected managed CodeQL analysis category")
        categories[row["category"]].append((utc_timestamp(row["created_at"]), row))

    uploads = set()
    analyses = []
    for category, build_mode in expected.items():
        if not categories[category]:
            raise ValueError(
                f"missing managed CodeQL analysis for the scheduled head: {category}"
            )
        analysis = latest_record(
            categories[category], f"managed CodeQL analysis for {category}"
        )
        if (
            (analysis["error"], analysis["tool"]["name"]) != ("", "CodeQL")
            or type(analysis["rules_count"]) is not int
            or analysis["rules_count"] <= 0
        ):
            raise ValueError(
                f"latest managed CodeQL analysis is failed or incomplete: {category}"
            )
        environment = json.loads(analysis["environment"])
        if (
            not isinstance(environment, dict)
            or environment.get("build-mode") != build_mode
        ):
            raise ValueError(f"managed CodeQL build mode differs: {category}")

        upload = analysis["sarif_id"]
        if (
            not isinstance(upload, str)
            or not (parsed := UUID(upload)).int
            or str(parsed) != upload
            or upload in uploads
        ):
            raise ValueError(
                "managed CodeQL uploads require unique, non-zero provider SARIF IDs"
            )
        uploads.add(upload)
        analyses.append(
            {
                "category": category,
                "buildMode": build_mode,
                "analysisId": analysis["id"],
                "sarifId": upload,
                "createdAt": analysis["created_at"],
            }
        )
    return analyses


def managed_state(head: str) -> dict:
    run_id, attempt = latest_managed_attempt(head)
    return {
        "head": head,
        "runId": run_id,
        "runAttempt": attempt,
        "jobs": managed_jobs(head, run_id, attempt),
        "analyses": managed_analyses(head),
    }


def managed_evidence(
    head: str, *, source: dict | None = None, previous: dict | None = None
) -> dict:
    require_current_main(head)
    if source is not None:
        require_ci_attempt(source)
    before = managed_state(head)
    if previous is not None and any(
        previous.get(key) != value for key, value in before.items()
    ):
        raise ValueError(
            "latest managed CodeQL run, jobs or analyses changed across signing"
        )
    for analysis in before["analyses"]:
        status = api(f"code-scanning/sarifs/{analysis['sarifId']}")
        if status["processing_status"] != "complete" or status["errors"] not in (
            None,
            [],
        ):
            raise ValueError("managed CodeQL upload processing is incomplete or failed")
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
    observed_at = datetime.now(timezone.utc).isoformat()
    if managed_state(head) != before:
        raise ValueError(
            "latest managed CodeQL run, jobs or analyses changed during qualification"
        )
    if source is not None:
        require_ci_attempt(source)
    require_current_main(head)
    return {
        **before,
        "openAlerts": {"high": 0, "critical": 0},
        "observedAt": observed_at,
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
    result = verified[0]["verificationResult"]
    certificate = result["signature"]["certificate"]
    if certificate.get("runnerEnvironment") != "github-hosted":
        raise ValueError("runtime attestation must certify a GitHub-hosted runner")
    predicate = result["statement"]["predicate"]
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
    if mode == "inventory":
        import yaml

        workflow = yaml.safe_load(Path(CI_WORKFLOW).read_bytes())
        inventory = scheduled_inventory(workflow["jobs"], os.environ["TIER3_GATE_NAME"])
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
            print(f"jobs={json.dumps(inventory, sort_keys=True)}", file=output)
        return

    source = identity()
    work = Path(os.environ["RUNNER_TEMP"])
    full = json.loads((work / "tier3-full/nightly-full-result.json").read_bytes())
    verify_full_suite(source, full)
    artifact_id = os.environ["FOUNDRY_ARTIFACT_ID"]
    if not re.fullmatch(r"[1-9][0-9]*", artifact_id):
        raise ValueError("LKGR requires the tested Foundry artifact ID")
    security = work / "tier3-codeql.json"
    if mode == "security":
        ci = ci_attempt_evidence(
            source,
            full,
            json.loads(os.environ["TIER3_JOBS"]),
            int(artifact_id),
            os.environ["FOUNDRY_ARTIFACT_NAME"],
        )
        receipt = {
            **source,
            "ciAttempt": ci,
            "managed": managed_evidence(source["head"], source=source),
        }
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
        ci = checked["ciAttempt"]
        if (ci["foundryArtifact"]["id"], ci["foundryArtifact"]["name"]) != (
            int(artifact_id),
            os.environ["FOUNDRY_ARTIFACT_NAME"],
        ):
            raise ValueError(
                "tested Foundry artifact differs from the verified scheduled evidence"
            )
        receipt = {
            **source,
            "kind": "lkgr",
            "fullSuite": full,
            "codeql": codeql,
            "ciAttempt": ci,
            "foundryArtifactId": artifact_id,
            "runtimeSha256": digest(work / "dev-runtime.tar.gz"),
            "attestationSha256": digest(work / "dev-runtime.intoto.jsonl"),
        }
        final = managed_evidence(source["head"], source=source, previous=codeql)
        receipt["finalCodeqlAlerts"] = {
            key: final[key]
            for key in ("head", "runId", "runAttempt", "openAlerts", "observedAt")
        }
        destination = work / "tier3-lkgr.json"
    else:
        raise ValueError(f"unknown Tier 3 receipt mode: {mode}")
    destination.write_text(json.dumps(receipt, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
