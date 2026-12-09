"""Run isolated Python files on four CPUs, then timing-sensitive files serially."""
from __future__ import annotations

import argparse
import ast
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
FILE_SAFETY_SECONDS = 840.0
FAST_SHARDS = 3
LANE_MARKERS = {
    "posix": {"requires_windows", "requires_capped_windows", "requires_private_inputs"},
    "nt": {"requires_posix", "requires_capped_windows", "requires_private_inputs"},
}
WINDOWS_MARKERS = {"windows": "requires_windows", "capped-windows": "requires_capped_windows"}
PRIVATE_MARKER = "requires_private_inputs"


def reject_failure_lists(root: Path) -> None:
    for path in sorted((root / "ci").rglob("*")):
        if (path.is_file() and path.suffix in {".json", ".toml", ".txt", ".yaml", ".yml"}
                and re.search(r"skip|xfail|(?:known|expected)[_-]fail|quarantine", path.stem, re.I)
                and path.relative_to(root).as_posix() != "ci/flaky-quarantine.json"):
            raise ValueError(f"CI has only one failure list: remove {path.relative_to(root)}")


def test_declarations(root: Path, file: str) -> dict[str, tuple[str, str | None]]:
    """Read the single routing prerequisite declared on each test."""
    markers = set.union(*LANE_MARKERS.values())

    def in_scope(statements, prefix):
        for statement in statements:
            if isinstance(statement, ast.ClassDef):
                yield from in_scope(statement.body, f"{prefix}{statement.name}::")
            elif isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)) and statement.name.startswith("test_"):
                node = prefix + statement.name
                routes = []
                for decorator in statement.decorator_list:
                    mark = decorator.func if isinstance(decorator, ast.Call) else decorator
                    qualified = ast.unparse(mark)
                    name = qualified.removeprefix("pytest.mark.")
                    if qualified.startswith("pytest.mark.") and name in markers:
                        routes.append((name, decorator))
                if not routes:
                    continue
                if len(routes) != 1:
                    raise ValueError(f"{node}: test routing declarations must name one prerequisite")
                name, decorator = routes[0]
                variable = None
                if name == PRIVATE_MARKER:
                    if (not isinstance(decorator, ast.Call) or decorator.keywords or len(decorator.args) != 1
                            or not isinstance(decorator.args[0], ast.Constant)
                            or not isinstance(decorator.args[0].value, str)
                            or not re.fullmatch(r"BALOOT[A-Z0-9_]+", decorator.args[0].value)):
                        raise ValueError(f"{node}: private history requires a named input")
                    variable = decorator.args[0].value
                elif isinstance(decorator, ast.Call):
                    raise ValueError(f"{node}: platform declarations take no arguments")
                yield node, (name, variable)

    source = (root / file).read_bytes()
    if b"requires_" not in source:
        return {}
    return dict(in_scope(ast.parse(source, filename=file).body, file + "::"))


def _public_test_files(root: Path) -> set[str]:
    return {path.relative_to(root).as_posix() for path in (root / "tests").glob("test_*.py")}


def windows_selectors(root: Path) -> dict[str, set[str]]:
    """Preflight and Windows execution use the same inventory of platform declarations."""
    selection = {profile: set() for profile in WINDOWS_MARKERS}
    for file in sorted(_public_test_files(root)):
        for node, (mark, _) in test_declarations(root, file).items():
            for profile, required_mark in WINDOWS_MARKERS.items():
                if mark == required_mark:
                    selection[profile].add(node)
    return selection


def validate_test_routing(root: Path) -> None:
    tests = root / "tests"
    collected_files = {path.relative_to(root).as_posix() for pattern in ("test_*.py", "*_test.py")
                       for path in tests.rglob(pattern)}
    if unassigned := collected_files - _public_test_files(root):
        raise ValueError(f"pytest files have no required job: {', '.join(sorted(unassigned))}")
    for profile, nodes in windows_selectors(root).items():
        if not nodes:
            raise ValueError(f"required pytest platform job has no declared nodes: {profile}")


def lane_deselections(root: Path, file: str, system: str) -> set[str]:
    return {node for node, (mark, _) in test_declarations(root, file).items() if mark in LANE_MARKERS[system]}


