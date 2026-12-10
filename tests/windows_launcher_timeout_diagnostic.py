"""Controlled timeout cases selected by the hosted Windows launcher diagnostic."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from test_local_cpu_launcher import (
    _FIXTURE_CLEANUP_SECONDS,
    _MISSING_TEMP_DEADLINE_SECONDS,
    _trace_launcher,
)


@pytest.mark.skipif(
    os.name != "nt" or not os.environ.get("BALOOT_LAUNCHER_TRACE_DIR"), reason="Hosted Windows launcher diagnostic",
)
@pytest.mark.parametrize("case", ["launcher-running", "descendant-holds-stdout"])
def test_trace_launcher_distinguishes_timeout_states(case):
    from scripts.windows_launcher_timeout_fixture import EXECUTABLE_LABELS, LauncherFixtureJob

    root = Path(__file__).resolve().parents[1]
    trace_dir = Path(os.environ["BALOOT_LAUNCHER_TRACE_DIR"]) / "controlled" / case
    trace_dir.mkdir(parents=True)
    fixture_script = root / "scripts/windows_launcher_timeout_fixture.py"
    command = [sys.executable, "-I", "-B", str(fixture_script), case, str(trace_dir)]
    with LauncherFixtureJob() as job, pytest.raises(subprocess.TimeoutExpired):
        _trace_launcher(command, os.environ, trace_dir, fixture=job)

    evidence = json.loads((trace_dir / "parent.json").read_bytes())
    start, deadline = evidence["windowStarted"], evidence["deadline"]
    assert deadline - start == pytest.approx(_MISSING_TEMP_DEADLINE_SECONDS, abs=0.000001, rel=0)
    assert evidence["fixture"] == case and evidence["timedOut"]
    assert evidence["launcherCreated"] > 0 and "launcherIdentityError" not in evidence
    assert evidence["pipeEof"]["stdout"] is None
    assert evidence["pipeErrors"] == evidence["afterCleanupPipeErrors"] == {"stdout": None, "stderr": None}
    cleanup = evidence["cleanup"]
    assert not cleanup["errors"], cleanup
    assert cleanup["method"] == "fixture_job"
    assert deadline <= cleanup["startedAt"] <= cleanup["finishedAt"]
    assert cleanup["finishedAt"] - cleanup["startedAt"] <= _FIXTURE_CLEANUP_SECONDS
    assert all(start <= eof <= cleanup["finishedAt"] for eof in evidence["afterCleanupPipeEof"].values())
    assert cleanup["startedAt"] <= evidence["afterCleanupPipeEof"]["stdout"]
    member_pids = cleanup["memberPidsBeforeStop"]
    assert member_pids == sorted(set(member_pids)) and all(pid > 0 for pid in member_pids)
    role_names = ("launcher",) if case == "launcher-running" else ("launcher", "descendant")
    roles = {name: json.loads((trace_dir / f"role-{name}.json").read_bytes()) for name in role_names}
    for name, identity in roles.items():
        assert identity["role"] == name and identity["pid"] > 0 and identity["parentPid"] > 0
        assert identity["executable"] in EXECUTABLE_LABELS

    if case == "launcher-running":
        assert evidence["exitTiming"] == "running_at_deadline" and evidence["sampleExitCode"] is None
        assert evidence["exitObservation"] is None and evidence["pipeEof"]["stderr"] is None
        assert {evidence["launcherPid"], roles["launcher"]["pid"]} <= set(member_pids)
        assert cleanup["before"] == {"total": 1, "active": 1}
        assert cleanup["after"] == {"total": 1, "active": 0}
        assert cleanup["rootExitCode"] == 1
    else:
        assert evidence["exitTiming"] == "observer_by_deadline" and evidence["sampleExitCode"] == 0
        assert start <= evidence["exitObservation"]["at"] <= deadline and evidence["exitObservation"]["code"] == 0
        assert start <= evidence["pipeEof"]["stderr"] <= deadline
        assert {roles["launcher"]["spawnedPid"], roles["descendant"]["pid"]} <= set(member_pids)
        assert cleanup["before"] == {"total": 2, "active": 1}
        assert cleanup["after"] == {"total": 2, "active": 0}
        assert cleanup["rootExitCode"] == 0
