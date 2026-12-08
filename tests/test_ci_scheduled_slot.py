from datetime import timedelta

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
    }


class FakeGitHub:
    def __init__(self, runs=()):
        self.records = list(runs)
        self.posts = []

    def runs(self, slot):
        assert slot == SLOT
        return list(self.records)

    def dispatch(self, slot):
        self.posts.append(slot)
        self.records.append(run(101, 30, "workflow_dispatch"))
        return 101


def check(api, delay=30, *, dispatch=True):
    return fallback.check_slot(api, SLOT, SLOT + timedelta(minutes=delay), APP_ID, dispatch=dispatch)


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


@pytest.mark.parametrize("delay", [0, 29])
def test_native_run_owns_the_slot_when_created_before_the_deadline(delay):
    native = run(100, delay)
    api = FakeGitHub([native])
    assert check(api) == ("exists", 100)
    assert fallback.admit_run(api, native, TIMES, APP_ID) == SLOT
    assert api.posts == []


def test_missing_slot_dispatches_once_after_grace_and_ignores_unrelated_runs():
    api = FakeGitHub([run(100, 30), run(99, 31, "workflow_dispatch", branch="topic"),
                      run(98, 31, "workflow_dispatch", actor=999)])
    assert check(api, 29) == ("waiting", None)
    assert check(api, dispatch=False) == ("missing", None)
    assert api.posts == []
    assert check(api) == ("dispatched", 101)
    assert check(api, 35) == ("exists", 101)
    assert api.posts == [SLOT]
    assert fallback.admit_run(api, api.records[0], TIMES, APP_ID) is None
    assert fallback.admit_run(api, api.records[-1], TIMES, APP_ID, fallback.timestamp(SLOT)) == SLOT


def test_rechecks_before_posting_when_native_run_becomes_visible(monkeypatch):
    api = FakeGitHub()
    listings = iter([[], [run(100, 29)]])
    monkeypatch.setattr(api, "runs", lambda _slot: next(listings))
    assert check(api) == ("exists", 100)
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
        assert check(api) == ("exists", 101)
    else:
        with pytest.raises(RuntimeError, match="response lost"):
            check(api)
    assert api.posts == [SLOT]


def test_a_native_and_fallback_or_two_fallbacks_admit_only_one_run():
    early, late = run(100, 29), run(104, 32)
    first, second = run(101, 30, "workflow_dispatch"), run(102, 30, "workflow_dispatch")
    key = fallback.timestamp(SLOT)
    api = FakeGitHub([late, second, first])
    assert fallback.admit_run(api, first, TIMES, APP_ID, key) == SLOT
    assert fallback.admit_run(api, second, TIMES, APP_ID, key) is None
    assert fallback.admit_run(api, late, TIMES, APP_ID) is None
    api.records.append(early)
    assert fallback.admit_run(api, first, TIMES, APP_ID, key) is None
    assert fallback.admit_run(api, early, TIMES, APP_ID) == SLOT


@pytest.mark.parametrize("bad_run", [run(100, 29, "workflow_dispatch"), run(100, 30, "workflow_dispatch", actor=999)])
def test_rejects_a_premature_or_non_app_dispatch(bad_run):
    with pytest.raises(ValueError, match="due UTC slot and the project App"):
        fallback.admit_run(FakeGitHub(), bad_run, TIMES, APP_ID, fallback.timestamp(SLOT))


def test_workflow_uses_same_input_run_title_and_admission_policy():
    workflow = yaml.safe_load((fallback.ROOT / fallback.WORKFLOW).read_text())
    assert workflow[True]["workflow_dispatch"]["inputs"][fallback.SLOT_INPUT]["type"] == "string"
    assert fallback.slot_title(SLOT).replace(fallback.timestamp(SLOT), "{0}") in workflow["run-name"]
    assert f"inputs.{fallback.SLOT_INPUT}" in workflow["concurrency"]["group"]
    job = workflow["jobs"]["scheduled-slot"]
    assert job["permissions"] == {"actions": "read", "contents": "read"}
    assert job["steps"][-1]["run"] == "python3 -I ci/scheduled_slot_fallback.py --guard"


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
    with pytest.raises(RuntimeError, match="incomplete CI run listing"):
        check(fallback.GitHub("example/project"))
