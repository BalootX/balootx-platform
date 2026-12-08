from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import subprocess
from threading import Barrier, Lock

import pytest
import yaml

from ci import scheduled_slot_fallback as fallback


SLOT = fallback.parse_timestamp("2026-12-08T02:07:00Z")
LATER = SLOT + timedelta(hours=6)
APP_ID = 123
TIMES = ((2, 7), (8, 7))
HEAD = "a" * 40
OTHER_HEAD = "c" * 40
DUE = SLOT + fallback.GRACE


def run(run_id, delay, event="schedule", *, actor=APP_ID, branch="main"):
    return {
        "id": run_id,
        "created_at": fallback.timestamp(SLOT + timedelta(minutes=delay)),
        "updated_at": fallback.timestamp(SLOT + timedelta(minutes=delay)),
        "event": event,
        "head_branch": branch,
        "head_sha": HEAD,
        "path": fallback.WORKFLOW,
        "display_title": fallback.slot_title(SLOT) if event == "workflow_dispatch" else "ci",
        "actor": {"id": actor},
        "run_attempt": 1,
        "status": "in_progress",
        "conclusion": None,
    }


def job(name, conclusion, steps=()):
    return {"name": name, "status": "completed", "conclusion": conclusion, "steps": list(steps)}


class FakeGitHub(fallback.GitHub):
    """Model the ref store's atomic writes without ever serving a workflow run listing."""

    def __init__(self):
        super().__init__("example/project")
        self.lock = Lock()
        self.objects = {}
        self.refs = {}
        self.create_statuses = []
        self.posts = []
        self.dispatch_slots = []
        self.attempts = {}
        self.current_runs = {}
        self.jobs = {}

    def save(self, record):
        sha = f"{len(self.objects) + 1:040x}"
        self.objects[sha] = record
        return sha

    def read(self, path, *options, **params):
        if path in (f"git/commits/{HEAD}", f"git/commits/{OTHER_HEAD}"):
            return {"tree": {"sha": "b" * 40}}
        if path.startswith("git/commits/"):
            return {"message": self.objects[path.rsplit("/", 1)[-1]]}
        if path == "git/matching-refs/ci-slots/":
            assert options == ("--paginate", "--slurp")
            with self.lock:
                return [[self.ref_row(ref, sha) for ref, sha in self.refs.items()]]
        pytest.fail(f"unexpected GitHub request {path}")

    @staticmethod
    def ref_row(ref, sha):
        return {"ref": ref, "object": {"type": "commit", "sha": sha}}

    def request(self, method, path, payload=None):
        with self.lock:
            if method == "GET" and path.startswith("git/ref/ci-slots/"):
                ref = path.replace("git/ref/", "refs/", 1)
                sha = self.refs.get(ref)
                return (404, {}) if sha is None else (200, self.ref_row(ref, sha))
            if method == "POST" and path == "git/commits":
                assert payload["tree"] == "b" * 40 and payload["parents"][0] in (HEAD, OTHER_HEAD)
                return 201, {"sha": self.save(payload["message"])}
            assert method == "POST" and path == "git/refs"
            ref = payload["ref"]
            if ref in self.refs:
                self.create_statuses.append(422)
                return 422, {"message": "Reference already exists"}
            self.refs[ref] = payload["sha"]
            self.create_statuses.append(201)
            return 201, self.ref_row(ref, self.refs[ref])

    def replace_claim(self, slot, expected, owner=None):
        ref = fallback.slot_ref(slot)
        with self.lock:
            if self.refs.get(ref) != expected:
                return False
            if owner is None:
                del self.refs[ref]
                return True
            self.refs[ref] = self.save(owner.message())
            return self.refs[ref]

    def attempt(self, claim):
        return self.attempts.get(claim.run_id, run(claim.run_id, 31))

    def run(self, run_id):
        return self.current_runs.get(run_id, self.attempts.get(run_id, run(run_id, 31)))

    def attempt_jobs(self, claim):
        return self.jobs.get(claim.run_id, [])

    def dispatch(self, slot, ticket):
        assert self.refs[fallback.slot_ref(slot)] == ticket
        self.posts.append(ticket)
        self.dispatch_slots.append(slot)
        return 101


