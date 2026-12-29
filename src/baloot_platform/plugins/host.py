from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_DEFAULT_NOFILE_LIMIT = 64
_POSIX_BOOTSTRAP_SCRIPT = (
    "import os, resource, sys\n"
    "status_fd = int(sys.argv[1])\n"
    "os.set_inheritable(status_fd, False)\n"
    "def fail(prefix, exc):\n"
    "    try:\n"
    "        payload = f'{prefix}:{type(exc).__name__}:{exc}\\n'.encode('utf-8', 'replace')\n"
    "        os.write(status_fd, payload)\n"
    "    except OSError:\n"
    "        pass\n"
    "    os._exit(126)\n"
    "try:\n"
    "    sep = sys.argv.index('--', 2)\n"
    "    specs = sys.argv[2:sep]\n"
    "    cmd = sys.argv[sep + 1:]\n"
    "    if not cmd:\n"
    "        raise ValueError('plugin command is required')\n"
    "    inf = resource.RLIM_INFINITY\n"
    "    for spec in specs:\n"
    "        name, raw_soft, raw_hard = spec.split(':', 2)\n"
    "        req_soft = int(raw_soft)\n"
    "        req_hard = int(raw_hard)\n"
    "        if req_soft < 0 or req_hard < req_soft:\n"
    "            raise ValueError(f'invalid resource limit for {name}')\n"
    "        limit_id = getattr(resource, name)\n"
    "        _, current_hard = resource.getrlimit(limit_id)\n"
    "        if current_hard != inf:\n"
    "            if current_hard < 0:\n"
    "                raise ValueError(f'invalid OS hard limit for {name}')\n"
    "            hard = min(req_hard, current_hard)\n"
    "            soft = min(req_soft, hard)\n"
    "        else:\n"
    "            soft, hard = req_soft, req_hard\n"
    "        resource.setrlimit(limit_id, (soft, hard))\n"
    "except Exception as exc:\n"
    "    fail('LIMIT', exc)\n"
    "try:\n"
    "    os.write(status_fd, b'READY\\n')\n"
    "except OSError:\n"
    "    os._exit(126)\n"
    "try:\n"
    "    os.execvp(cmd[0], cmd)\n"
    "except Exception as exc:\n"
    "    fail('EXEC', exc)\n"
)


@dataclass(frozen=True, slots=True)
class PluginHostPolicy:
    timeout_seconds: float
    maximum_response_bytes: int
    maximum_memory_mb: int
    maximum_cpu_seconds: int
    allow_network: bool
    allow_filesystem: bool
    maximum_stderr_bytes: int


def _clamp_rlimit(
    requested_soft: int,
    requested_hard: int,
    current_hard: int,
    *,
    infinity: int,
) -> tuple[int, int]:
    if requested_soft < 0 or requested_hard < requested_soft:
        raise ValueError(
            f"invalid requested resource limit ({requested_soft}, {requested_hard})"
        )
    if current_hard != infinity:
        if current_hard < 0:
            raise ValueError(f"invalid OS hard resource limit: {current_hard}")
        hard = min(requested_hard, current_hard)
        soft = min(requested_soft, hard)
        return soft, hard
    return requested_soft, requested_hard


def _posix_resource_limits(
    policy: PluginHostPolicy,
) -> tuple[tuple[str, int, int], ...]:
    if int(policy.maximum_memory_mb) < 1:
        raise ValueError("plugin maximum memory MiB must be positive")
    if int(policy.maximum_cpu_seconds) < 1:
        raise ValueError("plugin maximum CPU seconds must be positive")
    memory = max(64, int(policy.maximum_memory_mb)) * 1024 * 1024
    cpu = max(1, int(policy.maximum_cpu_seconds))
    return (
        ("RLIMIT_AS", memory, memory),
        ("RLIMIT_CPU", cpu, cpu + 1),
        ("RLIMIT_NOFILE", _DEFAULT_NOFILE_LIMIT, _DEFAULT_NOFILE_LIMIT),
    )


