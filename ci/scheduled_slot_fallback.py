"""Attribute CI runs to UTC slots and fill a missing slot through the project App."""

import argparse
import base64
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
from urllib.parse import urlencode, urlunsplit
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ".github/workflows/ci.yml"
POLICY = "ci/commit-identities.json"
BRANCH = "main"
SLOT_INPUT = "scheduled-slot"
RESERVATION_INPUT = "scheduled-reservation"
SLOT_REFS = "refs/ci-slots"
ADMISSION_JOB = "scheduled-slot"
SUITE_JOB = "Nightly full suite result"
GRACE = timedelta(minutes=30)
# https://docs.github.com/en/actions/how-tos/manage-workflow-runs/re-run-workflows-and-jobs
RERUN_RETENTION = timedelta(days=30)
DEFAULT_LOOKBACK_HOURS = 24
DEFAULT_MAX_DISPATCHES = 1
DEFAULT_MAX_ATTEMPTS = 2
REF_ERRORS = (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError, RuntimeError)


def timestamp(instant):
    return instant.isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_timestamp(value):
    instant = datetime.fromisoformat(value)
    if instant.tzinfo != timezone.utc or timestamp(instant) != value:
        raise ValueError("expected a UTC timestamp in YYYY-MM-DDTHH:MM:SSZ form")
    return instant


def slot_title(slot):
    return f"{Path(WORKFLOW).name} @ {timestamp(slot)}"


def slot_ref(slot):
    return f"{SLOT_REFS}/{slot.strftime('%Y%m%dT%H%M%SZ')}"


def ref_slot(ref):
    value = ref.removeprefix(f"{SLOT_REFS}/")
    slot = datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    if slot_ref(slot) != ref:
        raise ValueError("invalid scheduled slot ref name")
    return slot


def is_sha(value):
    return isinstance(value, str) and len(value) == 40 and all(char in "0123456789abcdef" for char in value)


@dataclass(frozen=True)
class Claim:
    slot: str
    head: str
    created_at: str
    nonce: str
    run_id: int | None = None
    attempt: int | None = None
    covered_by: str | None = None
    dispatch_attempts: int = 0
    open_slot: bool = False

    def __post_init__(self):
        parse_timestamp(self.slot)
        parse_timestamp(self.created_at)
        if (not is_sha(self.head) or not isinstance(self.nonce, str) or len(self.nonce) != 32
                or any(char not in "0123456789abcdef" for char in self.nonce)):
            raise ValueError("invalid scheduled slot reservation identity")
        if (self.run_id, self.attempt) != (None, None) and any(
            type(value) is not int or value <= 0 for value in (self.run_id, self.attempt)
        ):
            raise ValueError("invalid scheduled slot owning run or attempt")
        if self.covered_by is not None and (
            self.run_id is None or parse_timestamp(self.covered_by) <= parse_timestamp(self.slot)
        ):
            raise ValueError("scheduled slot coverage requires a later owning run")
        if type(self.dispatch_attempts) is not int or self.dispatch_attempts < 0:
            raise ValueError("invalid slot dispatch attempt count")
        if type(self.open_slot) is not bool or (self.open_slot and (self.run_id is not None or not self.dispatch_attempts)):
            raise ValueError("invalid open slot reservation")

    def message(self):
        record = asdict(self)
        if self.covered_by is None:
            del record["covered_by"]
        if not self.dispatch_attempts:
            del record["dispatch_attempts"]
        if not self.open_slot:
            del record["open_slot"]
        return json.dumps({"version": 1, **record}, sort_keys=True)


def new_claim(slot, head, now, run_id=None, attempt=None, *, dispatch_attempts=0):
    return Claim(timestamp(slot), head, timestamp(now), uuid4().hex, run_id, attempt,
                 dispatch_attempts=dispatch_attempts)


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