def check(api, delay=30, *, dispatch=True):
    rows = list(fallback.check_slots(api, TIMES, SLOT + timedelta(minutes=delay), HEAD,
                                    lookback_hours=1, max_dispatches=1, dispatch=dispatch))
    for row in reversed(rows):
        if row["slot"] == fallback.slot_title(SLOT):
            return row["outcome"], row["runId"]
    return "waiting", None


def native(api, run_id, delay=32):
    instant = SLOT + timedelta(minutes=delay)
    slot = fallback.resolve_slot(run(run_id, delay), TIMES, APP_ID)
    assert slot == SLOT
    claim = fallback.admit_run(api, slot, HEAD, instant, run_id, 1)
    if claim:
        api.jobs[run_id] = [job(fallback.ADMISSION_JOB, "success")]
    return claim


def test_schedule_is_parsed_from_ci_workflow():
    workflow = (fallback.ROOT / fallback.WORKFLOW).read_text()
    cron = yaml.safe_load(workflow)[True]["schedule"][0]["cron"]
    minute, hours, *_ = cron.split()
    times = fallback.schedule_times(workflow)
    assert times == tuple((int(hour), int(minute)) for hour in hours.split(","))
    changed = workflow.replace(cron, "11 1,9 * * *")
    assert fallback.schedule_times(changed) == ((1, 11), (9, 11))
    assert fallback.latest_slot(SLOT.replace(hour=0), times) == SLOT.replace(day=7, hour=times[-1][0])


@pytest.mark.parametrize("cron", ["60 2 * * *", "7 24 * * *", "*/5 2 * * *", "0,15 2 * * *", "0 2 * * 1"])
def test_schedule_rejects_unsupported_or_overlapping_utc_slots(cron):
    with pytest.raises(ValueError, match="schedule|cron"):
        fallback.schedule_times(f"on:\n  schedule:\n    - cron: '{cron}'\n")


def test_cron_accepts_comments_and_whitespace_but_rejects_extra_rows_and_long_fields():
    workflow = "on:\n  # Use UTC.\n  schedule:\n    - cron: '7   2,8 * * *'\n"
    assert fallback.schedule_times(workflow) == TIMES
    for invalid in (workflow + "      timezone: Asia/Riyadh\n", workflow.replace("7   ", "7" * 4000 + " ")):
        with pytest.raises(ValueError, match="cron|schedule"):
            fallback.schedule_times(invalid)


@pytest.mark.parametrize("delay", [0, 29, 30, 35])
def test_native_run_owns_an_open_slot_and_checker_does_not_dispatch(delay):
    api = FakeGitHub()
    assert native(api, 100, delay)
    assert check(api, max(30, delay)) == ("exists", 100)
    assert api.posts == []


def test_checker_reserves_once_and_late_native_yields_to_the_bound_fallback():
    api = FakeGitHub()
    assert check(api, 29) == ("waiting", None)
    assert check(api, dispatch=False) == ("missing", None)
    assert check(api) == ("dispatched", 101)
    ticket, claim = api.claim(SLOT)
    assert claim.run_id is None and api.posts == [ticket]
    assert check(api, 31) == ("pending", None)
    assert fallback.admit_run(api, SLOT, HEAD, DUE, 101, 1, ticket)
    api.jobs[101] = [job(fallback.ADMISSION_JOB, "success")]
    assert not native(api, 100, 35)
    assert check(api, 35) == ("exists", 101)
    assert api.posts == [ticket]


def test_concurrent_native_contenders_use_one_create_only_ref_even_without_run_listings():
    api = FakeGitHub()
    start = Barrier(2, timeout=5)

    def contender(run_id):
        start.wait()
        return native(api, run_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(bool(result) for result in pool.map(contender, (100, 101))) == 1
    assert api.create_statuses == [201, 422]
    assert api.claim(SLOT)[1].run_id in (100, 101)


def test_concurrent_checkers_skip_dispatch_when_atomic_create_returns_422(monkeypatch):
    api = FakeGitHub()
    create = api.create_claim
    start = Barrier(2, timeout=5)

    def contend(slot, claim):
        start.wait()
        return create(slot, claim)

    monkeypatch.setattr(api, "create_claim", contend)
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: check(api), range(2)))
    assert sorted(outcomes) == [("contended", None), ("dispatched", 101)]
    assert api.create_statuses == [201, 422]
    assert len(api.posts) == 1


