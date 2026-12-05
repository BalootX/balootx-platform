"""One Windows acceptance check for the operational process-tree CPU ceiling."""
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import subprocess
import sys
from threading import Lock, Thread
from time import monotonic
from unittest.mock import Mock

import pytest


_MISSING_TEMP_DEADLINE_SECONDS = 45
_FIXTURE_CLEANUP_SECONDS = 5


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Objects")
def test_launcher_restores_missing_add_type_temp_directory(tmp_path):
    root = Path(__file__).resolve().parents[1]
    missing = tmp_path / "removed" / "compiler"
    env = {**os.environ, "TEMP": str(missing), "TMP": str(missing)}
    command = (f"& '{root / 'scripts/run_local_capped.ps1'}' -Executable '{sys.executable}' "
               "-CommandArguments @('-X','utf8','-c','from baloot_platform.config import platform_root; platform_root(); print(123)')")
    args = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command]
    if trace_dir := env.get("BALOOT_LAUNCHER_TRACE_DIR"):
        result = _trace_launcher(args, env, Path(trace_dir))
    else:
        result = subprocess.run(
            args, env=env, text=True, capture_output=True,
            timeout=_MISSING_TEMP_DEADLINE_SECONDS, creationflags=subprocess.CREATE_NO_WINDOW,
        )
    assert result.returncode == 0, result.stderr
    assert missing.is_dir()
    assert "Verified CPU ceiling:" in result.stdout and "123" in result.stdout


def _launcher_created_at(process):
    from ctypes import POINTER, WinDLL, WinError, byref, c_uint64, get_last_error
    from ctypes.wintypes import BOOL, HANDLE

    get_times = WinDLL("kernel32", use_last_error=True).GetProcessTimes
    get_times.argtypes = [HANDLE, *([POINTER(c_uint64)] * 4)]
    get_times.restype = BOOL
    times = [c_uint64() for _ in range(4)]
    if not get_times(int(process._handle), *(byref(value) for value in times)):
        raise WinError(get_last_error())
    return times[0].value