def due_slots(times, now, lookback_hours):
    first, last = now - timedelta(hours=lookback_hours), now - GRACE
    day = first.replace(hour=0, minute=0, second=0, microsecond=0)
    while day <= last:
        for hour, minute in times:
            slot = day.replace(hour=hour, minute=minute)
            if first <= slot <= last:
                yield slot
        day += timedelta(days=1)


def decision(slot, outcome, run_id=None, **details):
    return {"slot": slot_title(slot), "outcome": outcome, "runId": run_id, **details}


def check_slots(api, times, now, head, *, lookback_hours, max_dispatches,
                max_attempts=DEFAULT_MAX_ATTEMPTS, dispatch=False):
    """Reconcile every reservation before filling due slots under the pass budget."""
    validate_lookback(lookback_hours)
    occupied = {}
    open_slots = {}
    latest_test = None
    lookback_cutoff = now - timedelta(hours=lookback_hours)
    retention_cutoff = now - RERUN_RETENTION
    for row in api.claim_refs():
        ref = row["ref"]
        slot = None
        try:
            slot = ref_slot(ref)
            sha = ref_sha(row)
            if retention_cutoff <= slot < lookback_cutoff:
                # Keep the ref for reruns and any future expansion of the lookback.
                continue
            _, claim = api.read_claim(row)
            if slot < retention_cutoff:
                outcome = reconcile_old_claim(api, slot, sha, claim, now, dispatch)
                if outcome is not None:
                    yield decision(slot, outcome, ref=ref)
                continue
            state = claim_state(api, claim, now)
            if state == "releasable":
                result = reopen_claim(api, slot, sha, claim) if dispatch else sha
                if result:
                    yield decision(slot, "released" if dispatch else "would-release", claim.run_id)
                    if claim.dispatch_attempts:
                        open_slots[slot] = result, claim.dispatch_attempts
                    continue
                state = "contended"
            if state == "open":
                open_slots[slot] = sha, claim.dispatch_attempts
                continue
            occupied[slot] = state, claim
            if state == "tested" and claim.head == head and (latest_test is None or slot > latest_test[0]):
                latest_test = slot, claim
        except REF_ERRORS as error:
            if slot is not None:
                occupied[slot] = "evidence-unavailable", None
            yield {"level": "warning", "outcome": "evidence-unavailable", "ref": ref,
                   "slot": slot_title(slot) if slot is not None else None, "error": type(error).__name__}

    dispatches = 0
    for slot in due_slots(times, now, lookback_hours):
        if slot in occupied:
            state, claim = occupied[slot]
            if claim is None:
                continue  # The warning above is the decision for this slot.
            if state == "covered-by-later":
                yield decision(slot, state, claim.run_id, coveredBy=claim.covered_by, head=claim.head)
            else:
                yield decision(slot, "exists" if state in ("admitted", "tested") else state, claim.run_id)
            continue
        expected, attempts = open_slots.get(slot, (None, 0))
        if latest_test is not None and latest_test[0] > slot:
            yield record_coverage(api, slot, now, latest_test[1], dispatch, expected=expected)
            continue
        if attempts >= max_attempts:
            yield decision(slot, "abandoned", dispatchAttempts=attempts)
            continue
        if dispatches >= max_dispatches:
            yield decision(slot, "dispatch-cap")
            continue
        result = (dispatch_slot(api, slot, head, now, expected=expected, attempts=attempts)
                  if dispatch else decision(slot, "missing"))
        if result["outcome"] in ("missing", "dispatched"):
            dispatches += 1
        yield result


def reserve(api, slot, claim, expected=None):
    return api.create_claim(slot, claim) if expected is None else api.replace_claim(slot, expected, claim)


def reconcile_old_claim(api, slot, sha, claim, now, dispatch):
    if not claim.open_slot and claim.run_id is None:
        if not ticket_expired(claim, now):
            return None
        if not dispatch:
            return "would-release"
        return "released" if reopen_claim(api, slot, sha, claim) else "contended"

    cutoff = now - RERUN_RETENTION
    if parse_timestamp(claim.created_at) >= cutoff:
        return None
    if claim.run_id is not None:
        run = api.run(claim.run_id)
        validate_owner(run, claim)
        if run["status"] != "completed" or parse_timestamp(run["updated_at"]) >= cutoff:
            return None
    if not dispatch:
        return "would-prune"
    return "pruned" if api.replace_claim(slot, sha) else "contended"


