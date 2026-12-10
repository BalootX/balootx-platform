"""Controlled timeout cases selected by the hosted Windows launcher diagnostic.

Known instrumentation limits
----------------------------

- scripts/run_local_capped.ps1:13-26,38. With no `shell-entry` record for the
  launcher or fallback, `GetCurrentProcess()`, `StartTime` or the initial trace
  append may still be pending.
- scripts/run_local_capped.ps1 (`Write-LauncherPhase`). A last record of `child-start` can
  mean `Process.Start()` is pending or the `child-start-return` append stalled.
- Stream setup, drain, exit-code and handle checkpoints can likewise stall in the trace append adjacent to the real call.
- scripts/windows_launcher_timeout_fixture.py:203-259. `snapshotStatus=timed-out`
  with empty `snapshotErrors` can reflect a pending accounting, member-list or
  identity query, or the worker's final handle close.
- tests/test_local_cpu_launcher.py:340-348,392-393. With no controlled `parent.json`
  checkpoint, `Popen()` or fixture job assignment may still be pending. The
  fixture waits for the input sent by `communicate()`.

tests/test_local_cpu_launcher.py:279-286 documents how a second stall can leave
a late pipe EOF out of the final checkpoint.
"""

import json
import math
import os
from datetime import datetime, timedelta
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

import pytest

from baloot_platform.filesystem import atomic_write_text
from test_local_cpu_launcher import (
    _FIXTURE_CLEANUP_SECONDS,
    _MISSING_TEMP_DEADLINE_SECONDS,
    _trace_launcher,
)

_SNAPSHOT_CLEANUP_MARGIN_SECONDS = 0.1


def test_parent_checkpoint_survives_failed_write(tmp_path, monkeypatch):
    receipt = tmp_path / "parent.json"
    atomic_write_text(receipt, '{"launcherPid": 100}\n', fsync=True)

    def fail_sync(_fd):
        raise OSError("checkpoint sync failed")

    monkeypatch.setattr(os, "fsync", fail_sync)
    with pytest.raises(OSError, match="checkpoint sync failed"):
        atomic_write_text(receipt, '{"launcherPid": 100, "cleanup": {}}\n', fsync=True)

    assert json.loads(receipt.read_bytes()) == {"launcherPid": 100}
    assert list(tmp_path.iterdir()) == [receipt]


def test_fixture_skips_accounting_after_checkpoint_failure():
    from scripts.windows_launcher_timeout_fixture import LauncherFixtureJob

    job = LauncherFixtureJob.__new__(LauncherFixtureJob)
    job._assigned = True
    job._handle = object()
    job._terminate = Mock()
    job._counts = Mock()
    process = Mock()
    process.wait.return_value = 1
    outcome = {}

    def checkpoint():
        return "terminationSucceeded" not in outcome

    job.stop(process, deadline=0, outcome=outcome, checkpoint=checkpoint)

    assert outcome["terminationSucceeded"] is True
    assert outcome["rootExitCode"] == 1
    process.stdin.close.assert_called_once()
    job._counts.assert_not_called()


def _assert_snapshot_members(snapshot, roles, launcher_pid, launcher_created):
    from scripts.windows_launcher_timeout_fixture import EXECUTABLE_LABELS

    member_pids = snapshot["memberPidsBeforeStop"]
    assert member_pids == sorted(set(member_pids)) and all(pid > 0 for pid in member_pids)
    rows = snapshot["memberIdentitiesBeforeStop"]
    assert [row["pid"] for row in rows] == member_pids
    assert len(member_pids) == snapshot["assignedProcessesBeforeStop"]
    for name, identity in roles.items():
        assert identity["role"] == name and identity["pid"] > 0 and identity["parentPid"] > 0
        assert identity["executable"] in EXECUTABLE_LABELS
    assert roles["launcher"]["pid"] == launcher_pid, "Launcher role PID does not match the parent receipt"
    if "descendant" in roles:
        launcher, descendant = roles["launcher"], roles["descendant"]
        spawned_pid = launcher["spawnedPid"]
        assert type(spawned_pid) is int and spawned_pid == descendant["pid"], "Conflicting spawned and descendant PIDs"
        assert descendant["parentPid"] == launcher["pid"], "Descendant parent does not match the launcher"
        assert spawned_pid in member_pids
    role_by_pid = {identity["pid"]: name for name, identity in roles.items()}
    assert len(role_by_pid) == len(roles)
    for row in rows:
        assert row["status"] == "resolved", row
        role = role_by_pid.get(row["pid"], "unexpected")
        assert row.get("role") == role, row
        assert set(row) == {"pid", "role", "status", "parentPid", "created", "executable"}, row
        assert type(row["parentPid"]) is int and row["parentPid"] >= 0, row
        assert type(row["created"]) is int and row["created"] > 0, row
        assert row["executable"] in EXECUTABLE_LABELS, row
        if role in roles:
            assert row["parentPid"] == roles[role]["parentPid"], row
            assert row["executable"] == roles[role]["executable"], f"Conflicting executable labels: {row}"
        if role == "launcher":
            assert row["created"] == launcher_created, f"Conflicting launcher creation times: {row}"
    return set(member_pids)


