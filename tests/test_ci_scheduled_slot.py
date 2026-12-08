from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Lock

import pytest
import yaml

from ci import scheduled_slot_fallback as fallback


SLOT = fallback.parse_timestamp("2026-12-08T02:07:00Z")
APP_ID = 123
TIMES = ((2, 7), (8, 7))


def run(run_id, delay, event="schedule", *, actor=APP_ID, branch="main"):
    return {
        "id": run_id,
        "created_at": fallback.timestamp(SLOT + timedelta(minutes=delay)),
        "event": event,
        "head_branch": branch,
        "path": fallback.WORKFLOW,
        "display_title": fallback.slot_title(SLOT) if event == "workflow_dispatch" else "ci",
        "actor": {"id": actor},
        "run_attempt": 1,
        "status": "in_progress",
    }


class FakeGitHub:
    def __init__(self, runs=()):
        self.records = list(runs)
        self.posts = []
        self.jobs = {}

    def runs(self, slot):
        assert slot == SLOT
        return list(self.records)

    def dispatch(self, slot):
        self.posts.append(slot)
        self.records.append(run(101, 30, "workflow_dispatch"))
        return 101

    def admission(self, run, slot):
        return fallback.admission_state(run, self.jobs.get(run["id"], ()), slot)

    def finish_admission(self, run_id, *, conclusion="success", reserved=True, slot=SLOT):
        self.jobs[run_id] = [{
            "name": fallback.ADMISSION_JOB, "status": "completed", "conclusion": conclusion,
            "run_attempt": 1,
            "steps": [{"name": fallback.reservation_step(slot), "conclusion": "success" if reserved else "skipped"}],
        }]


def check(api, delay=30, *, dispatch=True):
    return fallback.check_slot(api, SLOT, SLOT + timedelta(minutes=delay), TIMES, APP_ID, dispatch=dispatch)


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


@pytest.mark.parametrize("delay", [0, 29])
def test_native_run_owns_the_slot_when_created_before_the_deadline(delay):
    native = run(100, delay)
    api = FakeGitHub([native])
    assert fallback.resolve_slot(native, TIMES, APP_ID) == SLOT
    assert fallback.admit_run(api, SLOT, native["id"], TIMES, APP_ID)
    assert check(api) == ("pending", 100)
    api.finish_admission(native["id"])
    assert check(api) == ("exists", 100)
    assert api.posts == []


def test_missing_slot_dispatches_once_after_grace_and_ignores_unrelated_runs():
    api = FakeGitHub([run(100, 360), run(99, 31, "workflow_dispatch", branch="topic"),
                      run(98, 31, "workflow_dispatch", actor=999)])
    assert check(api, 29) == ("waiting", None)
    assert check(api, dispatch=False) == ("missing", None)
    assert api.posts == []
    assert check(api) == ("dispatched", 101)
    assert check(api, 35) == ("pending", 101)
    api.finish_admission(101)
    assert check(api, 35) == ("exists", 101)
    assert api.posts == [SLOT]


def test_rechecks_before_posting_when_native_run_becomes_visible(monkeypatch):
    api = FakeGitHub()
    listings = iter([[], [run(100, 29)]])
    monkeypatch.setattr(api, "runs", lambda _slot: next(listings))
    assert check(api) == ("pending", 100)
    assert api.posts == []


@pytest.mark.parametrize("delivered", [True, False])
def test_uncertain_post_is_reconciled_without_sending_again(monkeypatch, delivered):
    api = FakeGitHub()
    dispatch = api.dispatch

    def uncertain(slot):
        if delivered:
            dispatch(slot)
        else:
            api.posts.append(slot)
        raise RuntimeError("response lost")

    monkeypatch.setattr(api, "dispatch", uncertain)
    if delivered:
        assert check(api) == ("pending", 101)
    else:
        with pytest.raises(RuntimeError, match="response lost"):
            check(api)
    assert api.posts == [SLOT]


def test_lone_late_native_runs_but_skips_after_an_admitted_fallback():
    native, app_run = run(100, 35), run(101, 30, "workflow_dispatch")
    api = FakeGitHub([native])
    assert fallback.resolve_slot(native, TIMES, APP_ID) == SLOT
    assert fallback.admit_run(api, SLOT, native["id"], TIMES, APP_ID)
    api.records.append(app_run)
    api.finish_admission(app_run["id"])
    assert not fallback.admit_run(api, SLOT, native["id"], TIMES, APP_ID)