def reopen_claim(api, slot, sha, claim):
    marker = None
    if claim.dispatch_attempts:
        marker = replace(claim, run_id=None, attempt=None, nonce=uuid4().hex, open_slot=True)
    return api.replace_claim(slot, sha, marker)


def record_coverage(api, slot, now, later, dispatch, *, expected=None):
    claim = Claim(timestamp(slot), later.head, timestamp(now), uuid4().hex, later.run_id, later.attempt, later.slot)
    if dispatch and not reserve(api, slot, claim, expected):
        return decision(slot, "contended")
    return decision(slot, "covered-by-later", later.run_id, coveredBy=later.slot, head=later.head)


def dispatch_slot(api, slot, head, now, *, expected=None, attempts=0):
    claim = new_claim(slot, head, now, dispatch_attempts=attempts + 1)
    sha = reserve(api, slot, claim, expected)
    if not sha:
        return decision(slot, "contended")
    # A lost response leaves this one dispatch ticket live until it is claimed or expires.
    return decision(slot, "dispatched", api.dispatch(slot, sha))


def resolve_slot(run, times, app_id, requested_slot=""):
    if run["event"] == "schedule":
        return latest_slot(parse_timestamp(run["created_at"]), times)
    slot = parse_timestamp(requested_slot)
    if latest_slot(slot, times) != slot or not matches_slot(run, slot, times, app_id):
        raise ValueError("scheduled-slot dispatch requires a due UTC slot and the project App")
    return slot


def admit_run(api, slot, head, now, run_id, attempt, ticket=""):
    if slot < now - RERUN_RETENTION:
        return None
    if not ticket:
        owner = new_claim(slot, head, now, run_id, attempt)
        reservation = api.create_claim(slot, owner)
        if reservation:
            return reservation
        existing = api.claim(slot)
        if existing is not None and existing[1].open_slot:
            sha, marker = existing
            return api.replace_claim(slot, sha, replace(owner, dispatch_attempts=marker.dispatch_attempts))
        return None
    existing = api.claim(slot)
    if existing is None or existing[0] != ticket or existing[1].run_id is not None or existing[1].open_slot:
        return None
    claim = existing[1]
    if ticket_expired(claim, now):
        return None
    owner = replace(claim, head=head, run_id=run_id, attempt=attempt)
    return api.replace_claim(slot, ticket, owner)


def complete_rows(pages, key):
    rows = [row for page in pages for row in page[key]]
    if not pages or len({row["id"] for row in rows}) != len(rows) or len(rows) != pages[0]["total_count"]:
        raise RuntimeError(f"GitHub returned an incomplete CI {key} listing")
    return rows


def ticket_expired(claim, now):
    return now >= parse_timestamp(claim.created_at) + GRACE


def claim_state(api, claim, now):
    if claim.covered_by is not None:
        return "covered-by-later"
    if claim.open_slot:
        return "open"
    if claim.run_id is None:
        return "releasable" if ticket_expired(claim, now) else "pending"
    run = api.attempt(claim)
    validate_owner(run, claim)
    if run["run_attempt"] != claim.attempt:
        raise RuntimeError("GitHub run differs from the scheduled slot owner")
    jobs = {job["name"]: job for job in api.attempt_jobs(claim)}
    admission = jobs.get(ADMISSION_JOB, {})
    if job_passed(admission):
        if job_passed(jobs.get(SUITE_JOB, {})):
            return "tested"
        if can_release(run, admission, jobs):
            return "releasable"
        return "admitted"
    return "releasable" if can_release(run, admission, jobs) else "pending"