def _clean_traced_launcher(process, trace_dir, root_created):
    # Keep the launcher handle open even after exit so its PID cannot be reused.
    outcome = {
        "root": "unknown",
        "descendants": "unknown",
        "coverage": "One CIM snapshot with verified ancestry, writer exits and final phase receipts. "
                    "Exited, untraced intermediates can hide descendants.",
        "errors": [],
    }
    errors = outcome["errors"]
    try:
        if process.poll() is None:
            try:
                process.kill()
            except OSError:
                if process.poll() is None:
                    raise
                outcome["root"] = "exited_during_cleanup"
            else:
                process.wait(timeout=5)
                outcome["root"] = "exited_after_stop_attempt"
        else:
            outcome["root"] = "already_exited"
    except (OSError, subprocess.TimeoutExpired) as error:
        errors.append(f"launcher_cleanup:{type(error).__name__}")
    if root_created is None:
        errors.append("launcher_identity_unavailable")
        return outcome

    cleanup = r"""
$ErrorActionPreference = 'Stop'
$root = [int]$env:BALOOT_DIAGNOSTIC_LAUNCHER_PID
$rootCreated = [long]$env:BALOOT_DIAGNOSTIC_LAUNCHER_CREATED
if ($root -le 0 -or $rootCreated -le 0) { throw 'Expected a verified launcher identity.' }
. $env:BALOOT_DIAGNOSTIC_TRACE_HELPER

function Write-Cleanup([int]$Id, [string]$State) {
    @{ pid = $Id; state = $State } | ConvertTo-Json -Compress
}

$rows = Get-CimInstance Win32_Process -Property ProcessId, ParentProcessId, CreationDate
$children = $rows | Group-Object ParentProcessId -AsHashTable -AsString
$parents = [Collections.Generic.Queue[object]]::new()
$parents.Enqueue(@{ Id = $root; Created = $rootCreated })
$seen = [Collections.Generic.HashSet[int]]::new()
[void]$seen.Add($root)
$rootStopped = $env:BALOOT_DIAGNOSTIC_LAUNCHER_STOPPED -ceq 'True'
$incomplete = -not $rootStopped
$stopped = @{}
$handles = [Collections.Generic.List[Diagnostics.Process]]::new()
try {
    while ($parents.Count) {
        $parent = $parents.Dequeue()
        foreach ($row in $children[[string]$parent.Id]) {
            $id = [int]$row.ProcessId
            if ($id -le 0 -or $seen.Contains($id)) { continue }
            if ($null -eq $row.CreationDate) {
                Write-Cleanup $id 'creation_time_unavailable'
                $incomplete = $true
                continue
            }
            $created = $row.CreationDate.ToUniversalTime().ToFileTimeUtc()
            # CIM reports microseconds. A row in the parent's tick cannot establish order.
            if ($created -lt ($parent.Created - ($parent.Created % 10))) { continue }
            if ($created -le $parent.Created) {
                Write-Cleanup $id 'creation_order_unverified'
                $incomplete = $true
                continue
            }
            [void]$seen.Add($id)
            $child = $null
            $verified = $false
            try {
                try { $child = [Diagnostics.Process]::GetProcessById($id) }
                catch {
                    if ($_.Exception.GetBaseException() -isnot [ArgumentException]) { throw }
                    Write-Cleanup $id 'already_exited_ancestry_unverified'
                    $incomplete = $true
                    continue
                }
                [void]$child.Handle
                $actual = $child.StartTime.ToUniversalTime().ToFileTimeUtc()
                if ($actual -lt $created -or $actual -ge $created + 10) {
                    Write-Cleanup $id 'identity_mismatch_ancestry_unverified'
                    $incomplete = $true
                    continue
                }
                # Only a creation-verified handle can anchor descendants. Keep it pinned.
                $handles.Add($child)
                $verified = $true
                $parents.Enqueue(@{ Id = $id; Created = $actual })
                $state = 'already_exited'
                if (-not $child.HasExited) {
                    try {
                        $child.Kill()
                        $state = 'exited_after_stop_request'
                    } catch {
                        if (-not $child.HasExited) { throw }
                        $state = 'exited_during_cleanup'
                    }
                    if (-not $child.WaitForExit(1000)) { throw 'Process exit was not verified.' }
                }
                $stopped[$id] = @{ Parent = $parent.Id; Created = $actual }
                Write-Cleanup $id $state
            } catch {
                $state = if ($verified) { 'exit_unverified' } else { 'identity_unverified' }
                Write-Cleanup $id $state
                $incomplete = $true
            } finally {
                if (-not $verified -and $null -ne $child) { $child.Dispose() }
            }
        }
    }
    if ($rootStopped) {
        # Read the final evidence while the verified, exited process identities remain pinned.
        try {
            Assert-StoppedLauncherTrace $env:BALOOT_LAUNCHER_TRACE_DIR $env:BALOOT_LAUNCHER_TRACE_ERRORS `
                $root $rootCreated $stopped
        } catch {
            Write-Cleanup $root 'recorded_branch_check_unavailable'
            $incomplete = $true
        }
    } else {
        Write-Cleanup $root 'root_exit_unverified'
    }
} finally {
    foreach ($child in $handles) { $child.Dispose() }
}
if ($incomplete) { exit 2 }
exit 0
"""
    receipt = None
    try:
        receipt = (trace_dir / "cleanup.jsonl").open("wb")
    except (OSError, ValueError) as error:
        errors.append(f"cleanup_receipt:{type(error).__name__}")
    try:
        trace_helper = Path(__file__).resolve().parents[1] / "scripts/windows_launcher_trace.ps1"
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", cleanup],
            env={**os.environ, "BALOOT_DIAGNOSTIC_LAUNCHER_PID": str(process.pid),
                 "BALOOT_DIAGNOSTIC_LAUNCHER_CREATED": str(root_created),
                 "BALOOT_DIAGNOSTIC_LAUNCHER_STOPPED": str(outcome["root"] != "unknown"),
                 "BALOOT_DIAGNOSTIC_TRACE_HELPER": str(trace_helper)},
            stdout=receipt if receipt is not None else subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=5, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        outcome["descendantCheckExitCode"] = result.returncode
        if result.returncode == 0:
            outcome["descendants"] = "snapshot_verified"
        elif result.returncode == 2:
            outcome["descendants"] = "snapshot_partial"
            errors.append("descendant_snapshot_partial")
        else:
            outcome["descendants"] = "helper_failed"
            errors.append(f"descendant_check_exit:{result.returncode}")
    except (OSError, subprocess.TimeoutExpired) as error:
        outcome["descendants"] = "helper_failed"
        errors.append(f"descendant_check:{type(error).__name__}")
    finally:
        if receipt is not None:
            try:
                receipt.close()
            except OSError as error:
                errors.append(f"cleanup_receipt_close:{type(error).__name__}")
    return outcome


