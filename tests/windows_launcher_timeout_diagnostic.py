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

Finite receipt and phase invariant table
----------------------------------------

``RECEIPT_INVARIANT_TABLE`` below enumerates every field of every receipt and
phase file produced by the diagnostic workflow and scripts, together with its
producer, presence, type, cross-field relations, enforcing check and negative
regression test. ``test_receipt_invariant_table_covers_all_fields`` verifies
exact key-set parity between the table, validators, tests and workflow.
"""

import json
import math
import os
from datetime import datetime, timedelta
from pathlib import Path
import subprocess
import sys
from typing import NamedTuple
from unittest.mock import Mock

import pytest

from baloot_platform.filesystem import atomic_write_text
from test_local_cpu_launcher import (
    _FIXTURE_CLEANUP_SECONDS,
    _MISSING_TEMP_DEADLINE_SECONDS,
    _trace_launcher,
)

_SNAPSHOT_CLEANUP_MARGIN_SECONDS = 0.1

_PASSING_PARENT_KEYS = frozenset({
    "utc", "deadline", "windowStarted", "timedOut", "launcherPid", "launcherCreated",
    "exitObservation", "pipeEof", "pipeErrors", "capturedAt",
    "sampleSource", "sampleStarted", "sampleFinished", "sampleExitCode", "exitTiming",
})
_CONTROLLED_PARENT_KEYS = _PASSING_PARENT_KEYS | frozenset({
    "fixture", "cleanup",
    "afterCleanupPipeEof", "afterCleanupPipeErrors", "afterCleanupPipeOutputChars", "afterCleanupCapturedAt",
})
_CONTROLLED_CLEANUP_KEYS = frozenset({
    "snapshotStartedAt", "snapshotSeconds", "snapshotStatus", "snapshotErrors",
    "before", "assignedProcessesBeforeStop", "memberPidsBeforeStop", "memberIdentitiesBeforeStop",
    "startedAt", "finishedAt", "method", "errors", "terminationSucceeded", "rootExitCode", "after",
})
_ACCOUNTING_KEYS = frozenset({"total", "active", "terminated"})
_SNAPSHOT_MEMBER_KEYS = frozenset({"pid", "role", "status", "parentPid", "created", "executable"})
_ROLE_LAUNCHER_KEYS = frozenset({"role", "pid", "parentPid", "executable", "spawnedPid"})
_ROLE_DESCENDANT_KEYS = frozenset({"role", "pid", "parentPid", "executable"})


class ReceiptFieldInvariant(NamedTuple):
    file: str
    field: str
    producer: str
    presence: str
    type: str
    cross_field_relations: str
    check: str
    negative_regression: str


RECEIPT_INVARIANT_TABLE: tuple[ReceiptFieldInvariant, ...] = (
    # --- parent.json (passing) ---
    ReceiptFieldInvariant(
        "parent.json (passing)", "utc", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "str (ISO-8601 UTC, offset 0)", "None",
        "scripts/windows_launcher_trace.ps1:Assert-PassingLauncherParentTrace",
        "workflow:synthetic:Assert-PassingLauncherParentTrace(non-utc)",
    ),
    ReceiptFieldInvariant(
        "parent.json (passing)", "deadline", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "number (finite >= 0)", "deadline - windowStarted == 45 (+/- 1e-6); pipeEof.* <= deadline",
        "scripts/windows_launcher_trace.ps1:Assert-PassingLauncherParentTrace",
        "workflow:synthetic:Assert-PassingLauncherParentTrace(quoted-timestamp)",
    ),
    ReceiptFieldInvariant(
        "parent.json (passing)", "windowStarted", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "number (finite >= 0)", "windowStarted <= pipeEof.* <= sampleStarted <= sampleFinished <= capturedAt",
        "scripts/windows_launcher_trace.ps1:Assert-PassingLauncherParentTrace",
        "workflow:synthetic:Assert-PassingLauncherParentTrace(quoted-timestamp)",
    ),
    ReceiptFieldInvariant(
        "parent.json (passing)", "timedOut", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "bool (False)", "False for passing test",
        "scripts/windows_launcher_trace.ps1:Assert-PassingLauncherParentTrace",
        "workflow:synthetic:Assert-PassingLauncherParentTrace(unexpected-field)",
    ),
    ReceiptFieldInvariant(
        "parent.json (passing)", "launcherPid", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "int (1..2147483647)", "matches launcher-<launcherPid>.txt filename and shell-entry pid",
        "scripts/windows_launcher_trace.ps1:Assert-PassingLauncherParentTrace+Read-LauncherRootTrace",
        "workflow:synthetic:Test-TracePhases(root-identity)",
    ),
    ReceiptFieldInvariant(
        "parent.json (passing)", "launcherCreated", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "int64 FILETIME (> 0)", "matches launcher-<launcherPid>.txt shell-entry created; < childCreated",
        "scripts/windows_launcher_trace.ps1:Assert-PassingLauncherParentTrace+Read-LauncherRootTrace",
        "workflow:synthetic:Test-TracePhases(root-identity)",
    ),
    ReceiptFieldInvariant(
        "parent.json (passing)", "exitObservation", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required (null or {at, code|error})", "null | object (exact 2 keys)",
        "at in [windowStarted, capturedAt]; code == 0; drives exitTiming",
        "scripts/windows_launcher_trace.ps1:Assert-PassingLauncherParentTrace",
        "workflow:synthetic:Assert-PassingLauncherParentTrace(invalid-exit-observation)",
    ),
    ReceiptFieldInvariant(
        "parent.json (passing)", "pipeEof", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "object {stdout: number, stderr: number}", "each in [windowStarted, min(deadline, sampleStarted)]",
        "scripts/windows_launcher_trace.ps1:Assert-PassingLauncherParentTrace",
        "workflow:synthetic:Assert-PassingLauncherParentTrace(unexpected-field)",
    ),
    ReceiptFieldInvariant(
        "parent.json (passing)", "pipeErrors", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "object {stdout: null, stderr: null}", "both null on passing test",
        "scripts/windows_launcher_trace.ps1:Assert-PassingLauncherParentTrace",
        "workflow:synthetic:Assert-PassingLauncherParentTrace(unexpected-field)",
    ),
    ReceiptFieldInvariant(
        "parent.json (passing)", "capturedAt", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "number (finite >= 0)", "sampleFinished <= capturedAt; exitObservation.at <= capturedAt",
        "scripts/windows_launcher_trace.ps1:Assert-PassingLauncherParentTrace",
        "workflow:synthetic:Assert-PassingLauncherParentTrace(near-deadline)",
    ),
    ReceiptFieldInvariant(
        "parent.json (passing)", "sampleSource", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "str ('communicate' | 'poll')", "if 'communicate', sampleStarted == sampleFinished; drives exitTiming",
        "scripts/windows_launcher_trace.ps1:Assert-PassingLauncherParentTrace",
        "workflow:synthetic:Assert-PassingLauncherParentTrace(near-deadline)",
    ),
    ReceiptFieldInvariant(
        "parent.json (passing)", "sampleStarted", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "number (finite >= 0)", "windowStarted <= pipeEof.* <= sampleStarted <= sampleFinished",
        "scripts/windows_launcher_trace.ps1:Assert-PassingLauncherParentTrace",
        "workflow:synthetic:Assert-PassingLauncherParentTrace(near-deadline)",
    ),
    ReceiptFieldInvariant(
        "parent.json (passing)", "sampleFinished", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "number (finite >= 0)", "sampleStarted <= sampleFinished <= capturedAt; drives exitTiming",
        "scripts/windows_launcher_trace.ps1:Assert-PassingLauncherParentTrace",
        "workflow:synthetic:Assert-PassingLauncherParentTrace(near-deadline)",
    ),
    ReceiptFieldInvariant(
        "parent.json (passing)", "sampleExitCode", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "int (0)", "0 on passing test",
        "scripts/windows_launcher_trace.ps1:Assert-PassingLauncherParentTrace",
        "workflow:synthetic:Assert-PassingLauncherParentTrace(unexpected-field)",
    ),
    ReceiptFieldInvariant(
        "parent.json (passing)", "exitTiming", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "str ('observer_by_deadline' | 'communicate_by_deadline' | 'poll_by_deadline')",
        "must equal derived by-deadline timing from exitObservation and sample*",
        "scripts/windows_launcher_trace.ps1:Assert-PassingLauncherParentTrace",
        "workflow:synthetic:Assert-PassingLauncherParentTrace(near-deadline)",
    ),
    # --- parent.json (controlled-timeout) ---
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout)", "utc", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "str (ISO-8601 UTC, offset 0)", "None",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_timeout_timeline",
        "test_controlled_timeout_receipt_rejects_invalid_fields",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout)", "deadline", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "number (finite >= 0)", "deadline - windowStarted == 45 (+/- 1e-6); deadline <= sampleStarted",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_timeout_timeline",
        "test_timeout_timeline_rejects_conflicting_capture",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout)", "windowStarted", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "number (finite >= 0)", "windowStarted <= exitObservation.at / pipeEof.* / afterCleanupPipeEof.*",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_timeout_timeline",
        "test_timeout_timeline_rejects_conflicting_capture",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout)", "timedOut", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "bool (True)", "True for controlled timeout",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_controlled_timeout_receipt",
        "test_controlled_timeout_receipt_rejects_invalid_fields",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout)", "launcherPid", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "int (1..2147483647)", "equals role-launcher.pid; in memberPidsBeforeStop for launcher-running",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_controlled_timeout_receipt",
        "test_controlled_timeout_receipt_rejects_invalid_fields",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout)", "launcherCreated", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "int64 FILETIME (> 0)", "equals launcher snapshot created; < descendant snapshot created",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_controlled_timeout_receipt+_assert_snapshot_members",
        "test_controlled_timeout_receipt_rejects_invalid_fields",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout)", "fixture", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "str ('launcher-running' | 'descendant-holds-stdout')", "equals case name",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_controlled_timeout_receipt",
        "test_controlled_timeout_receipt_rejects_invalid_fields",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout)", "cleanup", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "object (exact _CONTROLLED_CLEANUP_KEYS)", "timestamps ordered after capturedAt; member rows match roles",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_controlled_timeout_receipt",
        "test_controlled_timeout_receipt_rejects_invalid_fields",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout)", "exitObservation", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "null (launcher-running) | {at: number, code: 0} (descendant-holds-stdout)",
        "at in [windowStarted, min(deadline, capturedAt)]",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_timeout_timeline",
        "test_timeout_timeline_rejects_conflicting_capture",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout)", "pipeEof", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "object {stdout: null, stderr: null|number}",
        "stderr null for launcher-running; stderr in [windowStarted, min(deadline, capturedAt)] and == afterCleanupPipeEof.stderr for descendant-holds-stdout",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_timeout_pipe_eofs",
        "test_running_launcher_rejects_early_stderr_eof",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout)", "pipeErrors", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "object {stdout: null, stderr: null}", "equals afterCleanupPipeErrors",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_timeout_timeline",
        "test_controlled_timeout_receipt_rejects_invalid_fields",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout)", "capturedAt", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "number (finite >= 0)", "sampleFinished <= capturedAt <= cleanup.snapshotStartedAt",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_timeout_timeline",
        "test_timeout_timeline_rejects_conflicting_capture",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout)", "sampleSource", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "str ('poll')", "no sampleError key",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_timeout_timeline",
        "test_controlled_timeout_receipt_rejects_invalid_fields",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout)", "sampleStarted", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "number (finite >= 0)", "deadline <= sampleStarted <= sampleFinished <= capturedAt",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_timeout_timeline",
        "test_timeout_timeline_rejects_conflicting_capture",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout)", "sampleFinished", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "number (finite >= 0)", "deadline <= sampleStarted <= sampleFinished <= capturedAt",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_timeout_timeline",
        "test_timeout_timeline_rejects_conflicting_capture",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout)", "sampleExitCode", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "null (launcher-running) | int 0 (descendant-holds-stdout)", "paired with exitTiming and exitObservation",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_timeout_timeline",
        "test_controlled_timeout_receipt_rejects_invalid_fields",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout)", "exitTiming", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "str ('running_at_deadline' | 'observer_by_deadline')", "paired with case and exitObservation",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_timeout_timeline",
        "test_controlled_timeout_receipt_rejects_invalid_fields",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout)", "afterCleanupPipeEof", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "object {stdout: number, stderr: number}",
        "each in [windowStarted, afterCleanupCapturedAt]; stdout in [cleanup.startedAt, cleanup.finishedAt]; paired with afterCleanupPipeOutputChars",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_timeout_pipe_eofs",
        "test_running_launcher_requires_stderr_eof",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout)", "afterCleanupPipeErrors", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "object {stdout: null, stderr: null}", "both null",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_timeout_timeline",
        "test_controlled_timeout_receipt_rejects_invalid_fields",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout)", "afterCleanupPipeOutputChars", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "object {stdout: int|null, stderr: int|null}",
        "for each stream: non-None EOF <=> nonnegative int count; None EOF <=> None count",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_timeout_pipe_eofs",
        "test_timeout_pipe_eofs_reject_unpaired_output_counts",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout)", "afterCleanupCapturedAt", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "number (finite >= 0)", "cleanup.startedAt <= afterCleanupCapturedAt <= cleanup.finishedAt; >= afterCleanupPipeEof.*",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_timeout_timeline",
        "test_timeout_timeline_rejects_conflicting_capture",
    ),
    # --- parent.json (controlled-timeout.cleanup) ---
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout.cleanup)", "snapshotStartedAt", "scripts/windows_launcher_timeout_fixture.py:LauncherFixtureJob.snapshot",
        "required", "number (finite >= 0)", "capturedAt <= snapshotStartedAt <= snapshotStartedAt + snapshotSeconds <= startedAt",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_timeout_timeline",
        "test_controlled_timeout_receipt_rejects_invalid_fields",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout.cleanup)", "snapshotSeconds", "scripts/windows_launcher_timeout_fixture.py:LauncherFixtureJob.snapshot",
        "required", "number (finite >= 0)", "< SNAPSHOT_BUDGET_SECONDS; snapshotStartedAt + snapshotSeconds <= startedAt",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_timeout_timeline",
        "test_controlled_timeout_receipt_rejects_invalid_fields",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout.cleanup)", "snapshotStatus", "scripts/windows_launcher_timeout_fixture.py:LauncherFixtureJob.snapshot",
        "required", "str ('completed')", "must be 'completed' with no snapshotError",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_controlled_timeout_receipt",
        "test_controlled_timeout_receipt_rejects_invalid_fields",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout.cleanup)", "snapshotErrors", "scripts/windows_launcher_timeout_fixture.py:LauncherFixtureJob.snapshot",
        "required", "list[str] ([])", "empty on valid controlled receipt",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_controlled_timeout_receipt",
        "test_controlled_timeout_receipt_rejects_invalid_fields",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout.cleanup)", "before", "scripts/windows_launcher_timeout_fixture.py:LauncherFixtureJob._counts",
        "required", "object {total: int, active: int, terminated: int}",
        "all >= 0; total >= 1; active <= total; terminated <= total; before.total <= after.total; before.terminated <= after.terminated",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_job_accounting",
        "test_controlled_timeout_receipt_rejects_invalid_fields",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout.cleanup)", "assignedProcessesBeforeStop", "scripts/windows_launcher_timeout_fixture.py:LauncherFixtureJob._snapshot",
        "required", "int (>= 1)", "equals len(memberPidsBeforeStop)",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_snapshot_members",
        "test_snapshot_members_reject_partial_resolution",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout.cleanup)", "memberPidsBeforeStop", "scripts/windows_launcher_timeout_fixture.py:LauncherFixtureJob._snapshot",
        "required", "list[int] (sorted, unique, > 0)", "equals [row.pid for row in memberIdentitiesBeforeStop]; contains launcherPid (launcher-running) or descendant.pid (descendant-holds-stdout)",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_snapshot_members",
        "test_snapshot_members_reject_conflicting_descendant_pids",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout.cleanup)", "memberIdentitiesBeforeStop", "scripts/windows_launcher_timeout_fixture.py:LauncherFixtureJob._snapshot+label_member_roles",
        "required", "list[object] (exact _SNAPSHOT_MEMBER_KEYS)",
        "status == 'resolved'; role matches roles; launcher created == launcherCreated; descendant created > launcherCreated",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_snapshot_members",
        "test_snapshot_members_reject_conflicting_receipt_identities",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout.cleanup)", "startedAt", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "number (finite >= 0)", "snapshotStartedAt + snapshotSeconds <= startedAt <= afterCleanupCapturedAt <= finishedAt",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_timeout_timeline",
        "test_timeout_timeline_rejects_conflicting_capture",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout.cleanup)", "finishedAt", "tests/test_local_cpu_launcher.py:_trace_launcher",
        "required", "number (finite >= 0)", "afterCleanupCapturedAt <= finishedAt; finishedAt - startedAt <= _FIXTURE_CLEANUP_SECONDS",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_timeout_timeline",
        "test_timeout_timeline_rejects_conflicting_capture",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout.cleanup)", "method", "scripts/windows_launcher_timeout_fixture.py:LauncherFixtureJob.stop",
        "required", "str ('fixture_job')", "equals 'fixture_job'",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_controlled_timeout_receipt",
        "test_controlled_timeout_receipt_rejects_invalid_fields",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout.cleanup)", "errors", "scripts/windows_launcher_timeout_fixture.py:LauncherFixtureJob.stop",
        "required", "list[str] ([])", "empty on valid controlled receipt",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_controlled_timeout_receipt",
        "test_controlled_timeout_receipt_rejects_invalid_fields",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout.cleanup)", "terminationSucceeded", "scripts/windows_launcher_timeout_fixture.py:LauncherFixtureJob.stop",
        "required", "bool (True)", "True on valid controlled receipt",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_controlled_timeout_receipt",
        "test_controlled_timeout_receipt_rejects_invalid_fields",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout.cleanup)", "rootExitCode", "scripts/windows_launcher_timeout_fixture.py:LauncherFixtureJob.stop",
        "required", "int (1 for launcher-running, 0 for descendant-holds-stdout)", "paired with case",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_controlled_timeout_receipt",
        "test_controlled_timeout_receipt_rejects_invalid_fields",
    ),
    ReceiptFieldInvariant(
        "parent.json (controlled-timeout.cleanup)", "after", "scripts/windows_launcher_timeout_fixture.py:LauncherFixtureJob.stop",
        "required", "object {total: int, active: 0, terminated: int}",
        "active == 0; total >= before.total; terminated >= before.terminated; terminated <= total",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_job_accounting",
        "test_controlled_timeout_receipt_rejects_invalid_fields",
    ),
    # --- parent.json (controlled-timeout.cleanup.memberIdentitiesBeforeStop[*]) ---
    ReceiptFieldInvariant(
        "memberIdentitiesBeforeStop[*]", "pid", "scripts/windows_launcher_timeout_fixture.py:read_identity",
        "required", "int (> 0)", "matches memberPidsBeforeStop[i]",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_snapshot_members",
        "test_snapshot_members_reject_conflicting_descendant_pids",
    ),
    ReceiptFieldInvariant(
        "memberIdentitiesBeforeStop[*]", "role", "scripts/windows_launcher_timeout_fixture.py:label_member_roles",
        "required", "str ('launcher' | 'descendant' | 'unexpected')", "matches role_by_pid.get(pid, 'unexpected')",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_snapshot_members",
        "test_snapshot_members_reject_conflicting_descendant_pids",
    ),
    ReceiptFieldInvariant(
        "memberIdentitiesBeforeStop[*]", "status", "scripts/windows_launcher_timeout_fixture.py:read_identity",
        "required", "str ('resolved')", "must be 'resolved' on valid controlled receipt",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_snapshot_members",
        "test_snapshot_members_reject_partial_resolution",
    ),
    ReceiptFieldInvariant(
        "memberIdentitiesBeforeStop[*]", "parentPid", "scripts/windows_launcher_timeout_fixture.py:read_identity",
        "required", "int (>= 0)", "matches roles[role].parentPid when role in roles",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_snapshot_members",
        "test_snapshot_members_reject_conflicting_receipt_identities",
    ),
    ReceiptFieldInvariant(
        "memberIdentitiesBeforeStop[*]", "created", "scripts/windows_launcher_timeout_fixture.py:read_identity",
        "required", "int64 FILETIME (> 0)",
        "equals launcherCreated for role=='launcher'; strictly > launcherCreated for role=='descendant'",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_snapshot_members",
        "test_snapshot_members_reject_conflicting_receipt_identities",
    ),
    ReceiptFieldInvariant(
        "memberIdentitiesBeforeStop[*]", "executable", "scripts/windows_launcher_timeout_fixture.py:read_identity",
        "required", "str in EXECUTABLE_LABELS", "matches roles[role].executable when role in roles",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_snapshot_members",
        "test_snapshot_members_reject_conflicting_receipt_identities",
    ),
    # --- role-launcher.json & role-descendant.json ---
    ReceiptFieldInvariant(
        "role-launcher.json", "role", "scripts/windows_launcher_timeout_fixture.py:_record_role",
        "required", "str ('launcher')", "matches filename role-launcher.json",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_snapshot_members",
        "test_controlled_timeout_receipt_rejects_invalid_fields",
    ),
    ReceiptFieldInvariant(
        "role-launcher.json", "pid", "scripts/windows_launcher_timeout_fixture.py:_record_role",
        "required", "int (> 0)", "equals parent.launcherPid; equals role-descendant.parentPid",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_snapshot_members",
        "test_snapshot_members_reject_conflicting_receipt_identities",
    ),
    ReceiptFieldInvariant(
        "role-launcher.json", "parentPid", "scripts/windows_launcher_timeout_fixture.py:_record_role",
        "required", "int (> 0)", "matches launcher snapshot row parentPid",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_snapshot_members",
        "test_controlled_timeout_receipt_rejects_invalid_fields",
    ),
    ReceiptFieldInvariant(
        "role-launcher.json", "executable", "scripts/windows_launcher_timeout_fixture.py:_record_role",
        "required", "str in EXECUTABLE_LABELS", "matches launcher snapshot row executable",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_snapshot_members",
        "test_snapshot_members_reject_conflicting_receipt_identities",
    ),
    ReceiptFieldInvariant(
        "role-launcher.json", "spawnedPid", "scripts/windows_launcher_timeout_fixture.py:_record_role",
        "present iff case == 'descendant-holds-stdout'", "int (> 0)", "equals role-descendant.pid; in memberPidsBeforeStop",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_snapshot_members",
        "test_snapshot_members_reject_conflicting_descendant_pids",
    ),
    ReceiptFieldInvariant(
        "role-descendant.json", "role", "scripts/windows_launcher_timeout_fixture.py:_record_role",
        "present iff case == 'descendant-holds-stdout'", "str ('descendant')", "matches filename role-descendant.json",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_snapshot_members",
        "test_controlled_timeout_receipt_rejects_invalid_fields",
    ),
    ReceiptFieldInvariant(
        "role-descendant.json", "pid", "scripts/windows_launcher_timeout_fixture.py:_record_role",
        "present iff case == 'descendant-holds-stdout'", "int (> 0)", "equals role-launcher.spawnedPid; != role-launcher.pid; in memberPidsBeforeStop",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_snapshot_members",
        "test_snapshot_members_reject_conflicting_descendant_pids",
    ),
    ReceiptFieldInvariant(
        "role-descendant.json", "parentPid", "scripts/windows_launcher_timeout_fixture.py:_record_role",
        "present iff case == 'descendant-holds-stdout'", "int (> 0)", "equals role-launcher.pid; matches descendant snapshot row parentPid",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_snapshot_members",
        "test_snapshot_members_reject_conflicting_descendant_pids",
    ),
    ReceiptFieldInvariant(
        "role-descendant.json", "executable", "scripts/windows_launcher_timeout_fixture.py:_record_role",
        "present iff case == 'descendant-holds-stdout'", "str in EXECUTABLE_LABELS", "matches descendant snapshot row executable",
        "tests/windows_launcher_timeout_diagnostic.py:_assert_snapshot_members",
        "test_snapshot_members_reject_conflicting_receipt_identities",
    ),
    # --- launcher-<pid>.txt (root & fallback), child-<pid>.txt, errors, cleanup.jsonl, source.json, runner.json ---
    ReceiptFieldInvariant(
        "launcher-<pid>.txt (root)", "timestamp + phase sequence", "scripts/run_local_capped.ps1:Write-LauncherPhase",
        "required on traced run", "UTC ISO-8601 + strict 32-phase sequence (or ordered prefix on timeout)",
        "shell-entry pid/created == parent; child-started pid != root & created > rootCreated; child-exit-return forbids cleanup finding child alive (State != 'already_exited')",
        "scripts/windows_launcher_trace.ps1:Read-LauncherRootTrace+Assert-StoppedLauncherTrace",
        "workflow:synthetic:Assert-StoppedLauncherTrace(child-exit-return-alive)",
    ),
    ReceiptFieldInvariant(
        "launcher-<pid>.txt (fallback)", "timestamp + phase sequence", "scripts/run_local_capped.ps1:Write-LauncherPhase",
        "present iff child branch != 'inherited'", "UTC ISO-8601 + strict 12-phase sequence (or prefix on fallback-pending)",
        "target == childPid; pid != root/child; created > childCreated; fallback-completed forbids cleanup finding fallback alive (State != 'already_exited')",
        "scripts/windows_launcher_trace.ps1:Get-FallbackTracePatterns+Assert-StoppedLauncherTrace",
        "workflow:synthetic:Assert-StoppedLauncherTrace(fallback-completed-alive)",
    ),
    ReceiptFieldInvariant(
        "child-<pid>.txt", "timestamp + phase sequence", "src/baloot_platform/config.py:_enforce_local_cpu_ceiling",
        "required once child starts", "UTC ISO-8601 + inherited / fallback-completed / fallback-pending",
        "filename pid == child-started pid; fallback-pending forbidden when launcher recorded child-exit code=0",
        "scripts/windows_launcher_trace.ps1:Get-ChildTraceBranch+Assert-StoppedLauncherTrace",
        "workflow:synthetic:Assert-StoppedLauncherTrace(child-branch)",
    ),
    ReceiptFieldInvariant(
        "windows-launcher-trace-errors.txt", "trace write error lines", "scripts/run_local_capped.ps1 + src/baloot_platform/config.py",
        "must be absent on valid trace", "text lines", "presence fails passing verification and stopped cleanup verification",
        "scripts/windows_launcher_trace.ps1:Assert-StoppedLauncherTrace + workflow:Verify trace evidence",
        "workflow:synthetic:Assert-StoppedLauncherTrace(trace-errors)",
    ),
    ReceiptFieldInvariant(
        "cleanup.jsonl", "pid, state", "tests/test_local_cpu_launcher.py:_clean_traced_descendants",
        "written on real-launcher timeout cleanup", "JSONL {pid: int, state: str}",
        "per-descendant State ('already_exited'|'exited_during_cleanup'|'exited_after_stop_request') cross-checked against child-exit-return and fallback-attach-completed",
        "scripts/windows_launcher_trace.ps1:Assert-StoppedLauncherTrace",
        "workflow:synthetic:Assert-StoppedLauncherTrace(child-exit-return-alive)",
    ),
    ReceiptFieldInvariant(
        "parent.json (real-timeout.cleanup)", "root, rootStopRequested, descendants, descendantCheckExitCode, launcherHandleRetained, coverage, errors",
        "tests/test_local_cpu_launcher.py:_stop_traced_launcher+_clean_traced_descendants",
        "written on real-launcher failure", "object (cleanup status + errors list)",
        "descendants == 'snapshot_verified' iff helper exit code == 0 and Assert-StoppedLauncherTrace passed",
        "tests/test_local_cpu_launcher.py:_clean_traced_descendants + scripts/windows_launcher_trace.ps1:Assert-StoppedLauncherTrace",
        "workflow:synthetic:Assert-StoppedLauncherTrace(child-exit-return-alive)",
    ),
    ReceiptFieldInvariant(
        "source.json", "head, tree, parent, ref, event, run, attempt", ".github/workflows/windows-launcher-timeout-diagnostic.yml:Record checkout and run",
        "required", "object of strings (head/tree/parent 40-hex SHAs)", "head == GITHUB_SHA; single parent commit",
        ".github/workflows/windows-launcher-timeout-diagnostic.yml:Record checkout and run",
        "workflow:Record checkout and run (fail-closed throw on mismatch)",
    ),
    ReceiptFieldInvariant(
        "runner.json", "image, imageVersion, python, volumes, missing", ".github/workflows/windows-launcher-timeout-diagnostic.yml:Record runner and volume facts",
        "required", "object {image, imageVersion, python, volumes: {C, D}, missing: list[str]}", "missing must be empty (step throws otherwise)",
        ".github/workflows/windows-launcher-timeout-diagnostic.yml:Record runner and volume facts",
        "workflow:Record runner and volume facts (fail-closed throw on missing)",
    ),
)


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


def _assert_job_accounting(before, after):
    for label, counts in (("before", before), ("after", after)):
        assert isinstance(counts, dict) and set(counts) == _ACCOUNTING_KEYS, f"Invalid {label} accounting keys: {counts}"
        for key in _ACCOUNTING_KEYS:
            value = counts[key]
            assert type(value) is int and value >= 0, f"Invalid {label}.{key}: {counts}"
        assert counts["active"] <= counts["total"], f"Active exceeds total in {label}: {counts}"
        assert counts["terminated"] <= counts["total"], f"Terminated exceeds total in {label}: {counts}"
    assert before["total"] >= 1, f"Expected at least one assigned process in before accounting: {before}"
    assert after["active"] == 0, f"Expected zero active processes after cleanup: {after}"
    assert after["total"] >= before["total"], f"Accounting total regressed: before={before}, after={after}"
    assert after["terminated"] >= before["terminated"], f"Accounting terminated regressed: before={before}, after={after}"


def _assert_snapshot_members(snapshot, roles, launcher_pid, launcher_created):
    from scripts.windows_launcher_timeout_fixture import EXECUTABLE_LABELS

    member_pids = snapshot["memberPidsBeforeStop"]
    assert isinstance(member_pids, list) and all(type(pid) is int and pid > 0 for pid in member_pids)
    assert member_pids == sorted(set(member_pids))
    rows = snapshot["memberIdentitiesBeforeStop"]
    assert isinstance(rows, list) and [row["pid"] for row in rows] == member_pids
    assigned = snapshot["assignedProcessesBeforeStop"]
    assert type(assigned) is int and len(member_pids) == assigned and assigned >= 1
    has_descendant = "descendant" in roles
    expected_launcher_keys = _ROLE_LAUNCHER_KEYS if has_descendant else (_ROLE_LAUNCHER_KEYS - {"spawnedPid"})
    assert set(roles["launcher"]) == expected_launcher_keys, f"Unexpected launcher role fields: {roles['launcher']}"
    if has_descendant:
        assert set(roles["descendant"]) == _ROLE_DESCENDANT_KEYS, f"Unexpected descendant role fields: {roles['descendant']}"
    for name, identity in roles.items():
        assert identity["role"] == name
        assert type(identity["pid"]) is int and identity["pid"] > 0
        assert type(identity["parentPid"]) is int and identity["parentPid"] > 0
        assert identity["executable"] in EXECUTABLE_LABELS
    assert roles["launcher"]["pid"] == launcher_pid, "Launcher role PID does not match the parent receipt"
    if has_descendant:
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
        assert set(row) == _SNAPSHOT_MEMBER_KEYS, row
        assert type(row["parentPid"]) is int and row["parentPid"] >= 0, row
        assert type(row["created"]) is int and row["created"] > 0, row
        assert row["executable"] in EXECUTABLE_LABELS, row
        if role in roles:
            assert row["parentPid"] == roles[role]["parentPid"], row
            assert row["executable"] == roles[role]["executable"], f"Conflicting executable labels: {row}"
        if role == "launcher":
            assert row["created"] == launcher_created, f"Conflicting launcher creation times: {row}"
        elif role == "descendant":
            assert row["created"] > launcher_created, f"Descendant creation time must be after launcher: {row}"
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


@pytest.mark.parametrize(("launcher_pid", "launcher_created", "descendant_created", "executable", "message"), [
    pytest.param(100, 123, 124, "python.exe", "Launcher role PID does not match", id="launcher-pid"),
    pytest.param(200, 124, 125, "python.exe", "Conflicting launcher creation times", id="launcher-creation-time"),
    pytest.param(200, 123, 122, "python.exe", "Descendant creation time must be after launcher", id="descendant-created-before-launcher"),
    pytest.param(200, 123, 123, "python.exe", "Descendant creation time must be after launcher", id="descendant-created-equal-launcher"),
    pytest.param(200, 123, 124, "other", "Conflicting executable labels", id="executable-label"),
])
def test_snapshot_members_reject_conflicting_receipt_identities(
    launcher_pid, launcher_created, descendant_created, executable, message,
):
    snapshot = {
        "assignedProcessesBeforeStop": 2,
        "memberPidsBeforeStop": [200, 201],
        "memberIdentitiesBeforeStop": [
            {"pid": 200, "role": "launcher", "status": "resolved", "parentPid": 99,
             "created": 123, "executable": "python.exe"},
            {"pid": 201, "role": "descendant", "status": "resolved", "parentPid": 200,
             "created": descendant_created, "executable": executable},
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
    output_chars = evidence.get("afterCleanupPipeOutputChars")
    cleanup = evidence["cleanup"]
    assert set(before) == {"stdout", "stderr"} and after.keys() <= before.keys()
    assert isinstance(output_chars, dict) and set(output_chars) == {"stdout", "stderr"}, (
        "Missing or unexpected pipe output count"
    )
    for stream in ("stdout", "stderr"):
        eof = after.get(stream)
        count = output_chars[stream]
        if eof is None:
            assert count is None, f"Unexpected {stream} output count without EOF"
        else:
            assert type(count) is int and count >= 0, f"Missing or invalid {stream} output count for EOF"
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

    assert isinstance(evidence.get("utc"), str)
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
        assert isinstance(exit_observation, dict) and set(exit_observation) == {"at", "code"}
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


def _assert_controlled_timeout_receipt(evidence, roles, case):
    assert case in ("launcher-running", "descendant-holds-stdout")
    assert set(evidence) == _CONTROLLED_PARENT_KEYS, f"Unexpected parent receipt fields: {set(evidence) ^ _CONTROLLED_PARENT_KEYS}"
    assert evidence["fixture"] == case, evidence
    assert evidence["timedOut"] is True, evidence
    launcher_pid = evidence["launcherPid"]
    assert type(launcher_pid) is int and 0 < launcher_pid <= 2**31 - 1, evidence
    launcher_created = evidence["launcherCreated"]
    assert type(launcher_created) is int and launcher_created > 0, evidence
    _assert_timeout_timeline(evidence, case)

    cleanup = evidence["cleanup"]
    assert set(cleanup) == _CONTROLLED_CLEANUP_KEYS, f"Unexpected cleanup fields: {set(cleanup) ^ _CONTROLLED_CLEANUP_KEYS}"
    assert cleanup["errors"] == [], cleanup
    assert cleanup["method"] == "fixture_job", cleanup
    assert cleanup["terminationSucceeded"] is True, cleanup
    assert cleanup["snapshotStatus"] == "completed", cleanup
    assert cleanup["snapshotErrors"] == [], cleanup
    _assert_job_accounting(cleanup["before"], cleanup["after"])

    expected_roles = {"launcher"} if case == "launcher-running" else {"launcher", "descendant"}
    assert set(roles) == expected_roles, roles
    member_pids = _assert_snapshot_members(cleanup, roles, launcher_pid, launcher_created)
    if case == "launcher-running":
        assert launcher_pid in member_pids, "Running launcher PID missing from job snapshot"
        assert type(cleanup["rootExitCode"]) is int and cleanup["rootExitCode"] == 1, cleanup
    else:
        assert type(cleanup["rootExitCode"]) is int and cleanup["rootExitCode"] == 0, cleanup


@pytest.fixture
def running_launcher_eof_receipt():
    return {
        "windowStarted": 100,
        "deadline": 145,
        "capturedAt": 145.1,
        "cleanup": {"startedAt": 146, "finishedAt": 147},
        "pipeEof": {"stdout": None, "stderr": None},
        "afterCleanupPipeEof": {"stdout": 146.2, "stderr": 146.1},
        "afterCleanupPipeOutputChars": {"stdout": 0, "stderr": 0},
    }


def test_running_launcher_requires_stderr_eof(running_launcher_eof_receipt):
    _assert_timeout_pipe_eofs(running_launcher_eof_receipt, "launcher-running")
    del running_launcher_eof_receipt["afterCleanupPipeEof"]["stderr"]
    running_launcher_eof_receipt["afterCleanupPipeOutputChars"]["stderr"] = None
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


@pytest.mark.parametrize(("mutate", "message"), [
    pytest.param(lambda r: r.pop("afterCleanupPipeOutputChars"), "Missing or unexpected pipe output count", id="missing-output-counts"),
    pytest.param(lambda r: r["afterCleanupPipeOutputChars"].__setitem__("stdout", None), "Missing or invalid stdout output count for EOF", id="stdout-eof-without-count"),
    pytest.param(lambda r: r["afterCleanupPipeOutputChars"].__setitem__("stderr", None), "Missing or invalid stderr output count for EOF", id="stderr-eof-without-count"),
    pytest.param(lambda r: r["afterCleanupPipeOutputChars"].__setitem__("stdout", True), "Missing or invalid stdout output count for EOF", id="bool-output-count"),
    pytest.param(lambda r: r["afterCleanupPipeOutputChars"].__setitem__("stdout", -1), "Missing or invalid stdout output count for EOF", id="negative-output-count"),
    pytest.param(lambda r: r["afterCleanupPipeEof"].__setitem__("stderr", None), "Unexpected stderr output count without EOF", id="count-without-eof"),
])
def test_timeout_pipe_eofs_reject_unpaired_output_counts(running_launcher_eof_receipt, mutate, message):
    _assert_timeout_pipe_eofs(running_launcher_eof_receipt, "launcher-running")
    mutate(running_launcher_eof_receipt)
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
        "afterCleanupPipeOutputChars": {"stdout": 0, "stderr": 0},
        "cleanup": {"snapshotStartedAt": 145.3, "snapshotSeconds": 0.1, "startedAt": 146, "finishedAt": 147},
    }
    _assert_timeout_timeline(evidence, "descendant-holds-stdout")
    if value is None:
        del evidence[field]
    else:
        evidence[field] = value
    with pytest.raises(AssertionError, match=message):
        _assert_timeout_timeline(evidence, "descendant-holds-stdout")


def _sample_controlled_receipt(case="descendant-holds-stdout"):
    if case == "launcher-running":
        evidence = {
            "utc": "2026-01-01T00:00:00+00:00",
            "windowStarted": 100,
            "deadline": 145,
            "capturedAt": 145.2,
            "timedOut": True,
            "launcherPid": 200,
            "launcherCreated": 123,
            "fixture": "launcher-running",
            "sampleSource": "poll",
            "sampleStarted": 145.05,
            "sampleFinished": 145.1,
            "sampleExitCode": None,
            "exitTiming": "running_at_deadline",
            "exitObservation": None,
            "pipeEof": {"stdout": None, "stderr": None},
            "pipeErrors": {"stdout": None, "stderr": None},
            "afterCleanupCapturedAt": 146.5,
            "afterCleanupPipeEof": {"stdout": 146.2, "stderr": 146.1},
            "afterCleanupPipeErrors": {"stdout": None, "stderr": None},
            "afterCleanupPipeOutputChars": {"stdout": 0, "stderr": 0},
            "cleanup": {
                "snapshotStartedAt": 145.3,
                "snapshotSeconds": 0.1,
                "snapshotStatus": "completed",
                "snapshotErrors": [],
                "before": {"total": 1, "active": 1, "terminated": 0},
                "assignedProcessesBeforeStop": 1,
                "memberPidsBeforeStop": [200],
                "memberIdentitiesBeforeStop": [
                    {"pid": 200, "role": "launcher", "status": "resolved", "parentPid": 99,
                     "created": 123, "executable": "python.exe"},
                ],
                "startedAt": 146,
                "finishedAt": 147,
                "method": "fixture_job",
                "errors": [],
                "terminationSucceeded": True,
                "rootExitCode": 1,
                "after": {"total": 1, "active": 0, "terminated": 1},
            },
        }
        roles = {"launcher": {"role": "launcher", "pid": 200, "parentPid": 99, "executable": "python.exe"}}
        return evidence, roles

    evidence = {
        "utc": "2026-01-01T00:00:00+00:00",
        "windowStarted": 100,
        "deadline": 145,
        "capturedAt": 145.2,
        "timedOut": True,
        "launcherPid": 200,
        "launcherCreated": 123,
        "fixture": "descendant-holds-stdout",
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
        "afterCleanupPipeOutputChars": {"stdout": 0, "stderr": 0},
        "cleanup": {
            "snapshotStartedAt": 145.3,
            "snapshotSeconds": 0.1,
            "snapshotStatus": "completed",
            "snapshotErrors": [],
            "before": {"total": 2, "active": 1, "terminated": 0},
            "assignedProcessesBeforeStop": 1,
            "memberPidsBeforeStop": [201],
            "memberIdentitiesBeforeStop": [
                {"pid": 201, "role": "descendant", "status": "resolved", "parentPid": 200,
                 "created": 124, "executable": "python.exe"},
            ],
            "startedAt": 146,
            "finishedAt": 147,
            "method": "fixture_job",
            "errors": [],
            "terminationSucceeded": True,
            "rootExitCode": 0,
            "after": {"total": 2, "active": 0, "terminated": 1},
        },
    }
    roles = {
        "launcher": {"role": "launcher", "pid": 200, "parentPid": 99, "executable": "python.exe", "spawnedPid": 201},
        "descendant": {"role": "descendant", "pid": 201, "parentPid": 200, "executable": "python.exe"},
    }
    return evidence, roles


@pytest.mark.parametrize(("case", "mutate", "message"), [
    pytest.param("descendant-holds-stdout", lambda e, _r: e.__setitem__("checkpointError", "OSError"), "Unexpected parent receipt fields", id="unexpected-top-level-field"),
    pytest.param("descendant-holds-stdout", lambda e, _r: e.__setitem__("utc", "2026-01-01T00:00:00+03:00"), "Expected a UTC receipt timestamp", id="non-utc-timestamp"),
    pytest.param("descendant-holds-stdout", lambda e, _r: e.__setitem__("timedOut", False), "timedOut", id="not-timed-out"),
    pytest.param("descendant-holds-stdout", lambda e, _r: e.__setitem__("launcherCreated", 0), "launcherCreated", id="invalid-launcher-created"),
    pytest.param("descendant-holds-stdout", lambda e, _r: e["cleanup"].__setitem__("snapshotError", "OSError"), "Unexpected cleanup fields", id="unexpected-cleanup-field"),
    pytest.param("descendant-holds-stdout", lambda e, _r: e["cleanup"]["after"].__setitem__("active", 1), "Expected zero active processes after cleanup", id="nonzero-after-active"),
    pytest.param("descendant-holds-stdout", lambda e, _r: e["cleanup"]["after"].__setitem__("total", 1), "Accounting total regressed", id="decreasing-accounting-total"),
    pytest.param("descendant-holds-stdout", lambda e, _r: e["cleanup"].__setitem__("rootExitCode", 1), "rootExitCode", id="wrong-root-exit-code"),
    pytest.param("launcher-running", lambda _e, r: r["launcher"].__setitem__("spawnedPid", 201), "Unexpected launcher role fields", id="unexpected-role-field"),
    pytest.param("launcher-running", lambda e, _r: e["cleanup"].update(
        memberPidsBeforeStop=[202],
        memberIdentitiesBeforeStop=[{"pid": 202, "role": "unexpected", "status": "resolved", "parentPid": 200, "created": 124, "executable": "python.exe"}],
    ), "Running launcher PID missing from job snapshot", id="missing-launcher-member"),
])
def test_controlled_timeout_receipt_rejects_invalid_fields(case, mutate, message):
    evidence, roles = _sample_controlled_receipt(case)
    _assert_controlled_timeout_receipt(evidence, roles, case)
    mutate(evidence, roles)
    with pytest.raises(AssertionError, match=message):
        _assert_controlled_timeout_receipt(evidence, roles, case)


def test_receipt_invariant_table_covers_all_fields():
    by_file = {}
    for entry in RECEIPT_INVARIANT_TABLE:
        assert all(isinstance(part, str) and part.strip() for part in entry), entry
        by_file.setdefault(entry.file, set()).add(entry.field)

    assert by_file["parent.json (passing)"] == _PASSING_PARENT_KEYS
    assert by_file["parent.json (controlled-timeout)"] == _CONTROLLED_PARENT_KEYS
    assert by_file["parent.json (controlled-timeout.cleanup)"] == _CONTROLLED_CLEANUP_KEYS
    assert by_file["memberIdentitiesBeforeStop[*]"] == _SNAPSHOT_MEMBER_KEYS
    assert by_file["role-launcher.json"] == _ROLE_LAUNCHER_KEYS
    assert by_file["role-descendant.json"] == _ROLE_DESCENDANT_KEYS
    for phase_file in (
        "launcher-<pid>.txt (root)",
        "launcher-<pid>.txt (fallback)",
        "child-<pid>.txt",
        "windows-launcher-trace-errors.txt",
        "cleanup.jsonl",
        "parent.json (real-timeout.cleanup)",
        "source.json",
        "runner.json",
    ):
        assert phase_file in by_file, f"Missing invariant entry for {phase_file}"

    module_globals = globals()
    for entry in RECEIPT_INVARIANT_TABLE:
        if entry.negative_regression.startswith("test_"):
            assert entry.negative_regression in module_globals, f"Missing test {entry.negative_regression}"

    workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/windows-launcher-timeout-diagnostic.yml").read_text(encoding="utf-8")
    for name in sorted(module_globals):
        if name.startswith("test_"):
            assert f"tests/windows_launcher_timeout_diagnostic.py::{name}" in workflow, (
                f"Test {name} is not wired into windows-launcher-timeout-diagnostic.yml"
            )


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
    role_names = ("launcher",) if case == "launcher-running" else ("launcher", "descendant")
    roles = {name: json.loads((trace_dir / f"role-{name}.json").read_bytes()) for name in role_names}
    _assert_controlled_timeout_receipt(evidence, roles, case)
