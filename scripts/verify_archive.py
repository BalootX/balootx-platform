#!/usr/bin/env python3
"""Verify the exact current repository archive in a clean workspace."""
from __future__ import annotations

import argparse
import base64
import hashlib
from importlib.metadata import version
import json
import os
import platform
import signal
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

try:
    from scripts.run_isolated_pytest import expected_skip_phases, validate_execution
    from scripts.windows_pytest import windows_inventory, windows_routes
except ModuleNotFoundError:
    from run_isolated_pytest import expected_skip_phases, validate_execution
    from windows_pytest import windows_inventory, windows_routes


MAX_UNCOMPRESSED_BYTES = 4 * 1024 * 1024 * 1024
ARCHIVE_PYTHON_FILE_TIMEOUT_SECONDS = 1200
ARCHIVE_LONG_PYTHON_FILE_TIMEOUT_SECONDS = 3600
ARCHIVE_NODE_TIMEOUT_SECONDS = 600
ARCHIVE_NATIVE_TIMEOUT_SECONDS = 600
SOURCE_ONLY_FILES = {"tests/test_performance_evidence.py", "tests/test_security_report.py"}
SOURCE_ONLY_NODES = {
    "tests/test_repository_structure.py::test_runtime_and_build_directories_are_not_tracked",
    "tests/test_repository_structure.py::test_workspace_root_is_the_repository_root",
}
TEST_INVENTORY = "release/test-inventory.json"
PYTEST_CONFIG = "pyproject.toml"
ARCHIVE_LONG_PYTHON_FILES = {
    "test_research_audit_trace_service.py",
    "test_research_audit_trace_service_conflict.py",
    "test_research_audit_trace_service_qualification.py",
    "test_research_audit_trace_service_retained.py",
    "test_research_audit_trace_service_retry.py",
    "test_research_audit_trace_service_submission.py",
    "test_research_foundry.py",
    "test_research_sharding.py",
    "test_research_strategic_play.py",
}


class ArchiveVerificationError(RuntimeError):
    pass


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _verify_packaged_security(
    clean_root: Path,
    manifest: dict[str, Any],
) -> dict[str, Any]:
    try:
        from scripts.generate_security_report import verify_packaged
    except ModuleNotFoundError:
        from generate_security_report import verify_packaged

    relative = "release/security-report.json"
    files = manifest.get("files")
    source = manifest.get("source")
    if not isinstance(files, dict) or relative not in files:
        raise ArchiveVerificationError(
            "archive source manifest omits the required security report"
        )
    if not isinstance(source, dict):
        raise ArchiveVerificationError(
            "archive source manifest omits its canonical source identity"
        )
    path = clean_root / relative
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("security report must be a JSON object")
        verify_packaged(value, root=clean_root, source_identity=source)
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ArchiveVerificationError(
            "archive security report is stale or invalid"
        ) from exc
    return {
        "name": "security-evidence",
        "status": "passed",
        "binding": source.get("binding"),
        "evidenceSha256": value.get("evidenceSha256"),
    }