def _trace_launcher(args, env, trace_dir, *, fixture=None):
    class TraceProcess(subprocess.Popen):
        def __init__(self):
            self.pipe_eof = {"stdout": None, "stderr": None}
            self.pipe_errors = {"stdout": None, "stderr": None}
            self.exit_observation = None
            self.observation_lock = Lock()
            self.deadline = None
            self.window_started = None
            super().__init__(args, env=env, text=True, stdin=subprocess.PIPE if fixture else None,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             creationflags=subprocess.CREATE_NO_WINDOW)

        def _observe_exit(self):
            try:
                state = {"code": self.wait()}
            except OSError as error:
                state = {"error": type(error).__name__}
            with self.observation_lock:
                self.exit_observation = {"at": monotonic(), **state}

        def _communicate(self, input, endtime, orig_timeout):
            self.deadline = endtime
            self.window_started = endtime - orig_timeout
            Thread(target=self._observe_exit, daemon=True).start()
            return super()._communicate(input, endtime, orig_timeout)

        def _readerthread(self, pipe, buffer):
            name = "stdout" if pipe is self.stdout else "stderr"
            try:
                buffer.append(pipe.read())
                with self.observation_lock:
                    self.pipe_eof[name] = monotonic()
                pipe.close()
            except (OSError, ValueError) as error:
                with self.observation_lock:
                    self.pipe_errors[name] = {"at": monotonic(), "error": type(error).__name__}
                raise

    process = TraceProcess()
    failure = None
    try:
        if fixture:
            fixture.assign(process)
        stdout, stderr = process.communicate(
            input="1" if fixture else None, timeout=_MISSING_TEMP_DEADLINE_SECONDS,
        )
    except Exception as error:
        failure = error
        raise
    finally:
        # Preserve the actual observation time, including observations after the deadline.
        observed = {
            "utc": datetime.now(timezone.utc).isoformat(),
            "deadline": process.deadline,
            "windowStarted": process.window_started,
            "timedOut": isinstance(failure, subprocess.TimeoutExpired),
            "launcherPid": process.pid,
            "launcherCreated": None,
        }
        try:
            observed["sampleStarted"] = monotonic()
            observed["sampleExitCode"] = process.poll()
            observed["sampleFinished"] = monotonic()
        except OSError as error:
            observed["sampleError"] = type(error).__name__
        with process.observation_lock:
            observed["exitObservation"] = process.exit_observation
            observed["pipeEof"] = process.pipe_eof.copy()
            observed["pipeErrors"] = process.pipe_errors.copy()
            observed["capturedAt"] = monotonic()
        deadline = observed["deadline"]
        exit_observation = observed["exitObservation"] or {}
        valid_observer = "code" in exit_observation
        sample_started = observed.get("sampleStarted")
        sample_finished = observed.get("sampleFinished")
        sample_code = observed.get("sampleExitCode")
        exit_timing = "unknown"
        if deadline is not None:
            if valid_observer and exit_observation["at"] <= deadline:
                exit_timing = "observer_by_deadline"
            elif sample_code is not None and sample_finished <= deadline:
                exit_timing = "poll_by_deadline"
            elif sample_finished is not None and sample_code is None and sample_started >= deadline:
                exit_timing = "running_at_deadline"
            elif valid_observer or sample_code is not None:
                exit_timing = "exit_first_observed_after_deadline"
        observed["exitTiming"] = exit_timing
        try:
            observed["launcherCreated"] = _launcher_created_at(process)
        except OSError as error:
            observed["launcherIdentityError"] = type(error).__name__
        if failure is not None or fixture:
            if fixture:
                observed["fixture"] = trace_dir.name
                cleanup_started = monotonic()
                cleanup_deadline = cleanup_started + _FIXTURE_CLEANUP_SECONDS
                cleanup = fixture.stop(process, cleanup_deadline)
                for reader in (getattr(process, "stdout_thread", None), getattr(process, "stderr_thread", None)):
                    if reader is not None:
                        reader.join(max(0, cleanup_deadline - monotonic()))
                cleanup["startedAt"] = cleanup_started
                cleanup["finishedAt"] = monotonic()
            else:
                cleanup = _clean_traced_launcher(process, trace_dir, observed["launcherCreated"])
            with process.observation_lock:
                observed["afterCleanupPipeEof"] = process.pipe_eof.copy()
                observed["afterCleanupPipeErrors"] = process.pipe_errors.copy()
            if any(ended is None for ended in observed["afterCleanupPipeEof"].values()):
                cleanup["errors"].append("both_pipe_eofs_not_observed_after_cleanup")
            observed["cleanup"] = cleanup
            if failure is not None and cleanup["errors"]:
                failure.add_note("Diagnostic cleanup: " + ", ".join(cleanup["errors"]))
        try:
            (trace_dir / "parent.json").write_text(json.dumps(observed) + "\n", encoding="utf-8")
        except (OSError, ValueError) as error:
            detail = f"Diagnostic parent receipt unavailable: {type(error).__name__}"
            if failure is not None:
                failure.add_note(detail)
            else:
                print(detail, file=sys.stderr)
    return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)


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


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Objects")
@pytest.mark.parametrize("refused", [False, True])
def test_direct_python_runtime_enforces_cap_once_and_fails_closed(monkeypatch, refused):
    from baloot_platform.config import _enforce_local_cpu_ceiling, platform_root

    launch = Mock(
        side_effect=subprocess.CalledProcessError(1, "cpu cap") if refused else None
    )
    monkeypatch.delenv("BALOOT_CPU_JOB_NAME", raising=False)
    monkeypatch.setattr(subprocess, "run", launch)
    _enforce_local_cpu_ceiling.cache_clear()
    try:
        if refused:
            with pytest.raises(subprocess.CalledProcessError):
                platform_root()
        else:
            platform_root()
            platform_root()
        assert launch.call_count == 1
        command = launch.call_args.args[0]
        assert Path(command[command.index("-File") + 1]).name == "run_local_capped.ps1"
        assert "-NonInteractive" in command
        assert command[command.index("-WindowStyle") + 1] == "Hidden"
        assert command[-2:] == ["-AttachRootId", str(os.getpid())]
        assert launch.call_args.kwargs["check"] is True
        assert launch.call_args.kwargs["creationflags"] == subprocess.CREATE_NEW_CONSOLE
        startup = launch.call_args.kwargs["startupinfo"]
        assert startup.dwFlags & subprocess.STARTF_USESHOWWINDOW and startup.wShowWindow == 0
    finally:
        _enforce_local_cpu_ceiling.cache_clear()


