"""Attribute CI runs to UTC slots and fill a missing slot through the project App."""

import argparse
import base64
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlencode


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ".github/workflows/ci.yml"
POLICY = "ci/commit-identities.json"
BRANCH = "main"
SLOT_INPUT = "scheduled-slot"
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


def schedule_times(workflow):
    """Read the daily UTC cron from the `on.schedule` block owned by ci.yml."""
    block = re.search(r"^on:\n(?: +[^\n]*\n)*?  schedule:\n((?: {4,}[^\n]*\n)+)", workflow, re.MULTILINE)
    cron = re.fullmatch(r"    - cron: (['\"]?)([0-9,]+) ([0-9,]+) \* \* \*\1\n", block[1]) if block else None
    if not cron:
        raise ValueError(f"{WORKFLOW} must declare one daily UTC cron with numeric minutes and hours")
    minutes, hours = (sorted({int(value) for value in field.split(",")}) for field in cron.groups()[1:])
    if minutes[-1] >= 60 or hours[-1] >= 24:
        raise ValueError(f"invalid minute or hour in {WORKFLOW} schedule")
    slots = [hour * 60 + minute for hour in hours for minute in minutes]
    following = [*slots[1:], slots[0] + 24 * 60]
    if any(timedelta(minutes=end - start) < GRACE for start, end in zip(slots, following, strict=True)):
        raise ValueError(f"{WORKFLOW} schedule slots must have disjoint grace windows")
    return tuple(divmod(slot, 60) for slot in slots)


def latest_slot(instant, times):
    midnight = instant.replace(hour=0, minute=0, second=0, microsecond=0)
    slots = [midnight.replace(hour=hour, minute=minute) for hour, minute in times]
    return max((slot for slot in slots if slot <= instant), default=slots[-1] - timedelta(days=1))


def slot_owner(runs, slot, app_id):
    candidates = []
    deadline = slot + GRACE
    for run in runs:
        if run["head_branch"] != BRANCH or run["path"] != WORKFLOW:
            continue
        created = parse_timestamp(run["created_at"])
        if run["event"] == "schedule" and slot <= created < deadline:
            candidates.append((created, run["id"]))
        if (run["event"] == "workflow_dispatch" and created >= deadline
                and run["display_title"] == slot_title(slot) and run["actor"]["id"] == app_id):
            candidates.append((created, run["id"]))
    return min(candidates)[1] if candidates else None


def check_slot(api, slot, now, app_id, *, dispatch=False):
    """Check one due slot and read it again immediately before an App dispatch."""
    if now < slot + GRACE:
        return "waiting", None
    existing = slot_owner(api.runs(slot), slot, app_id)
    if existing is not None or not dispatch:
        return ("exists", existing) if existing is not None else ("missing", None)
    existing = slot_owner(api.runs(slot), slot, app_id)
    if existing is not None:
        return "exists", existing
    try:
        return "dispatched", api.dispatch(slot)
    except RuntimeError:
        # A lost response can follow a successful write. Reconcile without posting again.
        existing = slot_owner(api.runs(slot), slot, app_id)
        if existing is None:
            raise
        return "exists", existing


def admit_run(api, run, times, app_id, requested_slot=""):
    created = parse_timestamp(run["created_at"])
    if run["event"] == "schedule":
        slot = latest_slot(created, times)
        if created >= slot + GRACE:
            return None
    else:
        slot = parse_timestamp(requested_slot)
        if latest_slot(slot, times) != slot or slot_owner([run], slot, app_id) != run["id"]:
            raise ValueError("scheduled-slot dispatch requires a due UTC slot and the project App")
    # Include the current run even if the list endpoint has yet to index it.
    return slot if slot_owner([*api.runs(slot), run], slot, app_id) == run["id"] else None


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
        runs = [run for page in pages for run in page["workflow_runs"]]
        if not pages or len({run["id"] for run in runs}) != len(runs) or len(runs) != pages[0]["total_count"]:
            raise RuntimeError("GitHub returned an incomplete CI run listing")
        return runs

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


def guard(api):
    if os.environ["GITHUB_REF"] != f"refs/heads/{BRANCH}" or os.environ["GITHUB_REF_PROTECTED"] != "true":
        raise ValueError("scheduled CI requires protected main")
    if os.environ["OTHER_DISPATCH_MODE"] == "true":
        raise ValueError("scheduled-slot cannot be combined with another dispatch mode")
    run = api.read(f"actions/runs/{os.environ['GITHUB_RUN_ID']}")
    if (run["path"], run["head_branch"], run["head_sha"], run["event"]) != (
        WORKFLOW, BRANCH, os.environ["GITHUB_SHA"], os.environ["GITHUB_EVENT_NAME"],
    ):
        raise ValueError("scheduled CI run differs from the protected workflow context")
    slot = admit_run(
        api, run, schedule_times((ROOT / WORKFLOW).read_text()), app_id((ROOT / POLICY).read_text()),
        os.environ["SCHEDULED_SLOT_INPUT"],
    )
    if slot is None:
        print("Full suite skipped because this run does not own a scheduled slot.")
        return
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print(f"slot={timestamp(slot)}", file=output)
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
        print(f"Full suite slot `{slot_title(slot)}`", file=summary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dispatch", action="store_true", help="fill an unclaimed slot using the App")
    mode.add_argument("--dry-run", action="store_true", help="report the slot decision without a write (default)")
    mode.add_argument("--guard", action="store_true", help="check the in-workflow run against its slot")
    args = parser.parse_args()
    if not os.environ.get("GH_TOKEN"):
        parser.error("run the checker through the project App helper to provide GH_TOKEN")
    repository = os.environ.get("GITHUB_REPOSITORY") or gh("repo", "view", "--json", "nameWithOwner")["nameWithOwner"]
    api = GitHub(repository)
    if args.guard:
        guard(api)
        return
    branch = api.read(f"branches/{BRANCH}")
    if branch["protected"] is not True:
        raise ValueError("the fallback requires protected main")
    head = branch["commit"]["sha"]
    times = schedule_times(api.file(WORKFLOW, head))
    publisher = app_id((ROOT / POLICY).read_text())
    now = datetime.now(timezone.utc)
    slot = latest_slot(now - GRACE, times)
    outcome, run_id = check_slot(api, slot, now, publisher, dispatch=args.dispatch)
    print(json.dumps({"slot": slot_title(slot), "outcome": outcome, "runId": run_id}))


if __name__ == "__main__":
    main()