def test_snapshot_members_reject_partial_resolution():
    snapshot = {
        "assignedProcessesBeforeStop": 2,
        "memberPidsBeforeStop": [100, 101],
        "memberIdentitiesBeforeStop": [
            {"pid": 100, "role": "launcher", "status": "resolved", "parentPid": 99,
             "created": 123, "executable": "python.exe"},
            {"pid": 101, "role": "unexpected", "status": "unresolved", "error": "access-denied"},
        ],
    }
    roles = {"launcher": {"role": "launcher", "pid": 100, "parentPid": 99, "executable": "python.exe"}}
    with pytest.raises(AssertionError, match="access-denied"):
        _assert_snapshot_members(snapshot, roles, launcher_pid=100, launcher_created=123)


def test_snapshot_members_reject_conflicting_descendant_pids():
    snapshot = {
        "assignedProcessesBeforeStop": 2,
        "memberPidsBeforeStop": [101, 102],
        "memberIdentitiesBeforeStop": [
            {"pid": 101, "role": "unexpected", "status": "resolved", "parentPid": 100,
             "created": 123, "executable": "python.exe"},
            {"pid": 102, "role": "descendant", "status": "resolved", "parentPid": 100,
             "created": 124, "executable": "python.exe"},
        ],
    }
    roles = {
        "launcher": {"role": "launcher", "pid": 100, "parentPid": 99, "executable": "python.exe", "spawnedPid": 101},
        "descendant": {"role": "descendant", "pid": 102, "parentPid": 100, "executable": "python.exe"},
    }
    with pytest.raises(AssertionError, match="Conflicting spawned and descendant PIDs"):
        _assert_snapshot_members(snapshot, roles, launcher_pid=100, launcher_created=123)


@pytest.mark.parametrize(("launcher_pid", "launcher_created", "executable", "message"), [
    pytest.param(100, 123, "python.exe", "Launcher role PID does not match", id="launcher-pid"),
    pytest.param(200, 124, "python.exe", "Conflicting launcher creation times", id="launcher-creation-time"),
    pytest.param(200, 123, "other", "Conflicting executable labels", id="executable-label"),
])
def test_snapshot_members_reject_conflicting_receipt_identities(launcher_pid, launcher_created, executable, message):
    snapshot = {
        "assignedProcessesBeforeStop": 2,
        "memberPidsBeforeStop": [200, 201],
        "memberIdentitiesBeforeStop": [
            {"pid": 200, "role": "launcher", "status": "resolved", "parentPid": 99,
             "created": 123, "executable": "python.exe"},
            {"pid": 201, "role": "descendant", "status": "resolved", "parentPid": 200,
             "created": 124, "executable": executable},
        ],
    }
    roles = {
        "launcher": {"role": "launcher", "pid": 200, "parentPid": 99, "executable": "python.exe", "spawnedPid": 201},
        "descendant": {"role": "descendant", "pid": 201, "parentPid": 200, "executable": "python.exe"},
    }
    with pytest.raises(AssertionError, match=message):
        _assert_snapshot_members(snapshot, roles, launcher_pid, launcher_created)


def _assert_timeout_pipe_eofs(evidence, case):
    before = evidence["pipeEof"]
    after = evidence["afterCleanupPipeEof"]
    cleanup = evidence["cleanup"]
    assert set(before) == {"stdout", "stderr"} and after.keys() <= before.keys()
    assert before["stdout"] is None
    assert cleanup["startedAt"] <= after["stdout"] <= cleanup["finishedAt"]

    stderr = before["stderr"]
    if case == "launcher-running":
        assert stderr is None, "Unexpected stderr EOF before running launcher cleanup"
        stderr = after.get("stderr")
        assert stderr is not None, "Missing stderr EOF"
        assert cleanup["startedAt"] <= stderr <= cleanup["finishedAt"], "stderr EOF outside the cleanup window"
    else:
        assert stderr is not None, "Missing stderr EOF"
        assert evidence["windowStarted"] <= stderr <= evidence["deadline"]
        assert after["stderr"] == stderr, "Conflicting stderr EOF observations"


