"""Attribute CI runs to UTC slots and fill a missing slot through the project App."""

import argparse
import base64
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
from urllib.parse import urlencode


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ".github/workflows/ci.yml"
POLICY = "ci/commit-identities.json"
BRANCH = "main"
SLOT_INPUT = "scheduled-slot"
RESOLVE_JOB = "resolve-scheduled-slot"
ADMISSION_JOB = "scheduled-slot"
GRACE = timedelta(minutes=30)


def timestamp(instant):
    return instant.isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_timestamp(value):
    instant = datetime.fromisoformat(value)
    if instant.tzinfo != timezone.utc or timestamp(instant) != value:
        raise ValueError("expected a UTC timestamp in YYYY-MM-DDTHH:MM:SSZ form")
    return instant


def slot_title(slot):
    return f"{Path(WORKFLOW).name} @ {timestamp(slot)}"


def reservation_step(slot):
    return f"Reserve full-suite slot {timestamp(slot)}"


def indented_block(lines, key, indent):
    """Find a YAML literal key in the fixed mapping used for workflow triggers."""
    try:
        start = lines.index(f"{' ' * indent}{key}:") + 1
    except ValueError as error:
        raise ValueError(f"{WORKFLOW} is missing the {key} schedule mapping") from error
    end = next((i for i in range(start, len(lines)) if not lines[i].startswith(" " * (indent + 1))), len(lines))
    return lines[start:end]


def cron_numbers(field, limit):
    values = field.split(",")
    if any(not 1 <= len(value) <= 2 or not value.isascii() or not value.isdecimal() for value in values):
        raise ValueError(f"{WORKFLOW} schedule requires numeric minute and hour fields")
    numbers = sorted({int(value) for value in values})
    if numbers[-1] >= limit:
        raise ValueError(f"invalid minute or hour in {WORKFLOW} schedule")
    return numbers