def _apply_posix_rlimits(
    policy: PluginHostPolicy,
    *,
    resource_module: Any | None = None,
) -> dict[str, tuple[int, int]]:
    if resource_module is None:
        import resource as resource_module
    applied: dict[str, tuple[int, int]] = {}
    for name, req_soft, req_hard in _posix_resource_limits(policy):
        try:
            limit_id = getattr(resource_module, name)
            _, current_hard = resource_module.getrlimit(limit_id)
            soft, hard = _clamp_rlimit(
                req_soft,
                req_hard,
                current_hard,
                infinity=resource_module.RLIM_INFINITY,
            )
            resource_module.setrlimit(limit_id, (soft, hard))
            applied[name] = (soft, hard)
        except Exception as exc:
            raise RuntimeError(
                f"failed to enforce plugin host resource limit {name}: {exc}"
            ) from exc
    return applied


def _build_posix_bootstrap_command(
    command: list[str],
    *,
    limits: tuple[tuple[str, int, int], ...],
    status_fd: int,
) -> list[str]:
    specs = [f"{name}:{soft}:{hard}" for name, soft, hard in limits]
    return [
        sys.executable,
        "-I",
        "-S",
        "-c",
        _POSIX_BOOTSTRAP_SCRIPT,
        str(status_fd),
        *specs,
        "--",
        *command,
    ]


def _read_bootstrap_status(fd: int, *, timeout_seconds: float) -> bytes:
    selector = selectors.DefaultSelector()
    selector.register(fd, selectors.EVENT_READ)
    deadline = time.monotonic() + max(0.05, float(timeout_seconds))
    value = bytearray()
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    "plugin host bootstrap timed out before confirming resource limits"
                )
            ready = selector.select(remaining)
            if not ready:
                raise TimeoutError(
                    "plugin host bootstrap timed out before confirming resource limits"
                )
            chunk = os.read(fd, 4096)
            if not chunk:
                return bytes(value)
            value.extend(chunk)
            if len(value) > 16_384:
                return bytes(value[:16_384])
    finally:
        selector.close()


def _raise_bootstrap_error(status: bytes, stderr_snippet: str) -> None:
    text = status.decode("utf-8", errors="replace").strip()
    if text.startswith("LIMIT:"):
        detail = text[len("LIMIT:") :]
        raise RuntimeError(f"failed to enforce plugin host resource limits: {detail}")
    if text.startswith("READY\nEXEC:"):
        detail = text[len("READY\nEXEC:") :]
        exc_name, _, message = detail.partition(":")
        if exc_name == "FileNotFoundError":
            raise FileNotFoundError(message or detail)
        if exc_name == "PermissionError":
            raise PermissionError(message or detail)
        raise RuntimeError(f"failed to execute plugin command: {detail}")
    suffix = f": {stderr_snippet[-1000:]}" if stderr_snippet else ""
    if text:
        raise RuntimeError(
            f"plugin host bootstrap failed with unexpected status {text!r}{suffix}"
        )
    raise RuntimeError(
        f"plugin host bootstrap exited before confirming resource limits{suffix}"
    )