def _timestamp(receipt, field):
    assert field in receipt, f"Missing timestamp {field}"
    value = receipt[field]
    assert type(value) in (int, float) and math.isfinite(value) and value >= 0, f"Invalid timestamp {field}"
    return value


def _assert_timeout_timeline(evidence, case):
    from scripts.windows_launcher_timeout_fixture import SNAPSHOT_BUDGET_SECONDS

    assert datetime.fromisoformat(evidence["utc"]).utcoffset() == timedelta(0), "Expected a UTC receipt timestamp"
    start = _timestamp(evidence, "windowStarted")
    deadline = _timestamp(evidence, "deadline")
    captured_at = _timestamp(evidence, "capturedAt")
    assert deadline - start == pytest.approx(_MISSING_TEMP_DEADLINE_SECONDS, abs=0.000001, rel=0)
    exit_observation = evidence["exitObservation"]
    if case == "launcher-running":
        assert exit_observation is None
        assert evidence["exitTiming"] == "running_at_deadline" and evidence["sampleExitCode"] is None
    else:
        exit_at = _timestamp(exit_observation, "at")
        assert start <= exit_at <= min(deadline, captured_at), "Exit observation outside the parent capture or deadline"
        assert type(exit_observation["code"]) is int and exit_observation["code"] == 0
        assert evidence["exitTiming"] == "observer_by_deadline"
        assert type(evidence["sampleExitCode"]) is int and evidence["sampleExitCode"] == 0

    sample_started = _timestamp(evidence, "sampleStarted")
    sample_finished = _timestamp(evidence, "sampleFinished")
    assert evidence["sampleSource"] == "poll" and "sampleError" not in evidence
    assert deadline <= sample_started <= sample_finished <= captured_at, "Poll outside the parent capture window"

    cleanup = evidence["cleanup"]
    snapshot_started = _timestamp(cleanup, "snapshotStartedAt")
    snapshot_seconds = _timestamp(cleanup, "snapshotSeconds")
    cleanup_started = _timestamp(cleanup, "startedAt")
    cleanup_finished = _timestamp(cleanup, "finishedAt")
    cleanup_captured_at = _timestamp(evidence, "afterCleanupCapturedAt")
    assert snapshot_seconds < SNAPSHOT_BUDGET_SECONDS, cleanup
    assert captured_at <= snapshot_started <= snapshot_started + snapshot_seconds <= cleanup_started, cleanup
    assert cleanup_started <= snapshot_started + SNAPSHOT_BUDGET_SECONDS + _SNAPSHOT_CLEANUP_MARGIN_SECONDS, cleanup
    assert cleanup_started <= cleanup_captured_at <= cleanup_finished, "Pipe capture outside the cleanup window"
    assert cleanup_finished - cleanup_started <= _FIXTURE_CLEANUP_SECONDS, cleanup

    before, after = evidence["pipeEof"], evidence["afterCleanupPipeEof"]
    assert before.keys() == after.keys() == {"stdout", "stderr"}, "Missing or unexpected pipe observation"
    assert evidence["pipeErrors"] == evidence["afterCleanupPipeErrors"] == {"stdout": None, "stderr": None}
    for stream in before:
        if before[stream] is not None:
            assert start <= _timestamp(before, stream) <= captured_at, f"{stream} EOF after the parent capture"
        assert start <= _timestamp(after, stream) <= cleanup_captured_at, f"{stream} EOF after the cleanup capture"
    _assert_timeout_pipe_eofs(evidence, case)


@pytest.fixture
def running_launcher_eof_receipt():
    return {
        "windowStarted": 100,
        "deadline": 145,
        "capturedAt": 145.1,
        "cleanup": {"startedAt": 146, "finishedAt": 147},
        "pipeEof": {"stdout": None, "stderr": None},
        "afterCleanupPipeEof": {"stdout": 146.2, "stderr": 146.1},
    }


def test_running_launcher_requires_stderr_eof(running_launcher_eof_receipt):
    _assert_timeout_pipe_eofs(running_launcher_eof_receipt, "launcher-running")
    del running_launcher_eof_receipt["afterCleanupPipeEof"]["stderr"]
    with pytest.raises(AssertionError, match="Missing stderr EOF"):
        _assert_timeout_pipe_eofs(running_launcher_eof_receipt, "launcher-running")