@pytest.mark.parametrize("first_event", ["schedule", "workflow_dispatch"])
def test_concurrent_admissions_recheck_the_claim_inside_the_slot_group(first_event):
    first, second = run(100, 32, first_event), run(101, 32, "workflow_dispatch")
    api = FakeGitHub([first, second])
    group = Lock()
    start = Barrier(2, timeout=5)

    def contender(run):
        requested = fallback.timestamp(SLOT) if run["event"] == "workflow_dispatch" else ""
        slot = fallback.resolve_slot(run, TIMES, APP_ID, requested)
        start.wait()
        with group:
            admitted = fallback.admit_run(api, slot, run["id"], TIMES, APP_ID)
            api.finish_admission(run["id"], reserved=admitted, slot=slot)
        return admitted

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(contender, [first, second])) == [False, True]


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "success"])
def test_failed_or_unreserved_admission_leaves_the_slot_open(conclusion):
    api = FakeGitHub([run(100, 30, "workflow_dispatch")])
    api.finish_admission(100, conclusion=conclusion, reserved=conclusion != "success")
    assert check(api, dispatch=False) == ("missing", None)
    assert check(api) == ("dispatched", 101)
    assert fallback.admit_run(api, SLOT, 101, TIMES, APP_ID)


def test_admission_commit_still_running_fails_closed():
    api = FakeGitHub([run(100, 30, "workflow_dispatch")])
    api.jobs[100] = [{"name": fallback.ADMISSION_JOB, "status": "in_progress", "run_attempt": 1}]
    assert check(api) == ("pending", 100)
    with pytest.raises(RuntimeError, match="has not finalized admission"):
        fallback.admit_run(api, SLOT, 101, TIMES, APP_ID)


@pytest.mark.parametrize("bad_run", [run(100, 29, "workflow_dispatch"), run(100, 30, "workflow_dispatch", actor=999)])
def test_rejects_a_premature_or_non_app_dispatch(bad_run):
    with pytest.raises(ValueError, match="due UTC slot and the project App"):
        fallback.resolve_slot(bad_run, TIMES, APP_ID, fallback.timestamp(SLOT))


def test_workflow_uses_same_input_run_title_and_admission_policy():
    workflow = yaml.safe_load((fallback.ROOT / fallback.WORKFLOW).read_text())
    assert workflow[True]["workflow_dispatch"]["inputs"][fallback.SLOT_INPUT]["type"] == "string"
    assert fallback.slot_title(SLOT).replace(fallback.timestamp(SLOT), "{0}") in workflow["run-name"]
    jobs = workflow["jobs"]
    resolve = jobs[fallback.RESOLVE_JOB]
    job = jobs[fallback.ADMISSION_JOB]
    assert job["needs"] == fallback.RESOLVE_JOB
    slot = f"${{{{ needs.{fallback.RESOLVE_JOB}.outputs.slot }}}}"
    assert job["concurrency"] == {"group": f"ci-admission-{slot}", "cancel-in-progress": False, "queue": "max"}
    assert resolve["steps"][-1]["run"] == "python3 -I ci/scheduled_slot_fallback.py --resolve"
    assert job["permissions"] == {"actions": "read", "contents": "read"}
    assert job["steps"][-2]["run"] == "python3 -I ci/scheduled_slot_fallback.py --guard"
    assert job["steps"][-1]["name"] == fallback.reservation_step(SLOT).replace(fallback.timestamp(SLOT), slot)


def test_dispatch_writes_the_slot_input_to_main(monkeypatch):
    def transport(*args, payload):
        assert args[-1] == "repos/example/project/actions/workflows/ci.yml/dispatches"
        assert payload == {"ref": "main", "inputs": {fallback.SLOT_INPUT: fallback.timestamp(SLOT)}}
        return {"workflow_run_id": 101}

    monkeypatch.setattr(fallback, "gh", transport)
    assert fallback.GitHub("example/project").dispatch(SLOT) == 101


def test_incomplete_provider_listing_cannot_trigger_a_dispatch(monkeypatch):
    def transport(*args):
        assert "--paginate" in args
        return [{"total_count": 2, "workflow_runs": [run(100, 25)]}]

    monkeypatch.setattr(fallback, "gh", transport)
    with pytest.raises(RuntimeError, match="incomplete CI workflow_runs listing"):
        check(fallback.GitHub("example/project"))


def test_dispatch_lock_excludes_overlapping_checker_invocation(tmp_path, monkeypatch, capsys):
    pytest.importorskip("fcntl")
    api = FakeGitHub()
    monkeypatch.setattr(fallback.subprocess, "check_output", lambda *args, **kwargs: str(tmp_path))

    def report(client, dispatch):
        assert client is api and dispatch is True
        fallback.dispatch_with_lock(api)

    monkeypatch.setattr(fallback, "report_slot", report)
    fallback.dispatch_with_lock(api)
    assert "another checker is running" in capsys.readouterr().out