@pytest.mark.parametrize("invalid", [
    "no_env", "missing_job", "not_member", "query_failure", "rate", "flags",
    "affinity", "priority", "breakaway", "process_affinity", "config_changed", "unknown_field",
    "coerced_percent", "coerced_schema", "invalid_schema", "out_of_range",
    "invalid_json", "too_many_cpus", "too_few_cpus", None,
])
def test_inherited_cpu_ceiling_requires_live_kernel_limits(monkeypatch, tmp_path, invalid):
    import ctypes
    from baloot_platform.config import _verified_inherited_cpu_ceiling

    config_dir = tmp_path / "configs/runtime"
    config_dir.mkdir(parents=True)
    config = {"schemaVersion": 1, "cpuPercent": 5}
    if invalid == "config_changed":
        config["cpuPercent"] = 10
    elif invalid == "unknown_field":
        config["unknown"] = 0
    elif invalid == "coerced_percent":
        config["cpuPercent"] = 5.0
    elif invalid == "coerced_schema":
        config["schemaVersion"] = True
    elif invalid == "invalid_schema":
        config["schemaVersion"] = 2
    elif invalid == "out_of_range":
        config["cpuPercent"] = 26
    (config_dir / "local_cpu.json").write_text(
        "invalid" if invalid == "invalid_json" else json.dumps(config)
    )
    monkeypatch.setenv("BALOOT_CPU_JOB_NAME", "Local\\BalootX.Cpu.test")
    if invalid == "no_env":
        monkeypatch.delenv("BALOOT_CPU_JOB_NAME")
    monkeypatch.setattr(os, "cpu_count", lambda: 128 if invalid == "too_many_cpus" else 1 if invalid == "too_few_cpus" else 24)

    def member(_process, _job, value):
        value._obj.value = invalid != "not_member"
        return True

    def query(_job, kind, value, _size, _returned):
        if invalid == "query_failure":
            return False
        if kind == 15:
            value._obj[0] = 1 if invalid == "rate" else 0
            value._obj[1] = 0
        else:
            value._obj.flags = 16 if invalid == "flags" else 48 | 0x800 if invalid == "breakaway" else 48
            value._obj.affinity = 3 if invalid == "affinity" else 1
            value._obj.priority = 32 if invalid == "priority" else 16384
        return True

    def process_affinity(_process, process, system):
        process._obj.value = 3 if invalid == "process_affinity" else 1
        system._obj.value = (1 << 24) - 1
        return True

    kernel = Mock()
    kernel.OpenJobObjectW.return_value = 0 if invalid == "missing_job" else 1
    kernel.IsProcessInJob.side_effect = member
    kernel.QueryInformationJobObject.side_effect = query
    kernel.GetProcessAffinityMask.side_effect = process_affinity
    monkeypatch.setattr(ctypes, "WinDLL", Mock(return_value=kernel), raising=False)
    assert _verified_inherited_cpu_ceiling(tmp_path) is (invalid is None)
    if kernel.OpenJobObjectW.called and invalid != "missing_job":
        kernel.CloseHandle.assert_called_once_with(1)


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Objects")
def test_current_capped_process_has_verified_inherited_limits():
    from baloot_platform.config import _verified_inherited_cpu_ceiling

    if not os.environ.get("BALOOT_CPU_JOB_NAME"):
        pytest.skip("Requires the capped launcher")
    assert _verified_inherited_cpu_ceiling(Path(__file__).resolve().parents[1])


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Objects")
def test_verified_inherited_cpu_ceiling_skips_nested_launcher(monkeypatch):
    import baloot_platform.config as config

    monkeypatch.setattr(config, "_verified_inherited_cpu_ceiling", lambda _checkout: True)
    launch = Mock()
    monkeypatch.setattr(subprocess, "run", launch)
    config._enforce_local_cpu_ceiling.cache_clear()
    try:
        config.platform_root()
        launch.assert_not_called()
    finally:
        config._enforce_local_cpu_ceiling.cache_clear()


