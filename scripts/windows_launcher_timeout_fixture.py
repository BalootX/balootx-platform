"""Contain the synthetic processes used to distinguish two Windows timeout states."""

import json
import os
from pathlib import Path, PureWindowsPath
import subprocess
import sys
from threading import Lock, Thread
from time import monotonic, sleep


SNAPSHOT_BUDGET_SECONDS = 1.0
EXECUTABLE_LABELS = frozenset({"python.exe", "pythonw.exe", "python3.exe", "py.exe", "pyw.exe", "other"})
_WIN32_LOOKUP_ERRORS = {
    5: "access-denied",  # ERROR_ACCESS_DENIED
    1067: "gone",  # ERROR_PROCESS_ABORTED
    1168: "gone",  # ERROR_NOT_FOUND
}


def _executable_label(image):
    basename = PureWindowsPath(image).name.casefold()
    return basename if basename in EXECUTABLE_LABELS else "other"


class LauncherFixtureJob:
    """Assign the launcher before releasing its stdin gate, then own every descendant."""

    def __init__(self):
        from ctypes import (
            POINTER, Structure, WinDLL, WinError, byref, c_int, c_int64, c_size_t, c_uint64, c_void_p,
            create_unicode_buffer, get_last_error, sizeof,
        )
        from ctypes.wintypes import BOOL, DWORD, FILETIME, HANDLE, LONG, LPCWSTR, LPWSTR, ULONG

        class BasicLimits(Structure):
            _fields_ = [
                ("user_times", c_int64 * 2), ("flags", DWORD), ("working_set", c_size_t * 2),
                ("active_process_limit", DWORD), ("affinity", c_size_t), ("priority", DWORD), ("scheduling", DWORD),
            ]

        class ExtendedLimits(Structure):
            _fields_ = [("basic", BasicLimits), ("io_counts", c_uint64 * 6), ("memory_limits", c_size_t * 4)]

        class BasicAccounting(Structure):
            _fields_ = [
                ("times", c_int64 * 4), ("page_faults", DWORD), ("total", DWORD), ("active", DWORD), ("terminated", DWORD),
            ]

        class ProcessBasicInformation(Structure):
            _fields_ = [
                ("exit_status", LONG), ("peb", c_void_p), ("affinity", c_size_t),
                ("priority", LONG), ("pid", c_size_t), ("parent_pid", c_size_t),
            ]

        kernel = WinDLL("kernel32", use_last_error=True)

        def bind(name, result_type, *argument_types):
            call = getattr(kernel, name)
            call.argtypes = argument_types
            call.restype = result_type

            def checked(*args):
                result = call(*args)
                if not result:
                    raise WinError(get_last_error())
                return result

            return checked

        create = bind("CreateJobObjectW", HANDLE, c_void_p, LPCWSTR)
        configure = bind("SetInformationJobObject", BOOL, HANDLE, DWORD, c_void_p, DWORD)
        self._assign = bind("AssignProcessToJobObject", BOOL, HANDLE, HANDLE)
        self._terminate = bind("TerminateJobObject", BOOL, HANDLE, DWORD)
        self._query = bind("QueryInformationJobObject", BOOL, HANDLE, c_int, c_void_p, DWORD, POINTER(DWORD))
        self._close = bind("CloseHandle", BOOL, HANDLE)
        get_current_process = bind("GetCurrentProcess", HANDLE)
        duplicate_handle = bind("DuplicateHandle", BOOL, HANDLE, HANDLE, HANDLE, POINTER(HANDLE), DWORD, BOOL, DWORD)
        open_process = bind("OpenProcess", HANDLE, DWORD, BOOL, DWORD)
        is_process_in_job = bind("IsProcessInJob", BOOL, HANDLE, HANDLE, POINTER(BOOL))
        get_times = bind("GetProcessTimes", BOOL, HANDLE, *([POINTER(FILETIME)] * 4))
        get_image = bind("QueryFullProcessImageNameW", BOOL, HANDLE, DWORD, LPWSTR, POINTER(DWORD))
        ntdll = WinDLL("ntdll")
        get_basic_info = ntdll.NtQueryInformationProcess
        get_basic_info.argtypes = [HANDLE, c_int, c_void_p, ULONG, POINTER(ULONG)]
        get_basic_info.restype = LONG
        status_to_error = ntdll.RtlNtStatusToDosError
        status_to_error.argtypes = [LONG]
        status_to_error.restype = ULONG

        def read_identity(job_handle, pid):
            handle = None
            try:
                handle = open_process(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
                try:
                    in_job = BOOL()
                    is_process_in_job(handle, job_handle, byref(in_job))
                    if not in_job.value:
                        return {"pid": pid, "status": "not-in-job"}

                    created, exited, kernel_time, user_time = (FILETIME() for _ in range(4))
                    get_times(handle, byref(created), byref(exited), byref(kernel_time), byref(user_time))
                    basic = ProcessBasicInformation()
                    status = get_basic_info(handle, 0, byref(basic), sizeof(basic), None)  # ProcessBasicInformation
                    if status < 0:
                        raise WinError(status_to_error(status))
                    image = create_unicode_buffer(32768)
                    length = DWORD(len(image))
                    get_image(handle, 0, image, byref(length))
                    return {
                        "pid": pid,
                        "status": "resolved",
                        "parentPid": basic.parent_pid,
                        "created": (created.dwHighDateTime << 32) | created.dwLowDateTime,
                        "executable": _executable_label(image.value),
                    }
                finally:
                    self._close(handle)
            except OSError as error:
                # OpenProcess can report an unavailable nonzero PID as ERROR_INVALID_PARAMETER.
                reason = _WIN32_LOOKUP_ERRORS.get(error.winerror, "error")
                if handle is None and pid > 0 and error.winerror == 87:
                    reason = "gone"
                return {"pid": pid, "status": "unresolved", "error": reason}

        self._read_identity = read_identity
        self._accounting_type = BasicAccounting
        self._snapshot_handle_lock = Lock()
        self._assigned = False
        self._handle = create(None, None)
        limits = ExtendedLimits()
        # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE is a backstop if explicit cleanup fails.
        limits.basic.flags = 0x2000
        try:
            configure(self._handle, 9, byref(limits), sizeof(limits))  # JobObjectExtendedLimitInformation
            # Reserve the duplicate before the observation window so the snapshot
            # caller can wait on a thread without making a Win32 call itself.
            current_process = get_current_process()
            snapshot_handle = HANDLE()
            duplicate_handle(current_process, self._handle, current_process, byref(snapshot_handle),
                             0x0004, False, 0)  # JOB_OBJECT_QUERY
            self._snapshot_handle = snapshot_handle.value
        except OSError:
            self._close(self._handle)
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        try:
            snapshot_handle = self._take_snapshot_handle()
            if snapshot_handle is not None:
                self._close(snapshot_handle)
        finally:
            self._close(self._handle)

    def _take_snapshot_handle(self):
        # Context exit and the worker may both try to claim the reserved handle.
        with self._snapshot_handle_lock:
            handle = self._snapshot_handle
            self._snapshot_handle = None
            return handle

    def assign(self, process):
        self._assign(self._handle, int(process._handle))
        self._assigned = True

    def _counts(self, job_handle):
        from ctypes import byref, sizeof

        accounting = self._accounting_type()
        self._query(job_handle, 1, byref(accounting), sizeof(accounting), None)  # JobObjectBasicAccountingInformation
        return {
            "total": accounting.total,
            "active": accounting.active,
            "terminated": accounting.terminated,
        }

    def _member_pids(self, job_handle, deadline):
        from ctypes import Structure, byref, c_size_t, sizeof
        from ctypes.wintypes import DWORD

        capacity = 16
        for attempt in range(3):
            class ProcessIdList(Structure):
                _fields_ = [("assigned", DWORD), ("listed", DWORD), ("pids", c_size_t * capacity)]

            processes = ProcessIdList()
            if monotonic() >= deadline:
                raise TimeoutError("Fixture snapshot budget exhausted before reading the process list")
            try:
                self._query(job_handle, 3, byref(processes), sizeof(processes), None)  # JobObjectBasicProcessIdList
            except OSError as error:
                if error.winerror != 234 or attempt == 2:  # ERROR_MORE_DATA
                    raise
                capacity = max(capacity * 2, processes.assigned)
            else:
                if processes.listed > capacity:
                    raise ValueError("Fixture job member count exceeds the buffer")
                return processes.assigned, sorted(processes.pids[:processes.listed])

    def snapshot(self):
        """Allow the caller to start cleanup even if a Win32 lookup stalls."""
        started = monotonic()
        deadline = started + SNAPSHOT_BUDGET_SECONDS
        outcome = None
        worker_error = None

        def capture():
            nonlocal outcome, worker_error
            try:
                job_handle = self._take_snapshot_handle()
                if job_handle is None:
                    raise RuntimeError("Fixture snapshot handle is unavailable")
                try:
                    outcome = self._snapshot(job_handle, deadline)
                finally:
                    self._close(job_handle)
            except BaseException as error:
                worker_error = error

        worker = Thread(target=capture, daemon=True)
        worker.start()
        worker.join(timeout=max(0, deadline - monotonic()))
        running = worker.is_alive()
        finished = monotonic()
        timing = {"snapshotStartedAt": started, "snapshotSeconds": finished - started}
        if running or finished >= deadline:
            return {**timing, "snapshotStatus": "timed-out", "snapshotErrors": []}
        # The worker has exited. Only this path reads its results or exception.
        if worker_error is not None:
            raise worker_error
        return {**timing, "snapshotStatus": "completed", **outcome}

    def _snapshot(self, job_handle, deadline):
        outcome = {"snapshotErrors": []}
        # Accounting is informational. The PID list carries its own count from the same query.
        try:
            outcome["before"] = self._counts(job_handle)
        except OSError:
            outcome["snapshotErrors"].append("accounting-query")
        try:
            assigned, pids = self._member_pids(job_handle, deadline)
        except (OSError, ValueError) as error:
            outcome["snapshotErrors"].append(f"process-list:{type(error).__name__}")
        else:
            outcome["assignedProcessesBeforeStop"] = assigned
            outcome["memberPidsBeforeStop"] = pids
            rows = []
            for pid in pids:
                if monotonic() < deadline:
                    row = self._read_identity(job_handle, pid)
                    if monotonic() <= deadline:
                        rows.append(row)
                        continue
                rows.append({"pid": pid, "status": "budget-exceeded"})
            outcome["memberIdentitiesBeforeStop"] = rows
        return outcome

    @staticmethod
    def label_member_roles(snapshot, directory):
        # Read the scripts' reports after cleanup, outside both timed operations.
        roles = {}
        for role in ("launcher", "descendant"):
            try:
                report = json.loads((directory / f"role-{role}.json").read_bytes())
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                snapshot["snapshotErrors"].append(f"role-receipt-unreadable:{role}")
                continue
            pid = report.get("pid") if isinstance(report, dict) and report.get("role") == role else None
            if type(pid) is not int or pid <= 0 or pid in roles:
                snapshot["snapshotErrors"].append(f"role-receipt-invalid:{role}")
                continue
            roles[pid] = role
        for row in snapshot.get("memberIdentitiesBeforeStop", ()):
            if row["status"] != "budget-exceeded":
                row["role"] = roles.get(row["pid"], "unexpected")

    def stop(self, process, deadline, *, outcome, checkpoint):
        # The diagnostic step timeout bounds synchronous cleanup. Save each result before the next call.
        outcome.update(method="fixture_job", errors=[])
        checkpoint()
        try:
            if self._assigned:
                # Both handles refer to the same job. Explicit termination works
                # while both are open. The close backstop needs the last handle closed.
                outcome["terminationSucceeded"] = False
                try:
                    self._terminate(self._handle, 1)
                    outcome["terminationSucceeded"] = True
                finally:
                    checkpoint()
            elif process.poll() is None:
                # An assignment failure leaves only the launcher at the unopened stdin gate.
                process.kill()
            outcome["rootExitCode"] = process.wait(timeout=max(0, deadline - monotonic()))
            if checkpoint() and self._assigned:
                while True:
                    outcome["after"] = self._counts(self._handle)
                    if not checkpoint():
                        break
                    remaining = deadline - monotonic()
                    if not outcome["after"]["active"] or remaining <= 0:
                        break
                    sleep(min(0.01, remaining))
                if outcome["after"]["active"]:
                    outcome["errors"].append("fixture_job_still_active")
                    checkpoint()
        except (OSError, subprocess.TimeoutExpired) as error:
            outcome["errors"].append(f"fixture_job_cleanup:{type(error).__name__}")
            checkpoint()
        try:
            process.stdin.close()
        except OSError as error:
            outcome["errors"].append(f"fixture_stdin_close:{type(error).__name__}")
            checkpoint()


def _record_role(directory, role, *, spawned_pid=None):
    from ctypes import WinDLL, WinError, create_unicode_buffer, get_last_error
    from ctypes.wintypes import DWORD, HMODULE, LPWSTR

    module_filename = WinDLL("kernel32", use_last_error=True).GetModuleFileNameW
    module_filename.argtypes = [HMODULE, LPWSTR, DWORD]
    module_filename.restype = DWORD
    image = create_unicode_buffer(32768)
    length = module_filename(None, image, len(image))
    if not length or length >= len(image):
        raise WinError(get_last_error())
    identity = {
        "role": role,
        "pid": os.getpid(),
        "parentPid": os.getppid(),
        "executable": _executable_label(image.value),
    }
    if spawned_pid is not None:
        identity["spawnedPid"] = spawned_pid
    (directory / f"role-{role}.json").write_text(json.dumps(identity) + "\n", encoding="utf-8")


def main():
    from threading import Event

    case, receipt_directory = sys.argv[1:]
    directory = Path(receipt_directory)
    if case == "descendant":
        _record_role(directory, "descendant")
        Event().wait(60)
        return
    if sys.stdin.buffer.read(1) != b"1":
        raise SystemExit("Fixture never received its start signal")
    if case == "launcher-running":
        _record_role(directory, "launcher")
        Event().wait(60)
    elif case == "descendant-holds-stdout":
        # The job contains this child even after the launcher exits. Only stdout is shared.
        descendant = subprocess.Popen(
            [sys.executable, "-I", "-B", __file__, "descendant", receipt_directory],
            stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=subprocess.DEVNULL,
            close_fds=True, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        _record_role(directory, "launcher", spawned_pid=descendant.pid)
    else:
        raise SystemExit("Unrecognized launcher fixture case")


if __name__ == "__main__":
    main()