def test_duplicate_app_deliveries_cannot_both_bind_the_same_ticket(monkeypatch):
    api = FakeGitHub()
    assert check(api) == ("dispatched", 101)
    ticket = api.posts[0]
    swap = api.replace_claim
    start = Barrier(2, timeout=5)

    def contend(slot, expected, owner):
        start.wait()
        return swap(slot, expected, owner)

    monkeypatch.setattr(api, "replace_claim", contend)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(bool(value) for value in pool.map(
            lambda run_id: fallback.admit_run(api, SLOT, HEAD, DUE, run_id, 1, ticket), (101, 102),
        )) == 1


def test_unconfirmed_dispatch_keeps_one_ticket_until_it_expires(monkeypatch):
    api = FakeGitHub()
    dispatch = api.dispatch

    def uncertain(slot, ticket):
        dispatch(slot, ticket)
        raise RuntimeError("response lost")

    monkeypatch.setattr(api, "dispatch", uncertain)
    with pytest.raises(RuntimeError, match="response lost"):
        check(api)
    ticket = api.posts[0]
    assert check(api, 59) == ("pending", None)
    monkeypatch.setattr(api, "dispatch", dispatch)
    assert check(api, 60) == ("dispatched", 101)
    assert api.posts[0] != api.posts[1]
    assert not fallback.admit_run(api, SLOT, HEAD, DUE + fallback.GRACE, 102, 1, ticket)