def _assert_attach_handles_process_lifetimes(launcher):
    # Shadow CIM in this shell only. The launcher still opens and caps real processes.
    command = r"""
$ErrorActionPreference = 'Stop'
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class FixtureDacl {
    [DllImport("advapi32.dll", SetLastError=true)]
    public static extern bool SetKernelObjectSecurity(IntPtr handle, uint information, byte[] descriptor);
}
'@
$start = [Diagnostics.ProcessStartInfo]::new($env:BALOOT_FIXTURE_PYTHON, '-c "import sys; sys.stdin.read()"')
$start.UseShellExecute = $false
$start.RedirectStandardInput = $true
$start.CreateNoWindow = $true
$exiting = [Diagnostics.Process]::Start($start)
$denied = [Diagnostics.Process]::Start($start)
$late = [Diagnostics.Process]::Start($start)
try {
    $rootRow = Get-CimInstance Win32_Process -Filter "ProcessId = $PID"
    $exitingRow = Get-CimInstance Win32_Process -Filter "ProcessId = $($exiting.Id)"
    $deniedRow = Get-CimInstance Win32_Process -Filter "ProcessId = $($denied.Id)"
    $lateRow = Get-CimInstance Win32_Process -Filter "ProcessId = $($late.Id)"
    foreach ($row in @($exitingRow, $deniedRow, $lateRow)) {
        if ($row.ParentProcessId -ne $PID) { throw 'Fixture is not a child of the attach root.' }
    }
    $dacl = [Security.AccessControl.RawSecurityDescriptor]::new('D:')
    $descriptor = [byte[]]::new($dacl.BinaryLength)
    $dacl.GetBinaryForm($descriptor, 0)
    if (-not [FixtureDacl]::SetKernelObjectSecurity($denied.Handle, 4, $descriptor)) {
        throw [ComponentModel.Win32Exception]::new([Runtime.InteropServices.Marshal]::GetLastWin32Error())
    }
    # .NET Framework process discovery enables debug privilege, which bypasses the DACL.
    [void][Diagnostics.Process]::GetCurrentProcess().ProcessorAffinity
    try { [Diagnostics.Process]::LeaveDebugMode() }
    catch [ComponentModel.Win32Exception] {
        if ($_.Exception.GetBaseException().NativeErrorCode -ne 1300) { throw } # Privilege is absent.
    }
    $olderRow = [pscustomobject]@{
        ProcessId = $deniedRow.ProcessId
        ParentProcessId = $deniedRow.ParentProcessId
        Name = $deniedRow.Name
        CreationDate = $rootRow.CreationDate.AddSeconds(-1)
    }
    $fixture = @{ IncludeExitingRow = $true; ChildRow = $olderRow; ShowLateOnRead = 0; Reads = 0 }
    function Get-CimInstance {
        param([string]$ClassName, [string]$Filter, [string[]]$Property)
        if ($ClassName -ne 'Win32_Process') {
            CimCmdlets\Get-CimInstance -ClassName $ClassName
            return
        }
        $rootRow
        if ($Filter) { return }
        $fixture.Reads++
        if ($fixture.IncludeExitingRow) {
            $fixture.IncludeExitingRow = $false
            $exiting.StandardInput.Close()
            if (-not $exiting.WaitForExit(5000)) { throw 'Fixture child did not exit.' }
            $exiting.Dispose()
            $exitingRow
        }
        $fixture.ChildRow
        if ($fixture.Reads -eq $fixture.ShowLateOnRead) { $lateRow }
    }
    & $env:BALOOT_FIXTURE_LAUNCHER -AttachRootId $PID

    $fixture.ShowLateOnRead = $fixture.Reads + 2
    try {
        & $env:BALOOT_FIXTURE_LAUNCHER -AttachRootId $PID
        throw 'The readback accepted an uncapped descendant.'
    } catch {
        if ($_.Exception.Message -notmatch 'CPU job membership verification failed for') { throw }
        'Uncapped descendant detected at readback'
    }

    $fixture.ChildRow = $deniedRow
    $created = $deniedRow.CreationDate.ToUniversalTime()
    "Denied fixture: $($deniedRow.ProcessId) ($($deniedRow.Name), parent $PID, created $($created.ToString('o')))"
    & $env:BALOOT_FIXTURE_LAUNCHER -AttachRootId $PID
} finally {
    $exiting.Dispose()
    $late.StandardInput.Close()
    $late.Dispose()
    try {
        if ($denied.HasExited) { throw 'Access-denied fixture exited before the check.' }
        $denied.StandardInput.Close()
        if (-not $denied.WaitForExit(5000)) { throw 'Access-denied fixture did not exit.' }
    } finally { $denied.Dispose() }
}
"""
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
        env={
            **os.environ,
            "BALOOT_FIXTURE_LAUNCHER": str(launcher),
            "BALOOT_FIXTURE_PYTHON": sys.executable,
        },
        capture_output=True,
        text=True,
        timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert result.stdout.count("Verified CPU ceiling:") == 1, result.stderr
    assert "attached tree: 1 processes." in result.stdout
    assert "Uncapped descendant detected at readback" in result.stdout
    assert result.returncode != 0, result
    assert "Denied fixture: " in result.stdout, result
    identity = result.stdout.split("Denied fixture: ", 1)[1].splitlines()[0]
    assert f"OpenProcess (Win32 5) for process {identity}" in " ".join(result.stderr.split())


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Objects")
def test_local_cpu_cap_rejects_invalid_config_and_is_inherited(tmp_path):
    root = Path(__file__).resolve().parents[1]
    launcher = root / "scripts/run_local_capped.ps1"
    source = launcher.read_text(encoding="utf-8")
    assert source.index(".ProcessorAffinity = [IntPtr]([int64]$affinity)") < source.index("Add-Type -TypeDefinition")
    assert "$start.WindowStyle = [Diagnostics.ProcessWindowStyle]::Hidden" in source
    assert "$start.CreateNoWindow = $true" not in source
    config = root / "configs/runtime/local_cpu.json"
    ceiling = json.loads(config.read_text())["cpuPercent"]
    assert type(ceiling) is int and 1 <= ceiling <= 25
    prefix = ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-File", str(launcher)]
    hidden = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=0)
    invalids = [
        {"schemaVersion": 1, "cpuPercent": value}
        for value in (0, 26, 5.0, True, "5")
    ] + [
        {"schemaVersion": 2, "cpuPercent": 5},
        {"schemaVersion": 1, "cpuPercent": 5, "unknown": 0},
    ]
    for invalid in invalids:
        path = tmp_path / "invalid.json"
        path.write_text(json.dumps(invalid))
        result = subprocess.run(
            [*prefix, "-ConfigPath", str(path), "-AttachRootId", str(os.getpid())],
            capture_output=True, text=True, timeout=15,
            creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=hidden,
        )
        assert result.returncode != 0 and "Expected schemaVersion" in result.stderr

    # Windows PowerShell -File must resolve the default path after param binding.
    default = subprocess.run(
        [*prefix, "-AttachRootId", str(os.getpid())],
        capture_output=True, text=True, timeout=30,
        creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=hidden,
    )
    assert default.returncode == 0, default.stderr
    assert f"Verified CPU ceiling: {ceiling}%" in default.stdout

    # Verify membership, job-enforced affinity, and absence of multiplying quotas.
    probe = r'''
import ctypes, os, subprocess, sys
k = ctypes.WinDLL("kernel32", use_last_error=True)
k.GetConsoleWindow.restype = ctypes.c_void_p
user = ctypes.WinDLL("user32", use_last_error=True)
user.IsWindowVisible.argtypes = [ctypes.c_void_p]
assert not user.IsWindowVisible(k.GetConsoleWindow()), "Capped child must not show a console window"
k.OpenJobObjectW.argtypes = [ctypes.c_uint, ctypes.c_bool, ctypes.c_wchar_p]
k.OpenJobObjectW.restype = ctypes.c_void_p
k.GetCurrentProcess.restype = ctypes.c_void_p
k.IsProcessInJob.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_bool)]
k.QueryInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p]
k.CloseHandle.argtypes = [ctypes.c_void_p]
name = os.environ["BALOOT_CPU_JOB_NAME"]
h = k.OpenJobObjectW(4, False, name)
assert h, ctypes.get_last_error()
try:
    member = ctypes.c_bool()
    assert k.IsProcessInJob(k.GetCurrentProcess(), h, ctypes.byref(member)) and member.value
    rate = (ctypes.c_uint * 2)()
    assert k.QueryInformationJobObject(h, 15, ctypes.byref(rate), 8, None)
    ceiling = int(sys.argv[1])
    assert list(rate) == [0, 0], list(rate)
    class Limits(ctypes.Structure):
        _fields_ = [
            ("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
            ("flags", ctypes.c_uint), ("minimum_working_set", ctypes.c_size_t),
            ("maximum_working_set", ctypes.c_size_t), ("active_processes", ctypes.c_uint),
            ("affinity", ctypes.c_size_t), ("priority", ctypes.c_uint),
            ("scheduling", ctypes.c_uint),
        ]
    limits = Limits()
    assert k.QueryInformationJobObject(h, 2, ctypes.byref(limits), ctypes.sizeof(limits), None)
    count = int(os.cpu_count() * ceiling / 100)
    assert limits.flags & 48 == 48 and limits.affinity == (1 << count) - 1
    assert limits.priority == 16384
    k.GetProcessAffinityMask.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    process_mask, system_mask = ctypes.c_size_t(), ctypes.c_size_t()
    assert k.GetProcessAffinityMask(k.GetCurrentProcess(), ctypes.byref(process_mask), ctypes.byref(system_mask))
    assert process_mask.value == (1 << count) - 1, process_mask.value
    # Even explicitly widening affinity cannot escape the job's enforced set.
    k.SetProcessAffinityMask.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    k.SetProcessAffinityMask(k.GetCurrentProcess(), system_mask.value)
    assert k.GetProcessAffinityMask(k.GetCurrentProcess(), ctypes.byref(process_mask), ctypes.byref(system_mask))
    assert process_mask.value == (1 << count) - 1, process_mask.value
finally:
    k.CloseHandle(h)
from pathlib import Path
from unittest.mock import patch
import json
import baloot_platform.config as config
root = Path(config.__file__).resolve().parents[2]
if ceiling == json.loads((root / "configs/runtime/local_cpu.json").read_text())["cpuPercent"]:
    assert config._verified_inherited_cpu_ceiling(root)
    config._enforce_local_cpu_ceiling.cache_clear()
    with patch("subprocess.run", side_effect=AssertionError("nested CPU launcher")):
        config.platform_root()
if sys.argv[2] != "grandchild":
    subprocess.check_call([sys.executable, "-c", sys.argv[2], sys.argv[1], "grandchild"],
                          stdout=sys.stdout, stderr=sys.stderr)
print("INHERITED_HARD_CAP_OK")
print("HEADLESS_STDERR_OK", file=sys.stderr)
'''
    # Exercise configuration without editing the live server's ceiling.
    configured = tmp_path / "valid.json"
    alternate = min(25, ceiling + 1)
    if int(os.cpu_count() * alternate / 100) != int(os.cpu_count() * ceiling / 100):
        alternate = ceiling - 1
    for percent in (ceiling, alternate):
        configured.write_text(json.dumps({"schemaVersion": 1, "cpuPercent": percent}))
        command = (
            f"& '{launcher}' -ConfigPath '{configured}' -Executable '{sys.executable}' "
            "-CommandArguments @('-c', @'\n" + probe + "\n'@, '" + str(percent) + "', @'\n" + probe + "\n'@)"
        )
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", command],
            capture_output=True, text=True, timeout=60,
            creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=hidden,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.count("INHERITED_HARD_CAP_OK") == 2
        assert result.stderr.count("HEADLESS_STDERR_OK") == 2
        assert "VoidTaskResult" not in result.stdout
    _assert_attach_handles_process_lifetimes(launcher)