def schedule_times(workflow):
    """Read the daily UTC cron from the `on.schedule` block owned by ci.yml."""
    lines = [line.rstrip() for line in workflow.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    block = indented_block(indented_block(lines, "on", 0), "schedule", 2)
    if len(block) != 1 or not block[0].startswith("    - cron:"):
        raise ValueError(f"{WORKFLOW} must declare one daily UTC cron with numeric minutes and hours")
    cron = block[0].removeprefix("    - cron:").strip()
    if cron[:1] in ("'", '"') and cron[-1:] == cron[:1]:
        cron = cron[1:-1]
    fields = cron.split()
    if len(fields) != 5 or fields[2:] != ["*", "*", "*"]:
        raise ValueError(f"{WORKFLOW} must declare one daily UTC cron")
    minutes, hours = cron_numbers(fields[0], 60), cron_numbers(fields[1], 24)
    slots = [hour * 60 + minute for hour in hours for minute in minutes]
    following = [*slots[1:], slots[0] + 24 * 60]
    if any(timedelta(minutes=end - start) < GRACE for start, end in zip(slots, following, strict=True)):
        raise ValueError(f"{WORKFLOW} schedule slots must have disjoint grace windows")
    return tuple(divmod(slot, 60) for slot in slots)


def latest_slot(instant, times):
    midnight = instant.replace(hour=0, minute=0, second=0, microsecond=0)
    slots = [midnight.replace(hour=hour, minute=minute) for hour, minute in times]
    return max((slot for slot in slots if slot <= instant), default=slots[-1] - timedelta(days=1))


def matches_slot(run, slot, times, app_id):
    if run["head_branch"] != BRANCH or run["path"] != WORKFLOW:
        return False
    created = parse_timestamp(run["created_at"])
    if run["event"] == "schedule":
        return latest_slot(created, times) == slot
    return (run["event"] == "workflow_dispatch" and created >= slot + GRACE
            and run["display_title"] == slot_title(slot) and run["actor"]["id"] == app_id)


def slot_state(api, slot, times, app_id, *, current_run=None):
    pending = None
    for run in api.runs(slot):
        run_id = run["id"]
        if run_id == current_run or not matches_slot(run, slot, times, app_id):
            continue
        state = api.admission(run, slot)
        if state == "admitted":
            return "exists", run_id
        if state == "running" and current_run is not None:
            # Actions may expose a delayed conclusion after releasing the concurrency group.
            raise RuntimeError(f"GitHub has not finalized admission for run {run_id} in {slot_title(slot)}")
        if state in ("pending", "running"):
            pending = run_id
    return ("pending", pending) if pending is not None else ("missing", None)


def check_slot(api, slot, now, times, app_id, *, dispatch=False):
    """Check one due slot and read it again immediately before an App dispatch."""
    if now < slot + GRACE:
        return "waiting", None
    observation = slot_state(api, slot, times, app_id)
    if observation[0] != "missing" or not dispatch:
        return observation
    observation = slot_state(api, slot, times, app_id)
    if observation[0] != "missing":
        return observation
    try:
        return "dispatched", api.dispatch(slot)
    except RuntimeError:
        # A lost response can follow a successful write. Reconcile without posting again.
        observation = slot_state(api, slot, times, app_id)
        if observation[0] == "missing":
            raise
        return observation


def resolve_slot(run, times, app_id, requested_slot=""):
    if run["event"] == "schedule":
        return latest_slot(parse_timestamp(run["created_at"]), times)
    slot = parse_timestamp(requested_slot)
    if latest_slot(slot, times) != slot or not matches_slot(run, slot, times, app_id):
        raise ValueError("scheduled-slot dispatch requires a due UTC slot and the project App")
    return slot


def admit_run(api, slot, run_id, times, app_id):
    # Each contender reads the completed reservation while holding the same Actions job group.
    return slot_state(api, slot, times, app_id, current_run=run_id)[0] != "exists"


def complete_rows(pages, key):
    rows = [row for page in pages for row in page[key]]
    if not pages or len({row["id"] for row in rows}) != len(rows) or len(rows) != pages[0]["total_count"]:
        raise RuntimeError(f"GitHub returned an incomplete CI {key} listing")
    return rows


def admission_state(run, jobs, slot):
    reservation = reservation_step(slot)
    for job in jobs:
        if job["name"] == ADMISSION_JOB and job["status"] == "completed" and job["conclusion"] == "success":
            if any(step["name"] == reservation and step["conclusion"] == "success" for step in job["steps"]):
                return "admitted"
    if run["status"] == "completed":
        return "closed"
    current_jobs = {job["name"]: job for job in jobs if job["run_attempt"] == run["run_attempt"]}
    admission = current_jobs.get(ADMISSION_JOB)
    if admission is not None:
        status = admission["status"]
        if status == "completed":
            return "closed"
        if status == "in_progress":
            return "running"
    resolution = current_jobs.get(RESOLVE_JOB)
    if resolution and resolution["status"] == "completed" and resolution["conclusion"] != "success":
        return "closed"
    return "pending"


def gh(*args, payload=None):
    result = subprocess.run(
        ["gh", *args], input=json.dumps(payload) if payload is not None else None,
        text=True, stdout=subprocess.PIPE, timeout=20, check=True,
    )
    return json.loads(result.stdout)


class GitHub:
    def __init__(self, repository):
        self.repository = repository
        self.workflow = f"actions/workflows/{Path(WORKFLOW).name}"

    def read(self, path, *options, **params):
        query = f"?{urlencode(params)}" if params else ""
        return gh("api", "--hostname", "github.com", *options, f"repos/{self.repository}/{path}{query}")

    def file(self, path, ref):
        return base64.b64decode(self.read(f"contents/{path}", ref=ref)["content"]).decode()

    def runs(self, slot):
        pages = self.read(
            f"{self.workflow}/runs", "--paginate", "--slurp",
            branch=BRANCH, created=f">={timestamp(slot)}", per_page=100,
        )
        return complete_rows(pages, "workflow_runs")

    def admission(self, run, slot):
        pages = self.read(
            f"actions/runs/{run['id']}/jobs", "--paginate", "--slurp", filter="all", per_page=100,
        )
        return admission_state(run, complete_rows(pages, "jobs"), slot)

    def dispatch(self, slot):
        try:
            response = gh(
                "api", "--hostname", "github.com", "-X", "POST", "--input", "-",
                "-H", "X-GitHub-Api-Version: 2026-03-10",
                f"repos/{self.repository}/{self.workflow}/dispatches",
                payload={"ref": BRANCH, "inputs": {SLOT_INPUT: timestamp(slot)}},
            )
            run_id = response["workflow_run_id"]
            if type(run_id) is not int or run_id <= 0:
                raise ValueError("dispatch response has no run ID")
            return run_id
        except (subprocess.SubprocessError, OSError, KeyError, TypeError, ValueError) as error:
            raise RuntimeError(f"GitHub did not confirm dispatch for {slot_title(slot)}") from error


def app_id(policy):
    value = json.loads(policy)["scheduledDispatchActorId"]
    if type(value) is not int or value <= 0:
        raise ValueError("invalid scheduledDispatchActorId in CI identity policy")
    return value


def resolve(api):
    if os.environ["GITHUB_REF"] != f"refs/heads/{BRANCH}" or os.environ["GITHUB_REF_PROTECTED"] != "true":
        raise ValueError("scheduled CI requires protected main")
    if os.environ["OTHER_DISPATCH_MODE"] == "true":
        raise ValueError("scheduled-slot cannot be combined with another dispatch mode")
    run = api.read(f"actions/runs/{os.environ['GITHUB_RUN_ID']}")
    if (run["path"], run["head_branch"], run["head_sha"], run["event"]) != (
        WORKFLOW, BRANCH, os.environ["GITHUB_SHA"], os.environ["GITHUB_EVENT_NAME"],
    ):
        raise ValueError("scheduled CI run differs from the protected workflow context")
    slot = resolve_slot(
        run, schedule_times((ROOT / WORKFLOW).read_text()), app_id((ROOT / POLICY).read_text()),
        os.environ["SCHEDULED_SLOT_INPUT"],
    )
    output_slot(slot)


def output_slot(slot):
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print(f"slot={timestamp(slot)}", file=output)


def guard(api):
    slot = parse_timestamp(os.environ["CI_SLOT"])
    times = schedule_times((ROOT / WORKFLOW).read_text())
    publisher = app_id((ROOT / POLICY).read_text())
    if admit_run(api, slot, int(os.environ["GITHUB_RUN_ID"]), times, publisher):
        output_slot(slot)
    else:
        print(f"Full suite skipped because {slot_title(slot)} already has an admitted run.")


def report_slot(api, dispatch):
    branch = api.read(f"branches/{BRANCH}")
    if branch["protected"] is not True:
        raise ValueError("the fallback requires protected main")
    times = schedule_times(api.file(WORKFLOW, branch["commit"]["sha"]))
    publisher = app_id((ROOT / POLICY).read_text())
    now = datetime.now(timezone.utc)
    slot = latest_slot(now - GRACE, times)
    outcome, run_id = check_slot(api, slot, now, times, publisher, dispatch=dispatch)
    print(json.dumps({"slot": slot_title(slot), "outcome": outcome, "runId": run_id}))


def dispatch_with_lock(api):
    import fcntl

    git_dir = subprocess.check_output(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], text=True, timeout=10,
    ).strip()
    with (Path(git_dir) / "ci-scheduled-slot.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({"outcome": "another checker is running"}))
            return
        report_slot(api, dispatch=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dispatch", action="store_true", help="fill an unclaimed slot using the App")
    mode.add_argument("--dry-run", action="store_true", help="report the slot decision without a write (default)")
    mode.add_argument("--resolve", action="store_true", help="attribute the workflow run to a UTC slot")
    mode.add_argument("--guard", action="store_true", help="decide admission while holding the slot group")
    args = parser.parse_args()
    if not os.environ.get("GH_TOKEN"):
        parser.error("run the checker through the project App helper to provide GH_TOKEN")
    repository = os.environ.get("GITHUB_REPOSITORY") or gh("repo", "view", "--json", "nameWithOwner")["nameWithOwner"]
    api = GitHub(repository)
    if args.resolve:
        resolve(api)
    elif args.guard:
        guard(api)
    elif args.dispatch:
        dispatch_with_lock(api)
    else:
        report_slot(api, dispatch=False)


if __name__ == "__main__":
    main()