def release_prerequisites(root: Path, files: set[str], system: str) -> dict[str, str]:
    skipped = {}
    for file in sorted(files):
        for node, (mark, variable) in test_declarations(root, file).items():
            if mark not in LANE_MARKERS[system]:
                continue
            if variable:
                supplied = os.environ.get(variable)
                if not supplied or not Path(supplied).exists():
                    skipped[node] = f"optional historical input {variable} is unavailable"
            else:
                skipped[node] = "requires the platform or capped launcher selected by hosted CI"
    return skipped


def planned_deselections(nodes, selectors: set[str]) -> set[str]:
    return {node for node in nodes if node.split("[", 1)[0] in selectors or node in selectors}


def node_sharded_files(history: dict) -> set[str]:
    return set(history.get("nodeShardedFiles", [])) | {
        path for path, seconds in history["seconds"].items() if seconds > 3600
    }


def fast_files(history: dict) -> list[str]:
    inventory = _public_test_files(ROOT)
    legacy, versioned = node_sharded_files(history), set(history.get("versionedNodeShardedFiles", []))
    if legacy & versioned:
        raise ValueError("legacy and per-version node profiles must be disjoint")
    excluded = legacy | versioned
    if not excluded <= inventory:
        raise ValueError("node-sharded files are missing from the test inventory")
    return sorted(inventory - excluded)


def isolated_environment(runtime: str) -> dict[str, str]:
    env = {**{name: value for name, value in os.environ.items()
              if not name.startswith("PYTEST_") and name != "BALOOT_PYTEST_DEADLINE"},
           "BALOOT_DATA_DIR": runtime, "BALOOT_RUNTIME": runtime,
           "BALOOT_OUTPUTS": str(Path(runtime) / "outputs"),
           "BALOOT_NATIVE_LIBRARY": str(ROOT / "build/native-release/libbaloot_native.so"),
           "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
                 "NUMEXPR_NUM_THREADS", "CMAKE_BUILD_PARALLEL_LEVEL"):
        env[name] = "1"
    return env


def clear_outputs(*paths: Path) -> None:
    for path in paths:
        path.unlink(missing_ok=True)
        if path.exists() or path.is_symlink():
            raise ValueError(f"stale pytest output could not be removed: {path}")