class SubprocessPluginHost:
    """Bounded JSON-RPC sidecar host with continuous stderr drainage."""

    def __init__(
        self,
        command: list[str],
        *,
        policy: PluginHostPolicy,
        environment: dict[str, str] | None = None,
    ):
        if not command:
            raise ValueError("plugin command is required")
        self.command = list(command)
        self.policy = policy
        limits = _posix_resource_limits(self.policy)
        clean_env = {
            "PATH": os.environ.get("PATH", ""),
            "LANG": "C.UTF-8",
            "PYTHONUNBUFFERED": "1",
            "BALOOT_PLUGIN_NETWORK": "1" if self.policy.allow_network else "0",
            "BALOOT_PLUGIN_FILESYSTEM": "1" if self.policy.allow_filesystem else "0",
        }
        clean_env.update(environment or {})
        if os.name == "posix":
            err_r, err_w = os.pipe()
            err_w_closed = False
            try:
                os.set_inheritable(err_r, False)
                os.set_inheritable(err_w, True)
                bootstrap_cmd = _build_posix_bootstrap_command(
                    self.command,
                    limits=limits,
                    status_fd=err_w,
                )
                self.process = subprocess.Popen(
                    bootstrap_cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    bufsize=0,
                    env=clean_env,
                    start_new_session=True,
                    umask=0o077,
                    pass_fds=(err_w,),
                )
                os.close(err_w)
                err_w_closed = True
                try:
                    status = _read_bootstrap_status(
                        err_r,
                        timeout_seconds=min(
                            30.0, max(5.0, float(self.policy.timeout_seconds))
                        ),
                    )
                except BaseException:
                    self._terminate()
                    self._close_pipes()
                    raise
            finally:
                if not err_w_closed:
                    os.close(err_w)
                os.close(err_r)
            if status != b"READY\n":
                self._terminate()
                stderr_snippet = self._read_exited_stderr()
                self._close_pipes()
                _raise_bootstrap_error(status, stderr_snippet)
        else:
            self.process = subprocess.Popen(
                self.command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                env=clean_env,
                start_new_session=True,
            )
        self._lock = threading.RLock()
        self._sequence = 0
        self._stderr: deque[bytes] = deque()
        self._stderr_size = 0
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr,
            name=f"plugin-stderr-{self.process.pid}",
            daemon=True,
        )
        self._stderr_thread.start()

    def _drain_stderr(self) -> None:
        if self.process.stderr is None:
            return
        while True:
            try:
                chunk = self.process.stderr.read(4096)
            except (OSError, ValueError):
                return
            if not chunk:
                return
            self._stderr.append(bytes(chunk))
            self._stderr_size += len(chunk)
            while self._stderr_size > self.policy.maximum_stderr_bytes and self._stderr:
                self._stderr_size -= len(self._stderr.popleft())

    def _read_exited_stderr(self) -> str:
        if self.process.stderr is None:
            return ""
        try:
            limit = min(4096, max(1024, int(self.policy.maximum_stderr_bytes)))
            return self.process.stderr.read(limit).decode("utf-8", errors="replace")
        except (OSError, ValueError):
            return ""

    def _close_pipes(self) -> None:
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def stderr_tail(self) -> str:
        return b"".join(self._stderr).decode("utf-8", errors="replace")

    def _terminate(self) -> None:
        if self.process.poll() is not None:
            return
        try:
            if os.name == "posix":
                os.killpg(self.process.pid, signal.SIGTERM)
            else:
                self.process.terminate()
            self.process.wait(timeout=1.5)
        except (OSError, subprocess.TimeoutExpired):
            with suppress(OSError, subprocess.TimeoutExpired):
                if os.name == "posix":
                    os.killpg(self.process.pid, signal.SIGKILL)
                else:
                    self.process.kill()
                self.process.wait(timeout=1.5)

    def _read_line(self) -> bytes:
        assert self.process.stdout is not None
        if os.name == "nt":
            return self._read_line_windows()
        selector = selectors.DefaultSelector(); selector.register(self.process.stdout, selectors.EVENT_READ)
        deadline = time.monotonic() + max(0.05, float(self.policy.timeout_seconds)); value = bytearray()
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0: self._terminate(); raise TimeoutError("plugin response timed out")
                ready = selector.select(remaining)
                if not ready: self._terminate(); raise TimeoutError("plugin response timed out")
                chunk = os.read(self.process.stdout.fileno(), min(65536, self.policy.maximum_response_bytes + 1 - len(value)))
                if not chunk: raise RuntimeError(f"plugin process closed its response stream: {self.stderr_tail()[-1000:]}")
                value.extend(chunk)
                if len(value) > self.policy.maximum_response_bytes: self._terminate(); raise RuntimeError("plugin response exceeds configured limit")
                newline = value.find(b"\n")
                if newline >= 0:
                    if value[newline + 1:].strip(): self._terminate(); raise RuntimeError("plugin emitted more than one response frame")
                    return bytes(value[:newline])
        finally: selector.close()

    def _read_line_windows(self) -> bytes:
        """Read a bounded response from a Windows pipe without socket selectors."""

        import ctypes
        import msvcrt

        assert self.process.stdout is not None
        handle = msvcrt.get_osfhandle(self.process.stdout.fileno())
        deadline = time.monotonic() + max(0.05, float(self.policy.timeout_seconds))
        value = bytearray()
        available = ctypes.c_ulong(0)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._terminate()
                raise TimeoutError("plugin response timed out")
            ok = ctypes.windll.kernel32.PeekNamedPipe(
                handle, None, 0, None, ctypes.byref(available), None
            )
            if not ok:
                if self.process.poll() is not None:
                    raise RuntimeError(
                        f"plugin process closed its response stream: {self.stderr_tail()[-1000:]}"
                    )
                raise OSError(ctypes.get_last_error(), "unable to inspect plugin response pipe")
            if available.value == 0:
                if self.process.poll() is not None:
                    raise RuntimeError(
                        f"plugin process closed its response stream: {self.stderr_tail()[-1000:]}"
                    )
                time.sleep(min(0.01, remaining))
                continue
            capacity = self.policy.maximum_response_bytes + 1 - len(value)
            chunk = os.read(self.process.stdout.fileno(), min(65_536, available.value, capacity))
            if not chunk:
                raise RuntimeError(
                    f"plugin process closed its response stream: {self.stderr_tail()[-1000:]}"
                )
            value.extend(chunk)
            if len(value) > self.policy.maximum_response_bytes:
                self._terminate()
                raise RuntimeError("plugin response exceeds configured limit")
            newline = value.find(b"\n")
            if newline >= 0:
                if value[newline + 1 :].strip():
                    self._terminate()
                    raise RuntimeError("plugin emitted more than one response frame")
                return bytes(value[:newline])

    def call(self, method: str, params: dict[str, Any] | None = None) -> Any:
        with self._lock:
            if self.process.poll() is not None: raise RuntimeError("plugin process is not running")
            self._sequence += 1; request = {"jsonrpc": "2.0", "id": self._sequence, "method": str(method), "params": params or {}}
            assert self.process.stdin is not None
            self.process.stdin.write(json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"); self.process.stdin.flush()
            response = json.loads(self._read_line().decode("utf-8"))
            if response.get("jsonrpc") != "2.0" or response.get("id") != self._sequence: raise RuntimeError("plugin response identity mismatch")
            if "error" in response: raise RuntimeError(str(response["error"]))
            return response.get("result")

    def health(self) -> dict[str, Any]:
        return dict(self.call("health", {}))

    def close(self) -> None:
        self._terminate()
        self._stderr_thread.join(timeout=0.5)
        self._close_pipes()
    def __enter__(self): return self
    def __exit__(self, *_args): self.close()


class WasmtimeComponentHost:
    """Deny-by-default WebAssembly Component host.

    The optional Wasmtime dependency is required only for external components.
    No WASI filesystem or network capabilities are linked by default.
    """

    def __init__(self, component: str | Path, *, policy: PluginHostPolicy):
        self.component = Path(component); self.policy = policy; self._closed = False
        if int(self.policy.maximum_cpu_seconds) < 1:
            raise ValueError("plugin maximum CPU seconds must be positive")
        if int(self.policy.maximum_memory_mb) < 1:
            raise ValueError("plugin maximum memory MiB must be positive")
        try:
            import wasmtime
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError("Wasmtime component hosting requires the optional wasmtime package") from exc
        if not self.component.is_file(): raise FileNotFoundError(self.component)
        config = wasmtime.Config(); config.consume_fuel = True; config.epoch_interruption = True
        self.engine = wasmtime.Engine(config); self.store = wasmtime.Store(self.engine)
        fuel = max(100_000, int(self.policy.maximum_cpu_seconds) * 1_000_000)
        set_fuel = getattr(self.store, "set_fuel", None)
        if set_fuel is None:
            raise RuntimeError("Wasmtime store does not support fuel limits")
        try:
            set_fuel(fuel)
        except Exception as exc:
            raise RuntimeError(f"failed to configure Wasmtime fuel limit: {exc}") from exc
        self._wasmtime = wasmtime
        # Component API support varies by package release. Instantiate only
        # through a statically typed adapter; no WASI capabilities are granted.
        if not hasattr(wasmtime, "Component"):
            raise RuntimeError("installed Wasmtime package lacks Component Model support")
        self.instance = None

    def call(self, method: str, params: dict[str, Any] | None = None) -> Any:
        raise RuntimeError("component must be bound to the versioned Baloot WIT world before invocation")
    def close(self) -> None: self._closed = True
    def __enter__(self): return self
    def __exit__(self, *_args): self.close()