def validate_owner(run, claim):
    if (run["id"], run["head_sha"], run["head_branch"], run["path"]) != (
        claim.run_id, claim.head, BRANCH, WORKFLOW,
    ) or run["run_attempt"] < claim.attempt:
        raise RuntimeError("GitHub run differs from the scheduled slot owner")


def job_passed(job):
    return job.get("status") == "completed" and job.get("conclusion") == "success"


def can_release(run, admission, jobs):
    negative = ("failure", "cancelled", "timed_out", "startup_failure")
    if run["status"] != "completed" or run["conclusion"] not in negative or admission.get("status") != "completed":
        return False
    entry_jobs = ("plan", "preflight")
    if any(name in jobs and (jobs[name]["steps"] or jobs[name]["conclusion"] not in ("skipped", "cancelled"))
           for name in entry_jobs):
        return False
    if admission.get("conclusion") in negative:
        return True
    # A successful admission is reusable only with affirmative evidence that neither suite entry job started.
    return all(name in jobs and jobs[name]["status"] == "completed" for name in entry_jobs)


def gh(*args, payload=None):
    result = subprocess.run(
        ["gh", *args], input=json.dumps(payload) if payload is not None else None,
        text=True, capture_output=True, timeout=20, check=True,
    )
    return json.loads(result.stdout)


def ref_sha(row):
    obj = row["object"]
    sha = obj["sha"]
    if obj["type"] != "commit" or not is_sha(sha):
        raise ValueError("GitHub returned an invalid scheduled slot ref target")
    return sha