def resource_snapshot() -> dict:
    files = {}
    for name in ("/proc/self/cgroup", "/proc/loadavg", "/proc/pressure/cpu",
                 "/sys/fs/cgroup/cpu.max", "/sys/fs/cgroup/cpu.stat",
                 "/sys/fs/cgroup/cpu.pressure", "/sys/fs/cgroup/cpuset.cpus.effective"):
        try:
            files[name] = Path(name).read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            files[name] = None
    cpu_seconds = None
    if sys.platform != "win32":
        import resource

        usage = (resource.getrusage(resource.RUSAGE_SELF), resource.getrusage(resource.RUSAGE_CHILDREN))
        cpu_seconds = sum(item.ru_utime + item.ru_stime for item in usage)
    return {"monotonicSeconds": time.monotonic(), "processCpuSeconds": cpu_seconds,
            "affinity": sorted(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else None,
            "files": files}


def job_seconds_remaining(fallback: int) -> int:
    deadline = os.environ.get("BALOOT_PYTEST_DEADLINE")
    if deadline is None:
        return fallback
    return max(0, int(int(deadline) - time.time()))


def quarantined_call(node: str, event: dict) -> bool:
    if event["outcome"] != "quarantined":
        return False
    from ci import flaky_quarantine

    return flaky_quarantine.allows_call_failure(node, event)


def quarantine_nodes() -> set[str]:
    if os.environ.get("BALOOT_CI_FLAKY_QUARANTINE") != "1":
        return set()
    from ci import flaky_quarantine

    return set(flaky_quarantine.load())


def validate_execution(execution: dict, *, expected_deselections=(),
                       required_nodes=(), allow_quarantine: bool = False) -> dict:
    if (execution["exitstatus"] != 0 or execution["collectionIssues"]
            or sorted(execution["deselected"]) != sorted(expected_deselections)):
        raise ValueError("pytest failed, unexpectedly deselected tests, or skipped/failed collection")
    nodes, reports = execution["collected"], execution["reports"]
    if not nodes or len(nodes) != len(set(nodes)) or set(nodes) != set(reports):
        raise ValueError("no tests executed or collected tests have no execution receipt")
    required_nodes = set(required_nodes)
    if required_nodes - set(nodes):
        raise ValueError("quarantine nodes are missing from the execution receipt")
    for node, phases in reports.items():
        if not phases:
            raise ValueError(f"incomplete test phases: {node}")
        for event in phases:
            phase, outcome = event["phase"], event["outcome"]
            if event.get("xfail"):
                raise ValueError(f"unexpected pytest xfail/xpass in {phase}: {node}")
            if outcome == "skipped":
                raise ValueError(f"unexpected pytest skip in {phase}: {node}: {event.get('skipReason')}")
            elif outcome != "passed" and not (allow_quarantine and quarantined_call(node, event)):
                raise ValueError(f"incomplete or failed test phases: {node}")
        if [event["phase"] for event in phases] != ["setup", "call", "teardown"]:
            raise ValueError(f"incomplete or failed test phases: {node}")
    calls = sum(event["phase"] == "call" for phases in reports.values() for event in phases)
    return {"callCount": calls}


def schedule(files: list[str], history: dict) -> list[tuple[str, bool]]:
    seconds = history["seconds"]
    weights = history.get("shardSeconds", seconds)
    if any(type(value) not in (int, float) or not math.isfinite(value) or value < 0
           for durations in (seconds, weights) for value in durations.values()):
        raise ValueError("historical durations must be finite nonnegative seconds")
    heavy = set(history["incompleteFiles"]) | {path for path, value in seconds.items() if value >= 900}
    heavy |= {file for file, source in history.get("splitFileLimitSources", {}).items() if source in heavy}
    ordered = sorted(files, key=lambda path: (path not in heavy, -weights.get(path, seconds.get(path, 0)), path))
    return [(path, path in heavy) for path in ordered]


def work_file_budget(path: str, timeout: int, history: dict) -> float:
    recorded = [history.get(field, {}).get(path, 0) for field in ("seconds", "shardSeconds")]
    if source := history.get("splitFileLimitSources", {}).get(path):
        recorded.append(history.get("seconds", {}).get(source, 0))
    if any(type(value) not in (int, float) or not math.isfinite(value) or value < 0 for value in recorded):
        raise ValueError("historical durations must be finite nonnegative seconds")
    budget = min(FILE_SAFETY_SECONDS, timeout - 60)
    return budget if timeout >= 900 and max(recorded) < budget else 0.0


def split_files(files: list[str], history: dict, shards: int = FAST_SHARDS) -> list[list[str]]:
    if not files or len(set(files)) != len(files) or not 1 <= shards <= len(files):
        raise ValueError("expected unique nonempty files and a valid shard count")
    history = {**history, "seconds": history.get("shardSeconds", history["seconds"])}
    ordered = [path for path, _ in schedule(files, history)]
    seconds = {path: max(1, history["seconds"].get(path, 1)) for path in files}
    serial = set(history.get("serialFiles", []))
    # Reserve one pool shard even when several serial files need dedicated VMs.
    dedicated = [path for path in ordered if path in serial and seconds[path] >= 900][:shards - 1]
    groups = [[path] for path in dedicated] + [[] for _ in range(shards - len(dedicated))]
    pooled = [[0.0] * 4 for _ in groups]
    serial_loads = [0.0] * len(groups)
    for path in sorted(set(files) - set(dedicated), key=lambda path: (-seconds[path], path)):
        def finish(index: int) -> float:
            if path in serial:
                return max(pooled[index]) + serial_loads[index] + seconds[path]
            return max(max(pooled[index]), min(pooled[index]) + seconds[path]) + serial_loads[index]

        index = min(range(len(dedicated), shards), key=lambda index: (finish(index), len(groups[index]), index))
        groups[index].append(path)
        if path in serial:
            serial_loads[index] += seconds[path]
        else:
            worker = min(range(4), key=lambda worker: (pooled[index][worker], worker))
            pooled[index][worker] += seconds[path]
    return [sorted(group) for group in groups]


def validate_shards(receipts: list[dict], head: str, python: str, files: list[str], history: dict) -> None:
    expected = split_files(files, history)
    if len(receipts) != FAST_SHARDS or {row["shard"] for row in receipts} != set(range(1, FAST_SHARDS + 1)):
        raise ValueError("exactly the configured distinct fast shard receipts are required")
    for row in receipts:
        if (row != {"head": head, "python": python, "shard": row["shard"],
                    "result": "success", "files": expected[row["shard"] - 1]}):
            raise ValueError("fast shard failed or head, Python, or executed inventory differs")


def run(
    files: list[str], output: Path, workers: int = 4, timeout: int = 900,
    *, report_code_coverage: bool = False,
) -> int:
    available = {path.relative_to(ROOT).as_posix() for path in ROOT.glob("tests/test_*.py")}
    if not files or len(set(files)) != len(files) or not set(files) <= available:
        raise ValueError("expected unique repository test files, with no omissions by default")
    if not 1 <= workers <= 4 or not 1 <= timeout <= 900:
        raise ValueError("workers must be 1..4 and timeout 1..900 seconds")
    history = json.loads((ROOT / ".github/python-test-durations.json").read_text(encoding="utf-8"))
    serial = history.get("serialFiles", [])
    if len(serial) != len(set(serial)) or not set(serial) <= available:
        raise ValueError("serial files must be unique repository test files")
    serial = set(serial)
    required_nodes = quarantine_nodes()
    allow_quarantine = os.environ.get("BALOOT_CI_FLAKY_QUARANTINE") == "1"
    planned = schedule(files, history)
    resources = {"beforeAffinity": resource_snapshot()}
    # Descendants inherit this affinity even if a native library ignores thread caps.
    os.sched_setaffinity(0, sorted(os.sched_getaffinity(0))[:workers])
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    clear_outputs(output / "results.json", output / "results.jsonl")
    coverage_files = {}
    coverage_report = output / "coverage.xml"
    merged_coverage = output / ".coverage"
    if report_code_coverage:
        max_seconds = history.get("coverageReportMaxFileSeconds")
        if type(max_seconds) is not int or max_seconds <= 0:
            raise ValueError("coverageReportMaxFileSeconds must be a positive integer")
        seconds = history["seconds"]
        weights = history.get("shardSeconds", seconds)
        coverage_files = {
            path: output / f".coverage.{Path(path).stem}"
            for path, heavy in planned
            if not heavy and path not in serial
            and 0 < max(seconds.get(path, 0), weights.get(path, 0)) <= max_seconds
        }
        if not coverage_files:
            raise ValueError("No timed fast files eligible for code coverage")
        clear_outputs(coverage_report, merged_coverage, *coverage_files.values())
        print("Code coverage sample: " + ", ".join(sorted(coverage_files)), flush=True)
    resources["beforeTests"] = resource_snapshot()
    (output / "resources.json").write_text(json.dumps(resources, indent=2) + "\n", encoding="utf-8")
    print("Resource scope: " + json.dumps(resources), flush=True)

    def execute(path: str, heavy: bool) -> dict:
        remaining = job_seconds_remaining(timeout)
        file_timeout = remaining if heavy else min(timeout, remaining)
        print(f"START {path} (timeout {file_timeout}s)", flush=True)
        started = time.monotonic()
        log = output / (Path(path).stem + ".log")
        execution = output / (Path(path).stem + ".execution.json")
        clear_outputs(execution, execution.with_suffix(".jsonl"), log)
        evidence = {"callCount": 0}
        error = None
        with tempfile.TemporaryDirectory(prefix="baloot-ci-", dir=os.environ.get("RUNNER_TEMP")) as runtime:
            env = isolated_environment(runtime)
            env["BALOOT_CI_NODE_RECEIPT"] = str(execution)
            python_args = ["-m", "pytest"]
            if path in coverage_files:
                env["COVERAGE_FILE"] = str(coverage_files[path])
                python_args[:0] = ["-m", "coverage", "run", "--branch", "--source=src/baloot_platform"]
            env["BALOOT_PYTEST_FILE_BUDGET"] = "1" if work_file_budget(path, file_timeout, history) else "0"
            selectors = lane_deselections(ROOT, path, os.name)
            with log.open("w", encoding="utf-8") as capture:
                try:
                    if not file_timeout:
                        raise TimeoutError("pytest job deadline expired before the file could run")
                    result = subprocess.run(
                        ["timeout", "--signal=TERM", "--kill-after=10s", str(file_timeout),
                         sys.executable, *python_args, "-q", "--override-ini=addopts=",
                         f"--override-ini=cache_dir={runtime}/pytest-cache", "--basetemp", f"{runtime}/tmp",
                         "-p", "scripts.run_heavy_pytest", path,
                         *(f"--deselect={node}" for node in sorted(selectors))],
                        cwd=ROOT, env=env, stdout=capture, stderr=subprocess.STDOUT, check=False,
                        start_new_session=True,
                    )
                    code = result.returncode
                    if code in (0, 1):
                        try:
                            required = {node for node in required_nodes if node.split("::", 1)[0] == path}
                            receipt = json.loads(execution.read_text(encoding="utf-8"))
                            expected = planned_deselections(receipt["collected"] + receipt["deselected"], selectors)
                            evidence = validate_execution(receipt, expected_deselections=expected,
                                                          required_nodes=required, allow_quarantine=allow_quarantine)
                        except (OSError, ValueError, KeyError, TypeError) as exc:
                            code, error = 1, f"invalid execution receipt: {exc}"
                            capture.write("\n" + error + "\n")
                except TimeoutError as exc:
                    code, error = 124, str(exc)
                    capture.write(error)
                except OSError as exc:
                    capture.write(str(exc))
                    code = 127
        return {"file": path, "seconds": round(time.monotonic() - started, 3),
                "returncode": code, "timedOut": code == 124, "timeoutSeconds": file_timeout,
                "tier": "heavy" if heavy else "light", **evidence, "error": error}

    results = []

    def record(result: dict) -> None:
        results.append(result)
        with (output / "results.jsonl").open("a", encoding="utf-8") as receipt:
            receipt.write(json.dumps(result) + "\n")
        status = "PASS" if result["returncode"] == 0 else "FAIL"
        print(f"{status} {result['file']} ({result['seconds']}s, exit {result['returncode']})", flush=True)
        if status == "FAIL":
            print(f"::error file={result['file']}::exit {result['returncode']}; timeout={result['timedOut']}", flush=True)
            with (output / (Path(result["file"]).stem + ".log")).open("rb") as capture:
                capture.seek(0, os.SEEK_END)
                capture.seek(max(0, capture.tell() - 16000))
                print(capture.read().decode("utf-8", errors="replace"), flush=True)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = [pool.submit(execute, path, heavy) for path, heavy in planned if path not in serial]
        for future in as_completed(pending):
            record(future.result())
    # Timing assertions and native deadlines must not compete with pooled files.
    for path, heavy in planned:
        if path in serial:
            record(execute(path, heavy))
    (output / "results.json").write_text(json.dumps(sorted(results, key=lambda row: row["file"]), indent=2) + "\n", encoding="utf-8")
    failed = sum(row["returncode"] != 0 for row in results)
    resources["afterTests"] = resource_snapshot()
    (output / "resources.json").write_text(json.dumps(resources, indent=2) + "\n", encoding="utf-8")
    print(f"{failed} of {len(results)} Python test files had unexpected failures", flush=True)
    if report_code_coverage and failed == 0:
        fragments = [str(path) for path in coverage_files.values() if path.is_file()]
        if not fragments:
            raise ValueError("No code coverage data from the selected Python shard")
        env = {**os.environ, "COVERAGE_FILE": str(merged_coverage)}
        subprocess.run([sys.executable, "-m", "coverage", "combine", *fragments],
                       cwd=ROOT, env=env, check=True, timeout=job_seconds_remaining(timeout))
        subprocess.run([sys.executable, "-m", "coverage", "xml", "-o", str(coverage_report)],
                       cwd=ROOT, env=env, check=True, timeout=job_seconds_remaining(timeout))
    return int(failed != 0)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--timeout", type=int, default=900,
                        help="File limit in seconds without a job deadline, and the cap for light files")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--report-code-coverage", action="store_true")
    parser.add_argument("--shard", type=int, choices=range(1, FAST_SHARDS + 1))
    args = parser.parse_args()
    history = json.loads((ROOT / ".github/python-test-durations.json").read_text(encoding="utf-8"))
    files = fast_files(history)
    if args.shard is not None:
        files = split_files(files, history)[args.shard - 1]
    excluded = node_sharded_files(history) | set(history.get("versionedNodeShardedFiles", []))
    print("Coverage handled by exact node-sharded jobs: " + ", ".join(sorted(excluded)), flush=True)
    return run(files, args.output, args.workers, args.timeout, report_code_coverage=args.report_code_coverage)


if __name__ == "__main__":
    raise SystemExit(main())
