"""Contain the synthetic processes used to distinguish two Windows timeout states."""

import subprocess
import sys
from time import monotonic, sleep


class LauncherFixtureJob:
    """Assign the launcher before releasing its stdin gate, then own every descendant."""

    def __init__(self):
        from ctypes import (
            Structure, WinDLL, WinError, byref, c_int64, c_size_t, c_uint64, c_void_p, get_last_error, sizeof,
        )
        from ctypes.wintypes import BOOL, DWORD, HANDLE, LPCWSTR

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
        self._query = bind("QueryInformationJobObject", BOOL, HANDLE, DWORD, c_void_p, DWORD, c_void_p)
        self._close = bind("CloseHandle", BOOL, HANDLE)
        self._accounting = BasicAccounting()
        self._read_accounting = (byref(self._accounting), sizeof(self._accounting), None)
        self._assigned = False
        self._handle = create(None, None)
        limits = ExtendedLimits()
        # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE is a backstop if explicit cleanup fails.
        limits.basic.flags = 0x2000
        try:
            configure(self._handle, 9, byref(limits), sizeof(limits))  # JobObjectExtendedLimitInformation
        except OSError:
            self._close(self._handle)
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self._close(self._handle)

    def assign(self, process):
        self._assign(self._handle, int(process._handle))
        self._assigned = True

    def _counts(self):
        self._query(self._handle, 1, *self._read_accounting)  # JobObjectBasicAccountingInformation
        return {"total": self._accounting.total, "active": self._accounting.active}

    def stop(self, process, deadline):
        outcome = {"method": "fixture_job", "errors": []}
        try:
            if self._assigned:
                try:
                    outcome["before"] = self._counts()
                finally:
                    self._terminate(self._handle, 1)
            elif process.poll() is None:
                # An assignment failure leaves only the launcher at the unopened stdin gate.
                process.kill()
            outcome["rootExitCode"] = process.wait(timeout=max(0, deadline - monotonic()))
            if self._assigned:
                outcome["after"] = self._counts()
                while outcome["after"]["active"] and monotonic() < deadline:
                    sleep(min(0.01, max(0, deadline - monotonic())))
                    outcome["after"] = self._counts()
                if outcome["after"]["active"]:
                    outcome["errors"].append("fixture_job_still_active")
        except (OSError, subprocess.TimeoutExpired) as error:
            outcome["errors"].append(f"fixture_job_cleanup:{type(error).__name__}")
        try:
            process.stdin.close()
        except OSError as error:
            outcome["errors"].append(f"fixture_stdin_close:{type(error).__name__}")
        return outcome


def main():
    from threading import Event

    case, = sys.argv[1:]
    if case == "descendant":
        Event().wait(60)
        return
    if sys.stdin.buffer.read(1) != b"1":
        raise SystemExit("Fixture never received its start signal")
    if case == "launcher-running":
        Event().wait(60)
    elif case == "descendant-holds-stdout":
        # The job contains this child even after the launcher exits. Only stdout is shared.
        subprocess.Popen(
            [sys.executable, "-I", "-B", __file__, "descendant"],
            stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=subprocess.DEVNULL,
            close_fds=True, creationflags=subprocess.CREATE_NO_WINDOW,
        )
    else:
        raise SystemExit("Unrecognized launcher fixture case")


if __name__ == "__main__":
    main()