@pytest.mark.parametrize(("before", "after", "message"), [
    pytest.param(144, 144, "Unexpected stderr EOF before running launcher cleanup", id="before-sample"),
    pytest.param(None, 145.5, "stderr EOF outside the cleanup window", id="after-sample"),
])
def test_running_launcher_rejects_early_stderr_eof(running_launcher_eof_receipt, before, after, message):
    running_launcher_eof_receipt["pipeEof"]["stderr"] = before
    running_launcher_eof_receipt["afterCleanupPipeEof"]["stderr"] = after
    with pytest.raises(AssertionError, match=message):
        _assert_timeout_pipe_eofs(running_launcher_eof_receipt, "launcher-running")


@pytest.mark.parametrize(("field", "value", "message"), [
    pytest.param("capturedAt", 143, "Exit observation outside the parent capture", id="stale-parent-capture"),
    pytest.param("capturedAt", None, "Missing timestamp capturedAt", id="missing-parent-capture"),
    pytest.param("sampleFinished", 145.3, "Poll outside the parent capture", id="late-poll"),
    pytest.param("afterCleanupCapturedAt", 146.1, "stdout EOF after the cleanup capture", id="stale-cleanup-capture"),
])
def test_timeout_timeline_rejects_conflicting_capture(field, value, message):
    evidence = {
        "utc": "2026-01-01T00:00:00+00:00",
        "windowStarted": 100,
        "deadline": 145,
        "capturedAt": 145.2,
        "sampleSource": "poll",
        "sampleStarted": 145.05,
        "sampleFinished": 145.1,
        "sampleExitCode": 0,
        "exitTiming": "observer_by_deadline",
        "exitObservation": {"at": 144, "code": 0},
        "pipeEof": {"stdout": None, "stderr": 144.1},
        "pipeErrors": {"stdout": None, "stderr": None},
        "afterCleanupCapturedAt": 146.5,
        "afterCleanupPipeEof": {"stdout": 146.2, "stderr": 144.1},
        "afterCleanupPipeErrors": {"stdout": None, "stderr": None},
        "cleanup": {"snapshotStartedAt": 145.3, "snapshotSeconds": 0.1, "startedAt": 146, "finishedAt": 147},
    }
    _assert_timeout_timeline(evidence, "descendant-holds-stdout")
    if value is None:
        del evidence[field]
    else:
        evidence[field] = value
    with pytest.raises(AssertionError, match=message):
        _assert_timeout_timeline(evidence, "descendant-holds-stdout")


@pytest.mark.skipif(
    os.name != "nt" or not os.environ.get("BALOOT_LAUNCHER_TRACE_DIR"), reason="Hosted Windows launcher diagnostic",
)
@pytest.mark.parametrize("case", ["launcher-running", "descendant-holds-stdout"])
def test_trace_launcher_distinguishes_timeout_states(case):
    from scripts.windows_launcher_timeout_fixture import LauncherFixtureJob

    root = Path(__file__).resolve().parents[1]
    trace_dir = Path(os.environ["BALOOT_LAUNCHER_TRACE_DIR"]) / "controlled" / case
    trace_dir.mkdir(parents=True)
    fixture_script = root / "scripts/windows_launcher_timeout_fixture.py"
    command = [sys.executable, "-I", "-B", str(fixture_script), case, str(trace_dir)]
    with LauncherFixtureJob() as job, pytest.raises(subprocess.TimeoutExpired):
        _trace_launcher(command, os.environ, trace_dir, fixture=job)

    evidence = json.loads((trace_dir / "parent.json").read_bytes())
    assert "checkpointError" not in evidence, evidence
    assert evidence["fixture"] == case and evidence["timedOut"]
    launcher_created = evidence["launcherCreated"]
    assert type(launcher_created) is int and launcher_created > 0 and "launcherIdentityError" not in evidence
    cleanup = evidence["cleanup"]
    assert not cleanup["errors"], cleanup
    assert cleanup["method"] == "fixture_job"
    assert cleanup["terminationSucceeded"] is True, cleanup
    _assert_timeout_timeline(evidence, case)
    assert cleanup["snapshotStatus"] == "completed", cleanup
    assert not cleanup["snapshotErrors"], cleanup
    assert cleanup["after"]["active"] == 0
    role_names = ("launcher",) if case == "launcher-running" else ("launcher", "descendant")
    roles = {name: json.loads((trace_dir / f"role-{name}.json").read_bytes()) for name in role_names}
    member_pids = _assert_snapshot_members(cleanup, roles, evidence["launcherPid"], launcher_created)
    if case == "launcher-running":
        assert evidence["launcherPid"] in member_pids
        assert cleanup["rootExitCode"] == 1
    else:
        assert cleanup["rootExitCode"] == 0