class GitHub:
    def __init__(self, repository):
        self.repository = repository
        self.workflow = f"actions/workflows/{Path(WORKFLOW).name}"
        self.remote = urlunsplit(("https", "github.com", f"/{repository}.git", "", ""))

    def read(self, path, *options, **params):
        query = f"?{urlencode(params)}" if params else ""
        return gh("api", "--hostname", "github.com", *options, f"repos/{self.repository}/{path}{query}")

    def file(self, path, ref):
        return base64.b64decode(self.read(f"contents/{path}", ref=ref)["content"]).decode()

    def attempt(self, claim):
        return self.read(f"actions/runs/{claim.run_id}/attempts/{claim.attempt}")

    def run(self, run_id):
        return self.read(f"actions/runs/{run_id}")

    def attempt_jobs(self, claim):
        pages = self.read(
            f"actions/runs/{claim.run_id}/attempts/{claim.attempt}/jobs", "--paginate", "--slurp", per_page=100,
        )
        return complete_rows(pages, "jobs")

    def request(self, method, path, payload=None):
        args = ["gh", "api", "--hostname", "github.com", "--include", "-X", method, f"repos/{self.repository}/{path}"]
        if payload is not None:
            args.extend(("--input", "-"))
        result = subprocess.run(args, input=json.dumps(payload) if payload is not None else None,
                                capture_output=True, text=True, timeout=20)
        headers, separator, body = result.stdout.partition("\n\n")
        if not separator or not headers.startswith("HTTP/"):
            raise RuntimeError(f"GitHub did not provide an HTTP response for {method} {path}")
        return int(headers.split()[1]), json.loads(body)

    def claim(self, slot):
        ref = slot_ref(slot)
        status, response = self.request("GET", f"git/ref/{ref.removeprefix('refs/')}")
        if status == 404:
            return None
        if status != 200 or response["ref"] != ref:
            raise RuntimeError(f"GitHub did not return a commit reservation for {slot_title(slot)}")
        return self.read_claim(response)

    def claim_refs(self):
        prefix = f"{SLOT_REFS.removeprefix('refs/')}/"
        pages = self.read(f"git/matching-refs/{prefix}", "--paginate", "--slurp")
        if not pages or any(not isinstance(page, list) for page in pages):
            raise RuntimeError("GitHub did not return the scheduled slot namespace")
        refs = [row for page in pages for row in page]
        if len({row["ref"] for row in refs}) != len(refs):
            raise RuntimeError("GitHub returned duplicate scheduled slot refs")
        return refs

    def read_claim(self, row):
        ref, sha = row["ref"], ref_sha(row)
        record = json.loads(self.read(f"git/commits/{sha}")["message"])
        if record.pop("version") != 1 or ref != slot_ref(parse_timestamp(record["slot"])):
            raise ValueError("scheduled slot reservation does not match its ref")
        if record["run_id"] is None and "dispatch_attempts" not in record:
            record["dispatch_attempts"] = 1  # An unbound legacy reservation was a dispatch ticket.
        return sha, Claim(**record)

    def create_claim(self, slot, claim):
        tree = self.read(f"git/commits/{claim.head}")["tree"]["sha"]
        author = reservation_author()
        status, commit = self.request("POST", "git/commits", {
            "message": claim.message(), "tree": tree, "parents": [claim.head], "author": author,
        })
        if status != 201 or not is_sha(commit.get("sha")):
            raise RuntimeError(f"GitHub did not create the reservation commit for {slot_title(slot)}")
        sha = commit["sha"]
        status, response = self.request("POST", "git/refs", {"ref": slot_ref(slot), "sha": sha})
        if status == 201 and response["object"]["sha"] == sha:
            return sha
        if status == 422 and response.get("message") == "Reference already exists":
            return None
        if status in (409, 422) and self.claim(slot) is not None:
            return None
        raise RuntimeError(f"GitHub did not confirm the reservation for {slot_title(slot)} (HTTP {status})")

    def replace_claim(self, slot, expected, owner=None):
        """Compare and exchange the reservation ref. An empty new SHA deletes it."""
        ref = slot_ref(slot)
        git = ["git", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]
        new_sha = ""
        try:
            if owner is not None:
                author = reservation_author()
                subprocess.run([*git, "fetch", "--no-tags", "--no-write-fetch-head", "--depth=1", self.remote, ref],
                               capture_output=True, timeout=20, check=True)
                new_sha = subprocess.check_output(
                    [*git, "-c", f"user.name={author['name']}", "-c", f"user.email={author['email']}",
                     "commit-tree", f"{expected}^{{tree}}", "-p", expected, "-m", owner.message()],
                    text=True, stderr=subprocess.PIPE, timeout=10,
                ).strip()
                if not is_sha(new_sha):
                    raise RuntimeError("Git did not create the slot owner commit")
            # The lease is scoped to this slot ref and never updates a branch or a tag.
            subprocess.run([*git, "push", f"--force-with-lease={ref}:{expected}", self.remote, f"{new_sha}:{ref}"],
                           capture_output=True, timeout=20, check=True)
        except subprocess.SubprocessError:
            seen = self.claim(slot)
            current = seen[0] if seen is not None else ""
            if current == expected:
                raise RuntimeError(f"GitHub did not update {slot_title(slot)}") from None
            if current != new_sha:
                return False
        return new_sha or True

    def dispatch(self, slot, ticket):
        try:
            response = gh(
                "api", "--hostname", "github.com", "-X", "POST", "--input", "-",
                "-H", "X-GitHub-Api-Version: 2026-03-10",
                f"repos/{self.repository}/{self.workflow}/dispatches",
                payload={"ref": BRANCH, "inputs": {SLOT_INPUT: timestamp(slot), RESERVATION_INPUT: ticket}},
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


def reservation_author():
    policy = (ROOT / POLICY).read_text()
    prefix = f"{app_id(policy)}+"
    identities = [row for row in json.loads(policy)["identities"] if row["use"] == "all" and row["email"].startswith(prefix)]
    if len(identities) != 1:
        raise ValueError("the scheduled App needs one commit identity")
    return {key: identities[0][key] for key in ("name", "email")}


def resolve(api):
    if os.environ["GITHUB_REF"] != f"refs/heads/{BRANCH}" or os.environ["GITHUB_REF_PROTECTED"] != "true":
        raise ValueError("scheduled CI requires protected main")
    if os.environ["OTHER_DISPATCH_MODE"] == "true":
        raise ValueError("scheduled-slot cannot be combined with another dispatch mode")
    if os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch" and not is_sha(os.environ["SCHEDULED_RESERVATION"]):
        raise ValueError("scheduled-slot dispatch requires a reservation ticket")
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
    run_id, attempt = current_attempt()
    reservation = admit_run(
        api, slot, os.environ["GITHUB_SHA"], datetime.now(timezone.utc), run_id, attempt,
        os.environ["SCHEDULED_RESERVATION"],
    )
    if not reservation:
        print(f"Full suite skipped because this run did not reserve {slot_title(slot)}.")
        return
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print(f"reservation={reservation}", file=output)
        print(f"slot={timestamp(slot)}", file=output)
        print(f"run-id={run_id}", file=output)
        print(f"run-attempt={attempt}", file=output)
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
        print(f"Full suite slot `{slot_title(slot)}` reserved by run `{run_id}` attempt `{attempt}`.", file=summary)


def current_attempt():
    return int(os.environ["GITHUB_RUN_ID"]), int(os.environ["GITHUB_RUN_ATTEMPT"])


def release(api):
    slot = parse_timestamp(os.environ["CI_SLOT"])
    expected = os.environ["CI_RESERVATION"]
    existing = api.claim(slot)
    if existing is None or existing[0] != expected:
        return
    claim = existing[1]
    if (claim.run_id, claim.attempt) != current_attempt():
        raise RuntimeError("reservation belongs to a different Actions attempt")
    reopen_claim(api, slot, expected, claim)


def report_slots(api, args):
    branch = api.read(f"branches/{BRANCH}")
    if branch["protected"] is not True:
        raise ValueError("the fallback requires protected main")
    head = branch["commit"]["sha"]
    times = schedule_times(api.file(WORKFLOW, head))
    now = datetime.now(timezone.utc)
    for result in check_slots(
        api, times, now, head, lookback_hours=args.lookback_hours,
        max_dispatches=args.max_dispatches, max_attempts=args.max_attempts_per_slot, dispatch=args.dispatch,
    ):
        print(json.dumps(result), flush=True)


def positive_int(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return number


def validate_lookback(hours):
    max_hours = RERUN_RETENTION // timedelta(hours=1)
    if type(hours) is not int or not 1 <= hours <= max_hours:
        raise ValueError(f"lookback must be an integer between 1 and {max_hours} hours (the slot retention window)")
    return hours


def lookback_hours(value):
    try:
        return validate_lookback(int(value))
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dispatch", action="store_true", help="fill an unclaimed slot using the App")
    mode.add_argument("--dry-run", action="store_true", help="report the slot decision without a write (default)")
    mode.add_argument("--resolve", action="store_true", help="attribute the workflow run to a UTC slot")
    mode.add_argument("--guard", action="store_true", help="decide admission while holding the slot group")
    mode.add_argument("--release", action="store_true", help="release an admission that failed before the suite")
    parser.add_argument("--lookback-hours", type=lookback_hours, default=DEFAULT_LOOKBACK_HOURS,
                        help="age of the oldest slot eligible for fallback (default: %(default)s)")
    parser.add_argument("--max-dispatches", type=positive_int, default=DEFAULT_MAX_DISPATCHES,
                        help="maximum App dispatches in one checker pass (default: %(default)s)")
    parser.add_argument("--max-attempts-per-slot", type=positive_int, default=DEFAULT_MAX_ATTEMPTS,
                        help="maximum App dispatch attempts for one slot (default: %(default)s)")
    args = parser.parse_args()
    if not os.environ.get("GH_TOKEN"):
        parser.error("run the checker through the project App helper to provide GH_TOKEN")
    repository = os.environ.get("GITHUB_REPOSITORY") or gh("repo", "view", "--json", "nameWithOwner")["nameWithOwner"]
    api = GitHub(repository)
    if args.resolve:
        resolve(api)
    elif args.guard:
        guard(api)
    elif args.release:
        release(api)
    else:
        report_slots(api, args)


if __name__ == "__main__":
    main()