def _verify_packaged_wheel(
    clean_root: Path,
    manifest: dict[str, Any],
) -> dict[str, Any]:
    relative = "release/wheel-reproducibility.json"
    files = manifest.get("files")
    source = manifest.get("source")
    if not isinstance(files, dict) or relative not in files:
        raise ArchiveVerificationError(
            "archive source manifest omits wheel reproducibility evidence"
        )
    try:
        value = json.loads((clean_root / relative).read_text(encoding="utf-8"))
        wheel_relative = value["wheel"]
        wheel_path = PurePosixPath(wheel_relative)
        builds = value["builds"]
        if (
            not isinstance(source, dict)
            or value.get("source") != source
            or value.get("status") != "passed"
            or value.get("byteIdentical") is not True
            or not isinstance(wheel_relative, str)
            or wheel_path.is_absolute()
            or ".." in wheel_path.parts
            or wheel_path.as_posix() != wheel_relative
            or wheel_relative not in files
            or not isinstance(builds, list)
            or len(builds) != 2
            or builds[0] != builds[1]
        ):
            raise ValueError("wheel evidence contract drifted")
        wheel = clean_root.joinpath(*wheel_path.parts)
        if (
            not wheel.is_file()
            or wheel.stat().st_size != builds[0]["bytes"]
            or sha256(wheel) != builds[0]["sha256"]
        ):
            raise ValueError("wheel artifact identity drifted")
    except (KeyError, OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ArchiveVerificationError(
            "archive wheel evidence is stale or invalid"
        ) from exc
    return {
        "name": "wheel-source-binding",
        "status": "passed",
        "wheel": wheel_relative,
        "sha256": builds[0]["sha256"],
    }


def _native_tool(name: str) -> str:
    available = shutil.which(name)
    if available:
        return available
    if os.name == "nt":
        program_files = os.environ.get("ProgramFiles(x86)")
        if program_files:
            vswhere = Path(program_files) / "Microsoft Visual Studio/Installer/vswhere.exe"
            if vswhere.is_file():
                discovered = subprocess.run(
                    [
                        str(vswhere),
                        "-latest",
                        "-products",
                        "*",
                        "-find",
                        f"Common7\\IDE\\CommonExtensions\\Microsoft\\CMake\\CMake\\bin\\{name}.exe",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                for value in discovered.stdout.splitlines():
                    candidate = Path(value.strip())
                    if candidate.is_file():
                        return str(candidate)
    raise ArchiveVerificationError(f"required native build tool is unavailable: {name}")


def _member_path(info: zipfile.ZipInfo) -> PurePosixPath:
    raw = getattr(info, "orig_filename", info.filename)
    if not raw or "\x00" in raw or "\\" in raw:
        raise ArchiveVerificationError(f"unsafe archive entry: {raw!r}")
    member = PurePosixPath(raw)
    if member.is_absolute() or any(part in {"", ".", ".."} for part in member.parts):
        raise ArchiveVerificationError(f"unsafe archive path: {raw!r}")
    if member.parts and ":" in member.parts[0]:
        raise ArchiveVerificationError(f"drive-qualified archive entry: {raw!r}")
    mode = (info.external_attr >> 16) & 0xFFFF
    if mode and stat.S_ISLNK(mode):
        raise ArchiveVerificationError(f"archive links are forbidden: {raw!r}")
    if stat.S_IFMT(mode) not in {0, stat.S_IFREG, stat.S_IFDIR}:
        raise ArchiveVerificationError(f"archive special file is forbidden: {raw!r}")
    if info.flag_bits & 0x1:
        raise ArchiveVerificationError(f"encrypted archive entry is forbidden: {raw!r}")
    return member


def extract_safely(archive: zipfile.ZipFile, destination: Path) -> None:
    members: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []
    seen: set[str] = set()
    total = 0
    for info in archive.infolist():
        member = _member_path(info)
        normalized = member.as_posix().rstrip("/").casefold()
        if normalized in seen:
            raise ArchiveVerificationError(f"duplicate archive entry: {info.filename}")
        seen.add(normalized)
        total += int(info.file_size)
        if total > MAX_UNCOMPRESSED_BYTES:
            raise ArchiveVerificationError("archive exceeds the extraction budget")
        members.append((info, member))
    if archive.testzip() is not None:
        raise ArchiveVerificationError("archive CRC validation failed")
    root = destination.resolve(strict=True)
    for info, member in members:
        target = destination.joinpath(*member.parts)
        resolved = target.resolve(strict=False)
        if resolved != root and root not in resolved.parents:
            raise ArchiveVerificationError(f"archive entry escapes workspace: {member}")
        if info.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(info) as source, target.open("wb") as output:
            shutil.copyfileobj(source, output, length=1024 * 1024)


def _run_complete(
    name: str,
    command: list[str],
    *,
    cwd: Path,
    environment: dict[str, str],
    timeout: int,
) -> dict[str, Any]:
    """Run one bounded check and return its evidence instead of failing early."""
    merged = {**os.environ, **environment}
    started = time.perf_counter()
    process = subprocess.Popen(
        command,
        cwd=cwd,
        env=merged,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=os.name != "nt",
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
        return {
            "name": name,
            "status": "passed" if process.returncode == 0 else "failed",
            "returnCode": process.returncode,
            "timedOut": False,
            "durationSeconds": round(time.perf_counter() - started, 3),
            "stdout": stdout[-20000:],
            "stderr": stderr[-20000:],
        }
    except subprocess.TimeoutExpired:
        cleanup_errors: list[str] = []
        tree_termination_succeeded = False
        if os.name == "nt":
            # Popen.kill() terminates only the direct process on Windows. Archive
            # tests legitimately create ProcessPool workers, and abandoning those
            # descendants can poison every later Python launch in the same wave.
            # Kill the still-live parent and its owned descendants as one tree.
            try:
                cleanup = subprocess.run(
                    ["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                    check=False,
                    text=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=30,
                )
                tree_termination_succeeded = cleanup.returncode == 0
                if not tree_termination_succeeded:
                    cleanup_errors.append(
                        f"taskkill_return_code:{cleanup.returncode}"
                    )
            except (OSError, subprocess.TimeoutExpired) as exc:
                cleanup_errors.append(f"taskkill:{type(exc).__name__}")
                process.kill()
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
                tree_termination_succeeded = True
            except OSError as exc:
                cleanup_errors.append(f"killpg:{type(exc).__name__}")
                process.kill()
        try:
            stdout, stderr = process.communicate(timeout=30)
        except subprocess.TimeoutExpired as cleanup_timeout:
            cleanup_errors.append("communicate:TimeoutExpired")
            process.kill()
            stdout = cleanup_timeout.stdout or ""
            stderr = cleanup_timeout.stderr or ""
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
        direct_process_exited = process.poll() is not None
        if not direct_process_exited:
            cleanup_errors.append("direct_process_still_running")
        return {
            "name": name,
            "status": "failed",
            "returnCode": 124,
            "timedOut": True,
            "durationSeconds": round(time.perf_counter() - started, 3),
            "stdout": stdout[-20000:],
            "stderr": stderr[-20000:],
            "cleanupComplete": (
                tree_termination_succeeded
                and direct_process_exited
                and not cleanup_errors
            ),
            "cleanupErrors": cleanup_errors,
        }


def archive_python_plan(manifest: dict, inventory_bytes: bytes) -> dict[str, list[str]]:
    if hashlib.sha256(inventory_bytes).hexdigest() != manifest["files"][TEST_INVENTORY]["sha256"]:
        raise ValueError("archive test inventory digest differs from its source manifest")
    inventory = json.loads(inventory_bytes)
    files = {
        name for name in manifest["files"]
        if PurePosixPath(name).parent == PurePosixPath("tests")
        and PurePosixPath(name).match("test_*.py")
    }
    nodes = inventory["nodeIds"]
    if not isinstance(nodes, list) or not nodes or any(not isinstance(node, str) for node in nodes):
        raise ValueError("archive test inventory must contain node IDs")
    plan: dict[str, list[str]] = {path: [] for path in sorted(files)}
    for node in nodes:
        file, _, test = node.partition("::")
        if file not in plan or not test:
            raise ValueError(f"unexpected node in archive test inventory: {node}")
        plan[file].append(node)
    if (
        nodes != sorted(set(nodes))
        or not SOURCE_ONLY_NODES <= set(nodes)
        or not SOURCE_ONLY_FILES <= files
        or any(not file_nodes for file_nodes in plan.values())
    ):
        raise ValueError("archive test inventory does not cover the exact test files and nodes")
    return {file: nodes for file, nodes in plan.items() if file not in SOURCE_ONLY_FILES}


def archive_python_binding(manifest: dict, manifest_sha: str, archive_sha: str) -> dict:
    return {
        "archiveSha256": archive_sha,
        "sourceManifestSha256": manifest_sha,
        "revision": manifest["source"]["revision"],
        "tree": manifest["source"]["tree"],
        "pytestConfigSha256": manifest["files"][PYTEST_CONFIG]["sha256"],
    }


def _archive_skip_phases(root: Path, files: set[str], system: str) -> dict:
    available = files | SOURCE_ONLY_FILES
    allowed = expected_skip_phases(available, policy=root / "ci/expected-pytest-skips.txt")
    if system == "nt":
        allowed.update(expected_skip_phases(
            available, policy=root / "ci/expected-archive-windows-pytest-skips.txt",
        ))
    return allowed


def _windows_archive_plan(root: Path, plan: dict[str, list[str]], system: str) -> dict[str, list[str]]:
    _, dedicated = windows_inventory(root)
    if system != "nt":
        return {file: nodes for file, nodes in plan.items() if file not in dedicated}
    capped_only = set()
    for file in plan.keys() & dedicated:
        selectors = _windows_archive_selectors(root, file, system)
        if all(node.split("[", 1)[0] in selectors for node in plan[file]):
            capped_only.add(file)
    return {file: nodes for file, nodes in plan.items() if file not in capped_only}


def _windows_archive_selectors(root: Path, file: str, system: str) -> set[str]:
    routes, _ = windows_routes(root, file)
    return {node for node, profile in routes.items() if system != "nt" or profile == "capped-windows"}


def _validate_archive_file(result: dict, nodes: list[str], allowed: dict, routes=()) -> None:
    if result.get("returnCode") != 0:
        raise ValueError("archive pytest process did not exit successfully")
    execution = result["execution"]
    deselected = SOURCE_ONLY_NODES.intersection(nodes) | {node for node in nodes if node.split("[", 1)[0] in routes}
    selected = set(nodes) - deselected
    if (execution["exitstatus"] != 0 or not selected
            or sorted(execution["collected"]) != sorted(selected)):
        raise ValueError("archive pytest collection differs from the packaged inventory")
    validate_execution(execution, allowed, expected_deselections=deselected)


def validate_archive_python_check(
    check: dict, plan: dict[str, list[str]], binding: dict, root: Path, clean_root: str | None,
) -> None:
    if (
        check.get("phaseReceiptsVersion") != 1
        or check.get("source") != binding
        or check.get("status") != "passed"
        or not clean_root
        or check.get("cleanRoot") != clean_root
    ):
        raise ValueError("archive Python phase evidence is stale or missing")
    tools = check.get("tools")
    if (
        not isinstance(tools, dict)
        or tools.get("os") not in {"posix", "nt"}
        or any(not isinstance(tools.get(name), str) or not tools[name] for name in ("python", "pytest"))
    ):
        raise ValueError("archive Python tool versions are missing")
    results = check["results"]
    available = set(plan)
    plan = _windows_archive_plan(root, plan, tools["os"])
    if [result["path"] for result in results] != list(plan):
        raise ValueError("archive Python phase receipts do not cover the selected files")
    allowed = _archive_skip_phases(root, available, tools["os"])
    for result in results:
        if result.get("status") != "passed":
            raise ValueError(f"archive Python file did not pass: {result['path']}")
        path = result["path"]
        _validate_archive_file(result, plan[path], allowed, _windows_archive_selectors(root, path, tools["os"]))


def _run_archive_python_files(
    clean_root: Path,
    parent: Path,
    native_library: Path,
    plan: dict[str, list[str]],
    binding: dict,
) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    started = time.perf_counter()
    allowed = _archive_skip_phases(clean_root, set(plan), os.name)
    plan = _windows_archive_plan(clean_root, plan, os.name)
    for index, (relative_test, nodes) in enumerate(plan.items()):
        routes = _windows_archive_selectors(clean_root, relative_test, os.name)
        test_file = Path(relative_test)
        runtime = parent / "python-file-runtimes" / f"{index:03d}-{test_file.stem}"
        runtime.mkdir(parents=True, exist_ok=False)
        receipt = runtime / "execution.json"
        timeout = (
            ARCHIVE_LONG_PYTHON_FILE_TIMEOUT_SECONDS
            if test_file.name in ARCHIVE_LONG_PYTHON_FILES
            else ARCHIVE_PYTHON_FILE_TIMEOUT_SECONDS
        )
        command = [
            sys.executable,
            "-B",
            str(clean_root / "scripts/run_archive_pytest_file.py"),
            "--diagnostic-after-seconds",
            str(max(1, timeout - 30)),
            "--",
            "-q",
            "-c",
            PYTEST_CONFIG,
            "--override-ini=addopts=",
            "-p",
            "scripts.run_heavy_pytest",
            "-p",
            "no:cacheprovider",
            relative_test,
            *(f"--deselect={node}" for node in sorted(SOURCE_ONLY_NODES.intersection(nodes))),
            *(f"--deselect={node}" for node in sorted(routes)),
        ]
        environment = {
            "PYTHONPATH": os.pathsep.join(
                (
                    str(clean_root),
                    str(clean_root / "src"),
                    str(clean_root / "sdk/python"),
                )
            ),
            "BALOOT_ROOT": str(clean_root),
            "BALOOT_DATA_DIR": str(runtime),
            "BALOOT_RUNTIME": str(runtime),
            "BALOOT_OUTPUTS": str(runtime / "outputs"),
            "BALOOT_CI_NODE_RECEIPT": str(receipt),
            "BALOOT_PYTEST_FILE_BUDGET": "0",
            "SOURCE_DATE_EPOCH": "315532800",
            "OMP_NUM_THREADS": "1",
            "OPENBLAS_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
            "NUMEXPR_NUM_THREADS": "1",
            "BLIS_NUM_THREADS": "1",
            "VECLIB_MAXIMUM_THREADS": "1",
            "ORTOOLS_NUM_THREADS": "1",
            "BALOOT_NATIVE_LIBRARY": str(native_library),
        }
        result = _run_complete(
            test_file.name,
            command,
            cwd=clean_root,
            environment=environment,
            timeout=timeout,
        )
        result["path"] = relative_test
        if result["status"] == "passed":
            try:
                result["execution"] = json.loads(receipt.read_bytes())
                _validate_archive_file(result, nodes, allowed, routes)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                result.update(status="failed", receiptError=str(exc))
        results.append(result)
    passed = sum(result["status"] == "passed" for result in results)
    return {
        "name": "archive-python-files",
        "status": "passed" if passed == len(results) else "failed",
        "phaseReceiptsVersion": 1,
        "source": binding,
        "cleanRoot": str(clean_root),
        "tools": {"python": platform.python_version(), "pytest": version("pytest"), "os": os.name},
        "testFiles": len(results),
        "passedTestFiles": passed,
        "failedTestFiles": len(results) - passed,
        "durationSeconds": round(time.perf_counter() - started, 3),
        "results": results,
    }


def _node_command(command: str, cwd: Path) -> list[str]:
    if os.name != "nt":
        return ["bash", "-lc", command]
    wrapper = Path(os.environ.get("BALOOT_HIDDEN_NODE_WRAPPER", ""))
    if not wrapper.is_file():
        return ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command]
    encoded = base64.b64encode(command.encode("utf-8")).decode("ascii")
    return [
        "powershell.exe",
        "-NoLogo",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(wrapper),
        "-EncodedCommand",
        encoded,
        "-WorkingDirectory",
        str(cwd),
    ]


def _node_environment() -> dict[str, str]:
    if os.name != "nt":
        return {}
    node = shutil.which("node")
    npm = shutil.which("npm.cmd")
    system_root = os.environ.get("SystemRoot")
    if not node or not npm or not system_root:
        raise ArchiveVerificationError(
            "required Windows Node or system runtime path is unavailable"
        )
    directories = (
        Path(node).parent,
        Path(npm).parent,
        Path(sys.executable).parent,
        Path(system_root) / "System32",
        Path(system_root),
        Path(system_root) / "System32/WindowsPowerShell/v1.0",
    )
    return {
        "PATH": os.pathsep.join(
            dict.fromkeys(str(path) for path in directories)
        )
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("archive")
    parser.add_argument("--output", required=True)
    parser.add_argument("--workspace")
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args()
    archive_path = Path(args.archive).resolve()
    report_path = Path(args.output).resolve()
    workspace = Path(args.workspace).resolve() if args.workspace else Path(tempfile.gettempdir())
    workspace.mkdir(parents=True, exist_ok=True)
    parent = Path(tempfile.mkdtemp(prefix="baloot-release-verify-", dir=workspace))
    checks: list[dict[str, Any]] = []
    clean_root: Path | None = None
    native_build: Path | None = None
    archive_sha: str | None = None
    try:
        with archive_path.open("rb") as archive_stream:
            archive_sha = hashlib.file_digest(archive_stream, "sha256").hexdigest()
            archive_stream.seek(0)
            with zipfile.ZipFile(archive_stream) as archive:
                extract_safely(archive, parent)
        roots = [path for path in parent.iterdir() if path.is_dir()]
        if len(roots) != 1:
            raise ArchiveVerificationError("archive must contain one repository root")
        clean_root = roots[0]
        manifest_path = clean_root / "release/source-manifest.json"
        manifest_bytes = manifest_path.read_bytes()
        manifest = json.loads(manifest_bytes)
        manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
        extracted_files = {
            path.relative_to(clean_root).as_posix()
            for path in clean_root.rglob("*") if path.is_file() and path != manifest_path
        }
        if extracted_files != manifest["files"].keys():
            raise ArchiveVerificationError("archive files differ from the source manifest")
        for relative, metadata in manifest["files"].items():
            path = clean_root / relative
            if (
                not path.is_file()
                or path.stat().st_size != metadata["bytes"]
                or sha256(path) != metadata["sha256"]
            ):
                raise ArchiveVerificationError(f"source manifest mismatch: {relative}")
        checks.append(
            {"name": "source-manifest", "status": "passed", "files": manifest["fileCount"]}
        )
        checks.append(_verify_packaged_security(clean_root, manifest))
        checks.append(_verify_packaged_wheel(clean_root, manifest))
        from baloot_platform.video.media_validation import media_tool

        for name in ("ffmpeg", "ffprobe"):
            tool = media_tool(clean_root, name, system_only=True)
            result = _run_complete(
                f"archive-{name}", [str(tool), "-version"], cwd=clean_root, environment={}, timeout=15,
            )
            checks.append(result)
            if result["status"] != "passed":
                raise ArchiveVerificationError(f"archive {name} preflight failed")
        python_plan = archive_python_plan(manifest, (clean_root / TEST_INVENTORY).read_bytes())
        python_binding = archive_python_binding(manifest, manifest_sha, archive_sha)
        native_build_parent = (
            Path(os.environ["LOCALAPPDATA"]) / "BalootPlatform/native-verification"
            if os.name == "nt" and os.environ.get("LOCALAPPDATA")
            else Path(tempfile.gettempdir())
        )
        native_build_parent.mkdir(parents=True, exist_ok=True)
        native_build = Path(
            tempfile.mkdtemp(prefix="baloot-native-", dir=native_build_parent)
        )
        cmake = _native_tool("cmake")
        ctest = _native_tool("ctest")
        native_checks = (
            (
                "native-release-configure",
                [
                    cmake,
                    "-S",
                    "native",
                    "-B",
                    str(native_build),
                    "-DCMAKE_BUILD_TYPE=Release",
                ],
            ),
            (
                "native-release-build",
                [
                    cmake,
                    "--build",
                    str(native_build),
                    "--config",
                    "Release",
                    "--parallel",
                    "1",
                ],
            ),
            (
                "native-release-test",
                [
                    ctest,
                    "--test-dir",
                    str(native_build),
                    "-C",
                    "Release",
                    "--output-on-failure",
                    "--timeout",
                    "150",
                ],
            ),
        )
        for name, command in native_checks:
            result = _run_complete(
                name,
                command,
                cwd=clean_root,
                environment={"CMAKE_BUILD_PARALLEL_LEVEL": "1"},
                timeout=ARCHIVE_NATIVE_TIMEOUT_SECONDS,
            )
            checks.append(result)
            if result["status"] != "passed":
                raise ArchiveVerificationError(
                    f"archive native check failed: {json.dumps(result, ensure_ascii=False, sort_keys=True)}"
                )
        native_library = (
            native_build / "Release/baloot_native.dll"
            if os.name == "nt"
            else native_build / (
                "libbaloot_native.dylib"
                if sys.platform == "darwin"
                else "libbaloot_native.so"
            )
        )
        if not native_library.is_file():
            raise ArchiveVerificationError(
                f"archive native library is missing after build: {native_library}"
            )
        native_runtime = parent / "native-preflight-runtime"
        native_environment = {
            "PYTHONPATH": os.pathsep.join(
                (
                    str(clean_root),
                    str(clean_root / "src"),
                    str(clean_root / "sdk/python"),
                )
            ),
            "BALOOT_ROOT": str(clean_root),
            "BALOOT_DATA_DIR": str(native_runtime),
            "BALOOT_RUNTIME": str(native_runtime),
            "BALOOT_OUTPUTS": str(native_runtime / "outputs"),
            "BALOOT_NATIVE_LIBRARY": str(native_library),
        }
        native_preflight = _run_complete(
            "native-backend-preflight",
            [
                sys.executable,
                "-B",
                "-c",
                (
                    "from baloot_platform.service.container import build_container; "
                    "container = build_container(); "
                    "backend = container.research.analyzers['screening'].exact_search_backend; "
                    "actual = None if backend is None else backend.descriptor.id; "
                    "container.shutdown(); "
                    "assert actual == 'native_exact_v3_python_fallback_v1', actual; "
                    "print(actual)"
                ),
            ],
            cwd=clean_root,
            environment=native_environment,
            timeout=ARCHIVE_NATIVE_TIMEOUT_SECONDS,
        )
        checks.append(native_preflight)
        if native_preflight["status"] != "passed":
            raise ArchiveVerificationError(
                "archive native backend preflight failed: "
                + json.dumps(native_preflight, ensure_ascii=False, sort_keys=True)
            )
        remotion = clean_root / "src/baloot_platform/video/remotion"
        foundry = clean_root / "src/baloot_platform/service/foundry_dashboard"
        node_checks = (
            (
                "remotion-install-and-typecheck",
                remotion,
                "npm.cmd ci --ignore-scripts --prefer-offline --no-audit --no-fund; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; npm.cmd run typecheck"
                if os.name == "nt"
                else "npm ci --ignore-scripts --prefer-offline --no-audit --no-fund && npm run typecheck",
            ),
            (
                "foundry-install-and-check",
                foundry,
                "npm.cmd ci --ignore-scripts --prefer-offline --no-audit --no-fund; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; npm.cmd run check"
                if os.name == "nt"
                else "npm ci --ignore-scripts --prefer-offline --no-audit --no-fund && npm run check",
            ),
            (
                "foundry-research-tests",
                foundry,
                "npm.cmd run test:research"
                if os.name == "nt"
                else "npm run test:research",
            ),
        )
        node_environment = _node_environment()
        node_failures: list[dict[str, Any]] = []
        for name, directory, command in node_checks:
            result = _run_complete(
                name,
                _node_command(command, directory),
                cwd=directory,
                environment=node_environment,
                timeout=ARCHIVE_NODE_TIMEOUT_SECONDS,
            )
            checks.append(result)
            if result["status"] != "passed":
                node_failures.append(result)
        if node_failures:
            raise ArchiveVerificationError(
                "archive Node checks failed: "
                + json.dumps(node_failures, ensure_ascii=False, sort_keys=True)
            )
        checks.append(
            {
                "name": "source-only-test-boundary",
                "status": "passed",
                "excluded": sorted(SOURCE_ONLY_FILES | SOURCE_ONLY_NODES),
                "reason": "These checks require Git history, which is intentionally excluded from the deterministic source archive and passed in the source-tree release gate.",
            }
        )
        python_files = _run_archive_python_files(
            clean_root,
            parent,
            native_library,
            python_plan,
            python_binding,
        )
        checks.append(python_files)
        if python_files["status"] != "passed":
            failures = [
                result
                for result in python_files["results"]
                if result["status"] != "passed"
            ]
            raise ArchiveVerificationError(
                "archive Python files failed: "
                + json.dumps(failures, ensure_ascii=False, sort_keys=True)
            )
        for relative, metadata in manifest["files"].items():
            path = clean_root / relative
            if (
                not path.is_file()
                or path.stat().st_size != metadata["bytes"]
                or sha256(path) != metadata["sha256"]
            ):
                raise ArchiveVerificationError(
                    f"post-test source manifest mismatch: {relative}"
                )
        checks.append(
            {
                "name": "post-test-source-manifest",
                "status": "passed",
                "files": manifest["fileCount"],
            }
        )
        if sha256(manifest_path) != manifest_sha or sha256(archive_path) != archive_sha:
            raise ArchiveVerificationError("archive or source manifest changed during verification")
        report = {
            "schemaVersion": 1,
            "project": "baloot-platform",
            "version": manifest["version"],
            "status": "passed",
            "archive": archive_path.name,
            "archiveSha256": archive_sha,
            "checks": checks,
            "cleanRoot": str(clean_root) if args.keep else None,
        }
    except Exception as exc:
        report = {
            "schemaVersion": 1,
            "project": "baloot-platform",
            "status": "failed",
            "archive": archive_path.name,
            "archiveSha256": archive_sha,
            "checks": checks,
            "error": {"type": type(exc).__name__, "message": str(exc)[:20000]},
            "cleanRoot": str(clean_root) if args.keep and clean_root else None,
        }
    finally:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        if not args.keep:
            shutil.rmtree(parent, ignore_errors=True)
        if native_build is not None:
            shutil.rmtree(native_build, ignore_errors=True)
    print(report_path)
    if report["status"] != "passed":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