def test_cleanup_releases_its_failed_admission_and_the_next_run_can_reserve(monkeypatch):
    api = FakeGitHub()
    reservation = native(api, 100)
    for key, value in {"CI_SLOT": fallback.timestamp(SLOT), "CI_RESERVATION": reservation,
                       "GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "1"}.items():
        monkeypatch.setenv(key, value)
    fallback.release(api)
    assert api.claim(SLOT) is None
    assert native(api, 101)
    fallback.release(api)
    assert api.claim(SLOT)[1].run_id == 101


@pytest.mark.parametrize("conclusion", ["failure", "cancelled"])
def test_checker_reopens_a_failed_reservation_if_cleanup_did_not_run(conclusion):
    api = FakeGitHub()
    assert native(api, 100)
    api.attempts[100] = {**run(100, 31), "status": "completed", "conclusion": conclusion}
    api.jobs[100] = [job(fallback.ADMISSION_JOB, conclusion)]
    assert check(api, dispatch=False) == ("missing", None)
    assert api.claim(SLOT)[1].run_id == 100
    assert check(api) == ("dispatched", 101)


@pytest.mark.parametrize("started", [True, False])
def test_failed_workflow_after_admission_reopens_only_with_prestart_evidence(started):
    api = FakeGitHub()
    assert native(api, 100)
    api.attempts[100] = {**run(100, 31), "status": "completed", "conclusion": "cancelled"}
    steps = [{"name": "Set up job", "conclusion": "success"}] if started else []
    api.jobs[100] = [job(fallback.ADMISSION_JOB, "success"), job("preflight", "skipped"), job("plan", "cancelled", steps)]
    assert check(api) == (("exists", 100) if started else ("dispatched", 101))


def sweep(api, now, *, head=HEAD, lookback=24, cap=1, dispatch=True):
    return list(fallback.check_slots(api, TIMES, now, head, lookback_hours=lookback,
                                    max_dispatches=cap, dispatch=dispatch))


@pytest.mark.parametrize("lookback", [1, 24])
def test_checker_reconciles_an_expired_older_ticket_after_the_next_slot_is_due(lookback):
    api = FakeGitHub()
    crashed_at = LATER + timedelta(minutes=29)
    older = api.create_claim(SLOT, fallback.new_claim(SLOT, HEAD, crashed_at))
    assert sweep(api, crashed_at + timedelta(minutes=1), dispatch=False)[0]["outcome"] == "pending"
    now = crashed_at + fallback.GRACE
    rows = sweep(api, now, lookback=lookback)
    if lookback == 24:
        assert rows[0] == fallback.decision(SLOT, "released")
        assert api.dispatch_slots == [SLOT]
        assert api.claim(SLOT)[0] != older
    else:
        assert rows[0] == fallback.decision(LATER, "dispatched", 101)
        assert api.dispatch_slots == [LATER]
        assert api.claim(SLOT)[0] == older


def test_checker_reopens_an_older_bound_owner_after_the_next_slot_is_due():
    api = FakeGitHub()
    original = native(api, 100)
    assert sweep(api, LATER + fallback.GRACE, dispatch=False)[0] == fallback.decision(SLOT, "exists", 100)
    api.attempts[100] = {**run(100, 32), "status": "completed", "conclusion": "cancelled"}
    api.jobs[100] = [job(fallback.ADMISSION_JOB, "cancelled")]
    rows = sweep(api, LATER + timedelta(minutes=40))
    assert rows[0] == fallback.decision(SLOT, "released", 100)
    assert api.dispatch_slots == [SLOT]
    assert api.claim(SLOT)[0] != original


@pytest.mark.parametrize("http_status", [404, 410, 503])
def test_unavailable_owner_evidence_keeps_that_slot_closed_and_other_slots_proceed(monkeypatch, http_status):
    api = FakeGitHub()
    original = native(api, 100)

    def unavailable(claim):
        assert claim.run_id == 100
        raise subprocess.CalledProcessError(1, ["gh"], stderr=f"gh: HTTP {http_status}")

    monkeypatch.setattr(api, "attempt", unavailable)
    rows = sweep(api, LATER + fallback.GRACE)
    assert rows[0] == {"level": "warning", "outcome": "evidence-unavailable", "ref": fallback.slot_ref(SLOT),
                       "slot": fallback.slot_title(SLOT), "error": "CalledProcessError"}
    assert len(rows) == 2
    assert api.claim(SLOT)[0] == original
    assert api.dispatch_slots == [LATER]


def test_unavailable_ref_commit_keeps_that_slot_closed_and_other_slots_proceed(monkeypatch):
    api = FakeGitHub()
    original = native(api, 100)
    read = api.read

    def unavailable_commit(path, *args, **kwargs):
        if path == f"git/commits/{original}":
            raise subprocess.TimeoutExpired(["gh"], 20)
        return read(path, *args, **kwargs)

    monkeypatch.setattr(api, "read", unavailable_commit)
    rows = sweep(api, LATER + fallback.GRACE)
    assert [row["outcome"] for row in rows] == ["evidence-unavailable", "dispatched"]
    assert api.refs[fallback.slot_ref(SLOT)] == original
    assert api.dispatch_slots == [LATER]


def test_expired_completed_history_is_pruned_by_exact_sha_without_reading_its_jobs(monkeypatch):
    api = FakeGitHub()
    original = native(api, 100)
    api.attempts[100] = {**run(100, 32), "status": "completed", "conclusion": "success"}
    monkeypatch.setattr(api, "attempt_jobs", lambda claim: pytest.fail("read the expired claim's jobs"))
    swap = api.replace_claim

    def prune(slot, expected, owner=None):
        assert (slot, expected, owner) == (SLOT, original, None)
        return swap(slot, expected)

    monkeypatch.setattr(api, "replace_claim", prune)
    now = LATER + fallback.GRACE + fallback.RERUN_RETENTION
    assert sweep(api, now, lookback=1, dispatch=False)[0]["outcome"] == "would-prune"
    assert api.refs[fallback.slot_ref(SLOT)] == original
    assert sweep(api, now, lookback=1)[0]["outcome"] == "pruned"
    assert api.claim(SLOT) is None
    assert api.dispatch_slots == [LATER + fallback.RERUN_RETENTION]
    largest_lookback = fallback.RERUN_RETENTION // timedelta(hours=1)
    assert SLOT not in fallback.due_slots(TIMES, now, largest_lookback)
    assert fallback.admit_run(api, SLOT, HEAD, now, 100, 2) is None


def test_successful_native_rerun_still_finds_its_reservation_after_the_lookback():
    api = FakeGitHub()
    original = native(api, 100)
    api.attempts[100] = {**run(100, 32), "status": "completed", "conclusion": "success"}
    now = SLOT + timedelta(days=2)
    rows = sweep(api, now)
    assert not any(row["slot"] == fallback.slot_title(SLOT) for row in rows)
    assert fallback.admit_run(api, SLOT, HEAD, now, 100, 2) is None
    assert api.claim(SLOT)[0] == original
    assert SLOT not in api.dispatch_slots


def test_active_current_attempt_survives_pruning_even_if_the_original_attempt_completed():
    api = FakeGitHub()
    original = native(api, 100)
    api.attempts[100] = {**run(100, 32), "status": "completed", "conclusion": "success"}
    api.current_runs[100] = {**run(100, 32), "run_attempt": 2}
    now = LATER + fallback.RERUN_RETENTION
    rows = sweep(api, now)
    assert not any(row["outcome"] == "pruned" for row in rows)
    assert api.claim(SLOT)[0] == original


def test_retention_covers_a_workflow_finished_long_after_its_slot():
    api = FakeGitHub()
    original = native(api, 100)
    completed_at = SLOT + timedelta(days=3)
    api.attempts[100] = {**run(100, 32), "status": "completed", "conclusion": "success",
                         "updated_at": fallback.timestamp(completed_at)}
    sweep(api, SLOT + timedelta(days=31))
    assert api.claim(SLOT)[0] == original
    assert sweep(api, completed_at + fallback.RERUN_RETENTION + timedelta(seconds=1))[0]["outcome"] == "pruned"


def test_pruning_keeps_unbound_tickets_and_releases_expired_ones_as_history():
    api = FakeGitHub()
    now = SLOT + fallback.RERUN_RETENTION + timedelta(seconds=1)
    ticket = api.create_claim(SLOT, fallback.new_claim(SLOT, HEAD, now, dispatch_attempts=1))
    sweep(api, now)
    assert api.claim(SLOT)[0] == ticket
    rows = sweep(api, now + fallback.GRACE)
    assert rows[0]["outcome"] == "released"
    assert api.claim(SLOT)[1].open_slot


def test_lookback_greater_than_retention_is_rejected_before_reading_refs(monkeypatch):
    api = FakeGitHub()
    monkeypatch.setattr(api, "claim_refs", lambda: pytest.fail("loaded refs with invalid configuration"))
    max_hours = fallback.RERUN_RETENTION // timedelta(hours=1)
    assert fallback.lookback_hours(str(max_hours)) == max_hours
    with pytest.raises(fallback.argparse.ArgumentTypeError, match="slot retention window"):
        fallback.lookback_hours(str(max_hours + 1))
    with pytest.raises(ValueError, match="slot retention window"):
        sweep(api, DUE, lookback=max_hours + 1)


def test_expired_dispatches_keep_a_durable_attempt_count_and_newer_slots_proceed():
    api = FakeGitHub()
    first_check = LATER + fallback.GRACE
    assert sweep(api, first_check)[0] == fallback.decision(SLOT, "dispatched", 101)
    assert api.claim(SLOT)[1].dispatch_attempts == 1
    sweep(api, first_check + fallback.GRACE)
    assert api.claim(SLOT)[1].dispatch_attempts == 2
    rows = sweep(api, first_check + 2 * fallback.GRACE)
    assert rows[1] == fallback.decision(SLOT, "abandoned", dispatchAttempts=2)
    assert api.claim(SLOT)[1].open_slot
    assert api.dispatch_slots == [SLOT, SLOT, LATER]
    assert sweep(api, first_check + 2 * fallback.GRACE)[0]["outcome"] == "abandoned"
    assert api.dispatch_slots == [SLOT, SLOT, LATER]


def test_failed_app_admission_cleanup_preserves_the_dispatch_attempt(monkeypatch):
    api = FakeGitHub()
    assert check(api) == ("dispatched", 101)
    reservation = fallback.admit_run(api, SLOT, HEAD, DUE, 101, 1, api.posts[0])
    assert reservation
    for key, value in {"CI_SLOT": fallback.timestamp(SLOT), "CI_RESERVATION": reservation,
                       "GITHUB_RUN_ID": "101", "GITHUB_RUN_ATTEMPT": "1"}.items():
        monkeypatch.setenv(key, value)
    fallback.release(api)
    marker = api.claim(SLOT)[1]
    assert marker.open_slot and marker.dispatch_attempts == 1
    rows = list(fallback.check_slots(api, TIMES, DUE, HEAD, lookback_hours=1, max_dispatches=1,
                                    max_attempts=1, dispatch=True))
    assert rows == [fallback.decision(SLOT, "abandoned", dispatchAttempts=1)]
    assert native(api, 102)
    assert api.claim(SLOT)[1].dispatch_attempts == 1


@pytest.mark.parametrize("head,suite_finished", [(HEAD, True), (OTHER_HEAD, True), (HEAD, False)])
def test_only_a_later_passing_suite_on_the_same_head_covers_an_older_slot(head, suite_finished):
    api = FakeGitHub()
    api.create_claim(LATER, fallback.new_claim(LATER, head, LATER, 105, 1))
    api.attempts[105] = {**run(105, 360), "head_sha": head}
    api.jobs[105] = [job(fallback.ADMISSION_JOB, "success")]
    if suite_finished:
        api.jobs[105].append(job(fallback.SUITE_JOB, "success"))
    now = LATER + fallback.GRACE
    rows = sweep(api, now)
    if head == HEAD and suite_finished:
        covered = fallback.decision(SLOT, "covered-by-later", 105, coveredBy=fallback.timestamp(LATER), head=HEAD)
        assert rows[0] == covered
        assert api.claim(SLOT)[1].covered_by == fallback.timestamp(LATER)
        assert sweep(api, now, head=OTHER_HEAD)[0] == covered
        assert api.dispatch_slots == []
    else:
        assert api.dispatch_slots == [SLOT]
        assert api.claim(SLOT)[1].covered_by is None


def test_checker_dispatches_oldest_first_and_stops_at_the_pass_cap():
    api = FakeGitHub()
    rows = list(fallback.check_slots(api, ((2, 7), (8, 7), (14, 7)),
                                    SLOT + timedelta(hours=13), HEAD,
                                    lookback_hours=24, max_dispatches=2, dispatch=True))
    assert api.dispatch_slots == [SLOT, LATER]
    assert [row["outcome"] for row in rows] == ["dispatched", "dispatched", "dispatch-cap"]
    assert rows[-1]["slot"] == fallback.slot_title(SLOT + timedelta(hours=12))


@pytest.mark.parametrize("bad_run", [run(100, 29, "workflow_dispatch"), run(100, 30, "workflow_dispatch", actor=999)])
def test_rejects_a_premature_or_non_app_dispatch(bad_run):
    with pytest.raises(ValueError, match="due UTC slot and the project App"):
        fallback.resolve_slot(bad_run, TIMES, APP_ID, fallback.timestamp(SLOT))


def test_workflow_binds_the_ticket_and_requires_successful_admission_before_plan_and_preflight():
    workflow = yaml.safe_load((fallback.ROOT / fallback.WORKFLOW).read_text())
    inputs = workflow[True]["workflow_dispatch"]["inputs"]
    assert inputs[fallback.SLOT_INPUT]["type"] == inputs[fallback.RESERVATION_INPUT]["type"] == "string"
    assert fallback.slot_title(SLOT).replace(fallback.timestamp(SLOT), "{0}") in workflow["run-name"]
    jobs = workflow["jobs"]
    assert f"'{fallback.SUITE_JOB}'" in jobs["ci-gate"]["name"]
    resolve, admission = jobs["resolve-scheduled-slot"], jobs[fallback.ADMISSION_JOB]
    assert resolve["permissions"] == {"actions": "read", "contents": "read"}
    assert admission["permissions"] == {"actions": "read", "contents": "write"}
    assert admission["concurrency"]["group"] == "ci-admission-${{ needs.resolve-scheduled-slot.outputs.slot }}"
    assert admission["concurrency"]["cancel-in-progress"] is False
    assert "failure() || cancelled()" in admission["steps"][-1]["if"]
    assert admission["steps"][-1]["run"].endswith(" --release")


def test_every_job_reachable_from_admission_checks_the_current_attempt():
    workflow = yaml.safe_load((fallback.ROOT / fallback.WORKFLOW).read_text())
    jobs = workflow["jobs"]
    parents = {
        name: {job["needs"]} if isinstance(job.get("needs"), str) else set(job.get("needs", []))
        for name, job in jobs.items()
    }
    descendants = {fallback.ADMISSION_JOB}
    while next_jobs := {name for name, needs in parents.items() if needs & descendants} - descendants:
        descendants |= next_jobs
    descendants.remove(fallback.ADMISSION_JOB)
    assert {"plan", "preflight", "ci-gate", "dev-runtime"} <= descendants

    slot_outputs = jobs[fallback.ADMISSION_JOB]["outputs"]
    assert slot_outputs["run-id"] == "${{ steps.admit.outputs.run-id }}"
    assert slot_outputs["run-attempt"] == "${{ steps.admit.outputs.run-attempt }}"
    assert jobs["plan"]["outputs"]["scheduled-attempt"] == "${{ steps.plan.outputs.scheduled-attempt }}"
    assert jobs["ci-gate"]["outputs"]["scheduled-attempt"] == "${{ needs.plan.outputs.scheduled-attempt }}"

    admission_check = (
        "(needs.scheduled-slot.result == 'success' && needs.scheduled-slot.outputs.slot && "
        "needs.scheduled-slot.outputs.run-id == github.run_id && "
        "needs.scheduled-slot.outputs.run-attempt == github.run_attempt)"
    )
    current_attempt = "format('{0}/{1}', github.run_id, github.run_attempt)"
    for name in descendants:
        condition = " ".join(jobs[name]["if"].split())
        if name in {"plan", "preflight", "ci-gate"}:
            assert fallback.ADMISSION_JOB in parents[name]
            assert admission_check in condition, name
        elif name == "dev-runtime":
            assert "ci-gate" in parents[name]
            assert condition.endswith(f"&& needs.ci-gate.outputs.scheduled-attempt == {current_attempt})))")
        else:
            assert "plan" in parents[name], name
            assert condition.endswith(
                f" && (needs.plan.outputs.scheduled-attempt == {current_attempt} || "
                "(github.event_name != 'schedule' && !inputs.scheduled-slot))"
            ), name


def test_guard_only_emits_attempt_outputs_after_reservation(tmp_path, monkeypatch):
    output = tmp_path / "output"
    for key, value in {
        "CI_SLOT": fallback.timestamp(SLOT), "GITHUB_SHA": HEAD,
        "GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "2", "SCHEDULED_RESERVATION": "",
        "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(fallback, "admit_run", lambda *_: None)
    fallback.guard(FakeGitHub())
    assert not output.exists()
    monkeypatch.setattr(fallback, "admit_run", lambda *_: HEAD)
    fallback.guard(FakeGitHub())
    assert dict(line.split("=", 1) for line in output.read_text().splitlines()) == {
        "reservation": HEAD, "slot": fallback.timestamp(SLOT), "run-id": "100", "run-attempt": "2",
    }


def test_dispatch_writes_the_ticket_and_slot_to_main(monkeypatch):
    def transport(*args, payload):
        assert args[-1] == "repos/example/project/actions/workflows/ci.yml/dispatches"
        assert payload == {"ref": "main", "inputs": {
            fallback.SLOT_INPUT: fallback.timestamp(SLOT), fallback.RESERVATION_INPUT: HEAD,
        }}
        return {"workflow_run_id": 101}

    monkeypatch.setattr(fallback, "gh", transport)
    assert fallback.GitHub("example/project").dispatch(SLOT, HEAD) == 101


def test_release_uses_an_exact_lease_and_preserves_a_replacement_claim(monkeypatch):
    api = fallback.GitHub("example/project")
    plan = fallback.new_claim(SLOT, HEAD, DUE, 101, 1)
    monkeypatch.setattr(api, "claim", lambda _: ("b" * 40, plan))

    def push(args, **kwargs):
        ref = fallback.slot_ref(SLOT)
        assert f"--force-with-lease={ref}:{HEAD}" in args and args[-1] == f":{ref}"
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(fallback.subprocess, "run", push)
    assert api.replace_claim(SLOT, HEAD) is False


def test_git_ref_handoff_and_release_use_compare_and_swap(tmp_path, monkeypatch):
    remote, checkout = tmp_path / "remote.git", tmp_path / "checkout"

    def git(*args, cwd=tmp_path):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True, stderr=subprocess.PIPE, timeout=10).strip()

    git("init", "--bare", str(remote))
    git("init", str(checkout))
    author = fallback.reservation_author()
    git("-c", f"user.name={author['name']}", "-c", f"user.email={author['email']}", "commit",
        "--allow-empty", "-m", "Synthetic suite source", cwd=checkout)
    head = git("rev-parse", "HEAD", cwd=checkout)
    ref = fallback.slot_ref(SLOT)
    git("push", str(remote), f"HEAD:{ref}", cwd=checkout)
    api = fallback.GitHub("example/project")
    api.remote = str(remote)
    owner = fallback.new_claim(SLOT, head, DUE, 101, 1)
    monkeypatch.chdir(checkout)
    winner = api.replace_claim(SLOT, head, owner)
    assert fallback.is_sha(winner)
    assert git("--git-dir", str(remote), "rev-parse", ref) == winner
    monkeypatch.setattr(api, "claim", lambda _: (winner, owner))
    assert api.replace_claim(SLOT, head) is False
    assert api.replace_claim(SLOT, winner) is True
