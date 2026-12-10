from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock
import zipfile

import pytest
from service_test_client import OperatorClient as TestClient

from baloot_platform.config import build_bundle
from baloot_platform.core.enums import Contract, Seat, Suit
from baloot_platform.core.scenario import ScenarioRequest, generate_episode
from baloot_platform.service import api as api_module
from baloot_platform.service.api import (
    ChallengeRenderRequest,
    HistoricalReplayRenderRequest,
    VideoJobRequest,
    _rules_for,
    app,
)
from baloot_platform.service.routes.hitl import ClipRequest
from scripts import verify_archive


def _pid_is_running(pid: int) -> bool:
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            return bool(
                kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                and int(exit_code.value) == 259
            )
        finally:
            kernel32.CloseHandle(handle)
    stat = Path(f"/proc/{pid}/stat")
    try:
        return stat.read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0] != "Z"
    except ProcessLookupError:
        return False
    except (OSError, IndexError):
        pass
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def test_pid_is_not_running_when_process_disappears(monkeypatch: pytest.MonkeyPatch):
    stat = Mock()
    stat.is_file.side_effect = ProcessLookupError
    stat.read_text.side_effect = ProcessLookupError
    kill = Mock()
    monkeypatch.setitem(globals(), "Path", Mock(return_value=stat))
    monkeypatch.setitem(globals(), "os", SimpleNamespace(name="posix", kill=kill))

    assert _pid_is_running(123) is False
    stat.read_text.assert_called_once_with(encoding="utf-8")
    kill.assert_not_called()


def test_current_archive_excludes_local_runtime_and_operator_evidence(root: Path):
    spec = importlib.util.spec_from_file_location(
        "balootx_package_release",
        root / "scripts/package_release.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert {
        "private-inputs", ".codex-local", ".local-state",
        ".codex-tmp",
        ".playwright-cli",
        "output",
    } <= module.EXCLUDED_DIRECTORIES
    assert "research-scenario-v4-goldens" in module.CURRENT_OUTPUT_DIRECTORIES
    assert "ortools-v4-five-video-evidence" in module.CURRENT_OUTPUT_DIRECTORIES


def test_release_verifier_keeps_agent_expert_review_external(
    root: Path, tmp_path: Path
):
    spec = importlib.util.spec_from_file_location(
        "balootx_verify_release_external_gate",
        root / "scripts/verify_release.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    gate = module.agent_qualification_boundary(tmp_path, None)

    assert gate == {
        "status": "pending_external_review",
        "releaseStatus": "not_assembled",
        "benchmarkEvidenceComplete": False,
        "professionalReviewComplete": False,
        "expertGenerationAllowed": False,
        "issues": [
            "permanent_holdout_missing",
            "professional_review_missing",
        ],
    }


def test_release_verifier_refreshes_and_binds_current_test_inventory(root: Path):
    source = (root / "scripts/verify_release.py").read_text(encoding="utf-8")

    assert '"test-inventory"' in source
    assert '"scripts/generate_test_inventory_v20.py"' in source
    assert '"release/test-inventory.json"' in source


def test_release_verifier_refreshes_and_binds_current_performance_evidence(
    root: Path,
):
    source = (root / "scripts/verify_release.py").read_text(encoding="utf-8")

    for required in (
        '"release/search-performance.json"',
        '"release/research-scenario-v4-performance.json"',
        '"release/performance-benchmark.json"',
        '"scripts/benchmark_search.py"',
        '"scripts/benchmark_research_scenario_v4.py"',
        '"scripts/generate_performance_evidence.py"',
        'performance.get("researchV4", {}).get("evidenceSha256")',
        'current_source = git_identity(ROOT)',
        'search_performance.get("source")',
        'search_performance.get("engine")',
        'bundle_path="configs/bundle_ortools_research_v4.yaml"',
        '"bundleSha256": ortools_bundle.sha256',
        'research_performance.get("source")',
        'research_bundle.get("componentSha256")',
        'wheel.get("source")',
    ):
        assert required in source
    assert source.index('"scripts/benchmark_search.py"') < source.index(
        '"python-suite"'
    )
    assert source.index('"scripts/benchmark_research_scenario_v4.py"') < source.index(
        '"python-suite"'
    )
    assert source.index('"generate_media_probe.py"') < source.index(
        '"scripts/generate_performance_evidence.py"'
    )


def test_release_verifier_binds_installed_wheel_predicate_catalog(root: Path):
    source = (root / "scripts/verify_release.py").read_text(encoding="utf-8")

    assert "ScenarioPredicateRegistryV1().catalog()" in source
    assert 'installed_runtime.get("scenarioPredicateCount")' in source
    assert 'installed_runtime.get("scenarioPredicateCatalogSha256")' in source


def test_release_verifier_has_a_measured_source_suite_budget_and_node_progress(
    root: Path,
):
    spec = importlib.util.spec_from_file_location(
        "balootx_verify_release_source_suite",
        root / "scripts/verify_release.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    source = (root / "scripts/verify_release.py").read_text(encoding="utf-8")

    assert module.PYTHON_SUITE_TIMEOUT_SECONDS == 7200
    assert '"-vv"' in source
    assert 'timeout=PYTHON_SUITE_TIMEOUT_SECONDS' in source


@pytest.mark.parametrize("input_state", ["unset", "present", "missing", "empty"])
def test_release_history_is_host_only_and_requested_inputs_still_run(root, tmp_path, monkeypatch, input_state):
    from scripts import pytest_history, run_test_lanes_v20, verifier_preflight, verify_release

    (tmp_path / "tests").mkdir()
    file = "tests/test_history_example.py"
    node = f"{file}::test_historical"
    (tmp_path / file).write_text(
        "import pytest\n"
        "@pytest.mark.requires_private_inputs('BALOOT_SYNTHETIC_HISTORY')\n"
        "def test_historical(): pass\n"
        "def test_ordinary(): pass\n", encoding="utf-8",
    )
    monkeypatch.setattr(verify_release, "ROOT", tmp_path)
    monkeypatch.setattr(verifier_preflight, "ROOT", tmp_path)
    monkeypatch.setattr(run_test_lanes_v20, "ROOT", tmp_path)
    monkeypatch.setenv(pytest_history.QUARANTINE_FLAG, "1")
    monkeypatch.delenv(pytest_history.ARCHIVE_VERIFICATION_FLAG, raising=False)
    monkeypatch.delenv("BALOOT_SYNTHETIC_HISTORY", raising=False)
    if input_state != "unset":
        configured = {"present": str(tmp_path), "missing": str(tmp_path / "missing"), "empty": ""}
        monkeypatch.setenv("BALOOT_SYNTHETIC_HISTORY", configured[input_state])
    held = input_state == "unset"
    source, host_holds = verify_release.source_python_suite()
    holds = {}
    container = next(command for command in verifier_preflight.container_suite_commands(holds) if file in command)
    assert (f"--deselect={node}" in source) is held
    assert f"--deselect={node}" in container
    assert f"--deselect={file}::test_ordinary" not in source + container
    assert holds == pytest_history.historical_holds(tmp_path, {file}) == {
        node: "optional history runs only in the host verifier with approved inputs",
    }
    assert host_holds == ({node: "optional historical input BALOOT_SYNTHETIC_HISTORY is unset"} if held else {})
    assert pytest_history.QUARANTINE_FLAG not in pytest_history.blocking_test_environment()

    def run(command, *, cwd, env, text, stdout, stderr, timeout, check):
        assert (f"--deselect={node}" in command) is held
        assert pytest_history.QUARANTINE_FLAG not in env
        stdout.write("1 passed in 0.1s\n")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(run_test_lanes_v20.subprocess, "run", run)
    assert run_test_lanes_v20.run_file(tmp_path / file)["prerequisiteHolds"] == host_holds


def test_docker_collection_builds_the_test_target_with_shared_verifier_inputs(root):
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    inputs, test = dockerfile.split("FROM verifier-inputs AS test\n", 1)
    inputs = inputs.split("FROM python-base AS verifier-inputs\n", 1)[1]
    test = test.split("FROM verifier-inputs AS verifier\n", 1)[0]
    assert "COPY . ." in inputs and "$(echo /tmp/baloot_platform-*.whl)" in inputs
    assert (root / "ci/critical_review.py").is_file()
    assert "ARG DOCKER_TEST_MODE=full" in test
    assert "python -m scripts.pytest_history --no-git -q --collect-only" in test
    workflow = (root / ".github/workflows/docker-test-target.yml").read_text(encoding="utf-8")
    assert "docker build --progress=plain --target test --build-arg DOCKER_TEST_MODE=collect ." in workflow


@pytest.mark.parametrize("no_git", [False, True])
def test_docker_python_selection_holds_checkout_dependent_cases(root, monkeypatch, no_git):
    import runpy

    from scripts import pytest_history, verifier_preflight

    file = "tests/test_ci_hosted_contract.py"
    launcher = root / "scripts/pytest_history.py"
    monkeypatch.setattr(sys, "argv", [str(launcher), *(["--no-git"] if no_git else []), file])
    calls = []

    def capture(command, **_kwargs):
        calls.append(command)
        return 0

    monkeypatch.setattr(subprocess, "call", capture)
    with pytest.raises(SystemExit) as exit_status:
        runpy.run_path(str(launcher), run_name="__main__")

    assert exit_status.value.code == 0
    command, = calls
    assert file in command
    assert ("not requires_git_checkout" in command) is no_git
    _, checkout_nodes = pytest_history.git_checkout_tests(root, {file})
    assert f"{file}::test_dev_runtime_waits_for_startup_before_using_the_published_port" in checkout_nodes
    container = next(command for command in verifier_preflight.container_suite_commands() if file in command)
    assert "not requires_git_checkout" in container


def test_git_free_docker_runner_executes_only_the_unmarked_cases(root, tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "__init__.py").touch()
    shutil.copyfile(root / "scripts/pytest_history.py", scripts / "pytest_history.py")
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\nmarkers =\n    requires_git_checkout: needs the source checkout\n", encoding="utf-8",
    )
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_git.py").write_text(
        "import pytest\n"
        "@pytest.mark.requires_git_checkout\n"
        "@pytest.mark.parametrize('case', ('yes', 'no'))\n"
        "def test_checkout(case): raise AssertionError(case)\n"
        "def test_checkout_independent(): print('ordinary case ran')\n", encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-m", "scripts.pytest_history", "--no-git", "-qs", "tests/test_git.py"],
        cwd=tmp_path, capture_output=True, text=True, timeout=15,
        env={key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")}
        | {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ordinary case ran" in result.stdout and "1 passed, 2 deselected" in result.stdout


def test_v20_archive_holds_configured_history_and_runs_a_fresh_lane(tmp_path, monkeypatch):
    from scripts import run_test_lanes_v20, verify_archive_v20, verify_release_v20

    relative = "tests/test_history_example.py"
    test_file = tmp_path / relative
    test_file.parent.mkdir()
    historical = f"{relative}::test_historical"
    hold = "optional history runs only in the host verifier with approved inputs"
    checkout_file = "tests/test_git_module.py"
    checkout_node = f"{relative}::test_git_checkout"
    git_hold = "the archive has no project Git checkout"
    approved = tmp_path / "approved.json"
    approved.write_text("{}", encoding="utf-8")
    test_file.write_text(
        "import pytest\n"
        "@pytest.mark.requires_private_inputs('BALOOT_SYNTHETIC_HISTORY')\n"
        "def test_historical(): pass\n"
        "@pytest.mark.requires_git_checkout\n"
        "def test_git_checkout(): pass\n"
        "def test_ordinary(): pass\n", encoding="utf-8",
    )
    (tmp_path / checkout_file).write_text(
        "import pytest\npytestmark = pytest.mark.requires_git_checkout\ndef test_module_checkout(): pass\n",
        encoding="utf-8",
    )
    release = tmp_path / "release"
    release.mkdir()
    report = release / "pytest-lanes-v20.json"
    report.write_text('{"status":"passed","testFiles":1,"testsPassed":2}', encoding="utf-8")
    monkeypatch.setenv("BALOOT_SYNTHETIC_HISTORY", str(approved))
    monkeypatch.setenv("BALOOT_REUSE_TESTS", "1")
    monkeypatch.setattr(verify_release_v20, "ROOT", tmp_path)
    monkeypatch.setattr(run_test_lanes_v20, "ROOT", tmp_path)
    monkeypatch.setattr(run_test_lanes_v20, "LOGS", release / "logs")
    monkeypatch.setattr(run_test_lanes_v20, "TESTS", [tmp_path / checkout_file, test_file])
    commands = []

    def run(command, *, env, **kwargs):
        commands.append(command[1])
        assert env["BALOOT_SYNTHETIC_HISTORY"] == str(approved)
        with monkeypatch.context() as child:
            child.setattr(os, "environ", env)
            if command[1] == "scripts/verify_release_v20.py":
                passed, check = verify_release_v20.pytest_lane_check(release)
                assert passed == 1 and check["status"] == "passed"
            elif command[1] == "scripts/run_test_lanes_v20.py":
                child.setattr(sys, "argv", [command[1], "--report", str(report)])
                assert run_test_lanes_v20.main() == 0
            else:
                assert command[1:3] == ["-m", "pytest"]
                assert f"--deselect={historical}" in command
                assert "not requires_git_checkout" in command
                assert command[-1] == str(test_file)
                kwargs["stdout"].write("1 passed, 2 deselected in 0.1s\n")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    result = verify_archive_v20.run(
        "cleanroom-verification", [sys.executable, "scripts/verify_release_v20.py"], cwd=tmp_path,
    )

    assert result["status"] == "passed"
    assert commands == ["scripts/verify_release_v20.py", "scripts/run_test_lanes_v20.py", "-m"]
    evidence = json.loads(report.read_text(encoding="utf-8"))
    assert evidence["gitCheckoutHolds"] == {checkout_file: git_hold}
    assert evidence["results"][0]["prerequisiteHolds"] == {historical: hold, checkout_node: git_hold}


def test_source_release_child_cannot_inherit_quarantine(root, tmp_path, monkeypatch):
    from scripts import pytest_history, verify_release

    monkeypatch.setenv(pytest_history.QUARANTINE_FLAG, "1")
    command = [sys.executable, "-I", "-B", "-c",
               f"import os; assert {pytest_history.QUARANTINE_FLAG!r} not in os.environ"]
    assert verify_release.run("synthetic-release-check", command, cwd=tmp_path)["returnCode"] == 0


def test_release_verifier_preserves_structured_failure_tail(
    root: Path, tmp_path: Path
):
    spec = importlib.util.spec_from_file_location(
        "balootx_verify_release_failure_evidence",
        root / "scripts/verify_release.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    summary = (
        "FAILED tests/test_engine_guide.py::test_generated_guide - assertion\n"
        "ERROR tests/test_other.py::test_setup - fixture failed\n"
        "1 failed, 1 error\n"
    )
    failure = RuntimeError(
        json.dumps(
            {
                "name": "python-suite",
                "status": "failed",
                "returnCode": 1,
                "stdout": "diff-prefix\n" * 3000 + summary,
                "stderr": "",
            },
            ensure_ascii=False,
        )
    )

    evidence = module._error_evidence(failure)

    assert evidence["message"] == "python-suite: failed"
    assert evidence["details"]["stdout"].endswith(summary)
    assert len(evidence["details"]["stdout"]) <= 20000
    assert evidence["details"]["returnCode"] == 1
    assert module._pytest_failure_nodes("diff-prefix\n" * 3000 + summary) == [
        "tests/test_engine_guide.py::test_generated_guide",
        "tests/test_other.py::test_setup",
    ]

    failure_script = tmp_path / "test-failure-nodes.py"
    failure_script.write_text(
        "print('FAILED tests/test_engine_guide.py::test_generated_guide - assertion')\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    try:
        with pytest.raises(RuntimeError) as caught:
            module.run("python-suite", [sys.executable, "-B", str(failure_script)])
        assert json.loads(str(caught.value))["failureNodes"] == [
            "tests/test_engine_guide.py::test_generated_guide"
        ]
    finally:
        failure_script.unlink(missing_ok=True)


@pytest.mark.real_clock
def test_release_verifier_is_single_flight_and_cleans_timed_out_tree(
    root: Path, tmp_path: Path
):
    spec = importlib.util.spec_from_file_location(
        "balootx_verify_release_process_tree",
        root / "scripts/verify_release.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.LOCK = tmp_path / "verify-release.lock"
    first_lock = module._acquire_single_flight_lock()
    try:
        with pytest.raises(RuntimeError, match="already active"):
            module._acquire_single_flight_lock()
    finally:
        first_lock.close()

    child_pid_path = tmp_path / "release-child.pid"
    child_script = tmp_path / "release-child.py"
    parent_script = tmp_path / "release-parent.py"
    child_script.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
    parent_script.write_text(
        "import pathlib, subprocess, sys, time\n"
        f"process = subprocess.Popen([sys.executable, '-B', {str(child_script)!r}])\n"
        f"pathlib.Path({str(child_pid_path)!r}).write_text(str(process.pid), encoding='utf-8')\n"
        "print('LAST-NODE: test_release_timeout_diagnostic', flush=True)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match='"timedOut": true') as caught:
        module.run(
            "release-owned-tree-timeout",
            [sys.executable, "-B", str(parent_script)],
            cwd=tmp_path,
            timeout=1,
        )
    evidence = json.loads(str(caught.value))
    assert evidence["stdout"].endswith(
        "LAST-NODE: test_release_timeout_diagnostic\n"
    )
    assert evidence["stderr"] == ""
    child_pid = int(child_pid_path.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 5
    while _pid_is_running(child_pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _pid_is_running(child_pid) is False


def test_archive_verifier_selects_the_complete_python_scope_once(root: Path):
    from scripts import pytest_history

    source_only_files = {
        "tests/test_performance_evidence.py",
        "tests/test_security_report.py",
    }
    repository_test_file = "tests/test_repository_structure.py"
    source_only_nodes = {
        "tests/test_ci_hosted_contract.py::test_dev_runtime_waits_for_startup_before_using_the_published_port",
        f"{repository_test_file}::test_localization_history_receipt_copies_are_marked_generated",
        f"{repository_test_file}::test_runtime_and_build_directories_are_not_tracked",
        f"{repository_test_file}::test_workspace_root_is_the_repository_root",
    }
    files = [
        path.relative_to(root).as_posix()
        for path in sorted((root / "tests").glob("test_*.py"))
    ]
    nodes_by_file = {file: [f"{file}::test_fixture"] for file in files}
    for node in sorted(source_only_nodes):
        file, _, _ = node.partition("::")
        nodes_by_file[file].append(node + "[case]" if file == "tests/test_ci_hosted_contract.py" else node)
    node_ids = sorted(node for nodes in nodes_by_file.values() for node in nodes)
    inventory = json.dumps({"nodeIds": node_ids}).encode("utf-8")
    manifest = {
        "files": {
            **dict.fromkeys(files, {}),
            "release/test-inventory.json": {"sha256": hashlib.sha256(inventory).hexdigest()},
        }
    }

    plan = verify_archive.archive_python_plan(manifest, inventory, root)

    assert pytest_history.git_checkout_tests(root, set(files)) == (source_only_files, source_only_nodes)
    assert plan == {
        file: sorted(nodes) for file, nodes in nodes_by_file.items() if file not in source_only_files
    }


def test_archive_node_checks_avoid_redundant_advisory_fetch_without_weakening_security_evidence(
    root: Path,
):
    spec = importlib.util.spec_from_file_location(
        "balootx_verify_archive_node_install",
        root / "scripts/verify_archive.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    source = (root / "scripts/verify_archive.py").read_text(encoding="utf-8")

    install_flags = "--ignore-scripts --prefer-offline --no-audit --no-fund"
    assert module.ARCHIVE_NODE_TIMEOUT_SECONDS == 600
    assert source.count(install_flags) == 4
    assert "timeout=ARCHIVE_NODE_TIMEOUT_SECONDS" in source
    assert "node_failures" in source
    assert "_run_complete(" in source

    # The implicit npm-ci advisory POST never failed the install on findings.
    # Supply-chain and security evidence remain explicit release requirements.
    readiness = (root / "scripts/check_release_readiness.py").read_text(
        encoding="utf-8"
    )
    security = (root / "scripts/generate_security_report.py").read_text(
        encoding="utf-8"
    )
    assert '"release/sbom.cdx.json"' in readiness
    assert '"release/security-report.json"' in readiness
    assert 'sbom = load(root, "release/sbom.cdx.json")' in security


def test_release_verifier_admits_current_configuration_and_benchmark_authorities(
    root: Path,
):
    source = (root / "scripts/verify_release.py").read_text(encoding="utf-8")

    assert "admit_release_evidence" in source
    for relative in (
        "release/configuration-registry.json",
        "release/intelligence-benchmark.json",
        "release/rules-certification-candidate.json",
    ):
        assert source.count(f'"{relative}"') >= 2


@pytest.mark.real_clock
def test_archive_verifier_timeout_terminates_owned_process_tree(
    root: Path, tmp_path: Path
):
    spec = importlib.util.spec_from_file_location(
        "balootx_verify_archive_process_tree",
        root / "scripts/verify_archive.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    child_pid_path = tmp_path / "child.pid"
    grandchild_pid_path = tmp_path / "grandchild.pid"
    grandchild_script = tmp_path / "grandchild.py"
    child_script = tmp_path / "child.py"
    parent_script = tmp_path / "parent.py"
    grandchild_script.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
    child_script.write_text(
        "import pathlib, subprocess, sys, time\n"
        f"process = subprocess.Popen([sys.executable, '-B', {str(grandchild_script)!r}])\n"
        f"pathlib.Path({str(grandchild_pid_path)!r}).write_text(str(process.pid), encoding='utf-8')\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    parent_script.write_text(
        "import pathlib, subprocess, sys, time\n"
        f"process = subprocess.Popen([sys.executable, '-B', {str(child_script)!r}])\n"
        f"pathlib.Path({str(child_pid_path)!r}).write_text(str(process.pid), encoding='utf-8')\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    unrelated = subprocess.Popen(
        [sys.executable, "-B", "-c", "import time;time.sleep(60)"],
        cwd=tmp_path,
    )
    try:
        result = module._run_complete(
            "owned-tree-timeout",
            [sys.executable, "-B", str(parent_script)],
            cwd=tmp_path,
            environment={},
            timeout=1,
        )
        assert result["status"] == "failed"
        assert result["timedOut"] is True
        assert result["returnCode"] == 124
        assert result["cleanupComplete"] is True
        assert result["cleanupErrors"] == []
        child_pid = int(child_pid_path.read_text(encoding="utf-8"))
        grandchild_pid = int(grandchild_pid_path.read_text(encoding="utf-8"))

        deadline = time.monotonic() + 5
        while (
            _pid_is_running(child_pid) or _pid_is_running(grandchild_pid)
        ) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert _pid_is_running(child_pid) is False
        assert _pid_is_running(grandchild_pid) is False
        assert unrelated.poll() is None
        runtime_probe = module._run_complete(
            "post-timeout-python-probe",
            [sys.executable, "-B", "-c", "print('python-runtime-ready')"],
            cwd=tmp_path,
            environment={},
            timeout=10,
        )
        assert runtime_probe["status"] == "passed"
        assert runtime_probe["stdout"].strip() == "python-runtime-ready"
    finally:
        unrelated.terminate()
        unrelated.wait(timeout=10)


def test_archive_verifier_launcher_uses_os_owned_single_flight(
    root: Path, tmp_path: Path
):
    launcher = root / "scripts/launch_archive_verification.ps1"
    source = launcher.read_text(encoding="utf-8")

    for required in (
        "Register-ScheduledTask",
        "Start-ScheduledTask",
        "-MultipleInstances IgnoreNew",
        "[Threading.Mutex]::new",
        ".WaitOne(0)",
        ".ProcessorAffinity = [IntPtr]$AffinityMask",
        "'run_local_capped.ps1') -AttachRootId $PID",
        "$AffinityMask = $AffinityMask -band",
        "cpuCeiling = $cpuCeilingReceipt",
        "$processInfo.RedirectStandardOutput = $true",
        "$processInfo.RedirectStandardError = $true",
        "'/PID', [string]$verifier.Id, '/T', '/F'",
        "[IO.File]::Move($temporaryReceipt, $Receipt)",
        "-ExecutionTimeLimit ([TimeSpan]::Zero)",
        "-DisallowHardTerminate",
        "[Diagnostics.ProcessStartInfo]::new()",
        "$exitCode = [int]$verifier.ExitCode",
    ):
        assert required in source
    assert source.index("'run_local_capped.ps1') -AttachRootId $PID") < source.index("function Get-Sha256")
    assert "Get-FileHash" not in source
    for variable in (
        "OMP_NUM_THREADS",
        "OPENBLAS_NUM_THREADS",
        "MKL_NUM_THREADS",
        "NUMEXPR_NUM_THREADS",
        "BLIS_NUM_THREADS",
        "VECLIB_MAXIMUM_THREADS",
        "ORTOOLS_NUM_THREADS",
    ):
        assert f"'{variable}'" in source

    if os.name == "nt":
        parser = (
            "$tokens=$null;$errors=$null;"
            f"[Management.Automation.Language.Parser]::ParseFile('{launcher}',"
            "[ref]$tokens,[ref]$errors)|Out-Null;"
            "if($errors.Count){$errors|ForEach-Object{$_.ToString()}|Write-Error;exit 1}"
        )
        completed = subprocess.run(
            [
                "powershell.exe",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                parser,
            ],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        archive = tmp_path / "candidate.zip"
        archive.write_bytes(b"not-the-requested-archive")
        receipt = tmp_path / "terminal-receipt.json"
        completed = subprocess.run(
            [
                "powershell.exe",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(launcher),
                "-Worker",
                "-Archive",
                str(archive),
                "-ArchiveSha256",
                "0" * 64,
                "-Report",
                str(tmp_path / "report.json"),
                "-Stdout",
                str(tmp_path / "stdout.log"),
                "-Stderr",
                str(tmp_path / "stderr.log"),
                "-Receipt",
                str(receipt),
                "-Workspace",
                str(tmp_path / "workspace"),
                "-TaskName",
                f"BalootX-ArchiveVerify-Test-{os.getpid()}",
                "-PythonExecutable",
                sys.executable,
            ],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        assert completed.returncode == 1
        terminal = json.loads(receipt.read_text(encoding="utf-8"))
        assert terminal["status"] == "failed"
        assert terminal["exitCode"] == 1
        assert terminal["verifierPid"] is None
        assert terminal["expectedArchiveSha256"] == "0" * 64
        assert terminal["actualArchiveSha256"] != terminal["expectedArchiveSha256"]

        public_archive = tmp_path / "public-preflight.zip"
        public_archive.write_bytes(b"public-launcher-scalar-python-probe")
        public_sha = hashlib.sha256(public_archive.read_bytes()).hexdigest()
        completed = subprocess.run(
            [
                "powershell.exe",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(launcher),
                "-Archive",
                str(public_archive),
                "-ArchiveSha256",
                public_sha,
                "-Report",
                str(tmp_path / "public-report.json"),
                "-Stdout",
                str(tmp_path / "public-stdout.log"),
                "-Stderr",
                str(tmp_path / "public-stderr.log"),
                "-Receipt",
                str(tmp_path / "public-receipt.json"),
                "-Workspace",
                str(tmp_path),
            ],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        assert completed.returncode == 1
        assert "Refusing to reuse verifier workspace" in completed.stderr
        assert "GetFullPath" not in completed.stderr
        assert not (tmp_path / "public-report.json").exists()
        assert not (tmp_path / "public-receipt.json").exists()

        fake_root = tmp_path / "fake-repository"
        fake_scripts = fake_root / "scripts"
        fake_scripts.mkdir(parents=True)
        fake_launcher = fake_scripts / launcher.name
        fake_launcher.write_text(source, encoding="utf-8")
        (fake_scripts / "run_local_capped.ps1").write_text(
            (root / "scripts/run_local_capped.ps1").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        fake_config = fake_root / "configs/runtime"
        fake_config.mkdir(parents=True)
        (fake_config / "local_cpu.json").write_text(
            (root / "configs/runtime/local_cpu.json").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        (fake_scripts / "verify_archive.py").write_text(
            "import json, pathlib, sys\n"
            "output = pathlib.Path(sys.argv[sys.argv.index('--output') + 1])\n"
            "output.write_text(json.dumps({'status': 'failed'}), encoding='utf-8')\n"
            "raise SystemExit(7)\n",
            encoding="utf-8",
        )
        fake_archive = fake_root / "candidate.zip"
        fake_archive.write_bytes(b"exact-worker-exit-code-probe")
        fake_sha = hashlib.sha256(fake_archive.read_bytes()).hexdigest()
        fake_receipt = fake_root / "exit.json"
        completed = subprocess.run(
            [
                "powershell.exe",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(fake_launcher),
                "-Worker",
                "-Archive",
                str(fake_archive),
                "-ArchiveSha256",
                fake_sha,
                "-Report",
                str(fake_root / "report.json"),
                "-Stdout",
                str(fake_root / "stdout.log"),
                "-Stderr",
                str(fake_root / "stderr.log"),
                "-Receipt",
                str(fake_receipt),
                "-Workspace",
                str(fake_root / "workspace"),
                "-TaskName",
                f"BalootX-ArchiveVerify-Exit-Test-{os.getpid()}",
                "-PythonExecutable",
                sys.executable,
            ],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        assert completed.returncode == 7
        terminal = json.loads(fake_receipt.read_text(encoding="utf-8"))
        assert terminal["exitCode"] == 7
        assert terminal["reportStatus"] == "failed"
        assert terminal["status"] == "failed"


def test_archive_verifier_rebuilds_and_requires_native_backend(root: Path):
    source = (root / "scripts/verify_archive.py").read_text(encoding="utf-8")

    configure = source.index('"native-release-configure"')
    preflight = source.index('"native-backend-preflight"')
    python_files = source.index("python_files = _run_archive_python_files")
    assert configure < preflight < python_files
    for required in (
        '"native-release-build"',
        '"native-release-test"',
        "native_exact_v3_python_fallback_v1",
        '"CMAKE_BUILD_PARALLEL_LEVEL": "1"',
        '"BALOOT_NATIVE_LIBRARY": str(native_library)',
        '"BalootPlatform/native-verification"',
        'tempfile.mkdtemp(prefix="baloot-native-", dir=native_build_parent)',
        'vswhere.exe',
    ):
        assert required in source


@pytest.mark.parametrize(
    ("skip_reason", "status"),
    [(None, "passed"), ("declared compatibility", "passed"), ("unexpected skip", "failed")],
)
def test_archive_file_requires_fresh_expected_node_phases(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, skip_reason: str | None, status: str,
) -> None:
    clean_root = tmp_path / "extracted"
    (clean_root / "tests").mkdir(parents=True)
    (clean_root / "scripts").mkdir()
    (clean_root / "ci").mkdir()
    for name in ("run_archive_pytest_file", "run_heavy_pytest", "run_isolated_pytest", "pytest_history"):
        relative = f"scripts/{name}.py"
        shutil.copyfile(root / relative, clean_root / relative)
    (clean_root / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
    relative = "tests/test_repository_structure.py"
    node = f"{relative}::test_other"
    (clean_root / "ci/expected-pytest-skips.txt").write_text(
        f"setup {node} # declared compatibility\n", encoding="utf-8",
    )
    (clean_root / "ci/expected-archive-windows-pytest-skips.txt").write_text("", encoding="utf-8")
    marker = f"@pytest.mark.skip(reason={skip_reason!r})\n" if skip_reason else ""
    (clean_root / relative).write_text(
        "import pytest\n"
        "def test_pass(): pass\n"
        "@pytest.mark.requires_git_checkout\n"
        "@pytest.mark.parametrize('case', ('one', 'two'))\n"
        "def test_needs_checkout(case): assert False\n"
        f"{marker}def test_other(): pass\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k absent")
    monkeypatch.setenv("PYTEST_PLUGINS", "unavailable_pytest_plugin")
    git_nodes = {f"{relative}::test_needs_checkout[{case}]" for case in ("one", "two")}
    plan = {relative: sorted({node, f"{relative}::test_pass"} | git_nodes)}
    binding = {"tree": "test-tree"}

    check = verify_archive._run_archive_python_files(clean_root, tmp_path, tmp_path / "native", plan, binding)

    assert check["status"] == status
    result, = check["results"]
    assert result["returnCode"] == 0
    assert sorted(result["execution"]["deselected"]) == sorted(git_nodes)
    if status == "passed":
        verify_archive.validate_archive_python_check(check, plan, binding, clean_root, str(clean_root))
    else:
        assert "unexpected pytest skip" in result["receiptError"]


def test_archive_file_cannot_pass_without_a_new_execution_receipt(tmp_path, monkeypatch):
    monkeypatch.setattr(verify_archive, "_archive_skip_phases", lambda *_args: {})
    monkeypatch.setattr(verify_archive, "historical_holds", lambda *_args: {})
    monkeypatch.setattr(verify_archive, "_run_complete", lambda *_args, **_kwargs: {
        "status": "passed", "returnCode": 0,
    })
    plan = {"tests/test_fixture.py": ["tests/test_fixture.py::test_pass"]}
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_fixture.py").write_text("def test_pass(): pass\n", encoding="utf-8")

    check = verify_archive._run_archive_python_files(tmp_path, tmp_path, tmp_path / "native", plan, {})

    assert check["status"] == "failed"
    assert "execution.json" in check["results"][0]["receiptError"]


def test_release_zip_cannot_include_local_browser_or_runtime_state(
    root: Path, tmp_path: Path
):
    spec = importlib.util.spec_from_file_location(
        "balootx_package_release_isolated",
        root / "scripts/package_release.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.ROOT = tmp_path
    (tmp_path / "src").mkdir()
    (tmp_path / "src/kept.txt").write_text("kept", encoding="utf-8")
    (tmp_path / "release").mkdir()
    with pytest.raises(FileNotFoundError, match="security-report.json"):
        module.build(tmp_path / "missing-security.zip")
    (tmp_path / "release/security-report.json").write_text(
        "{}\n", encoding="utf-8"
    )
    source_identity = {
        "revision": "a" * 40,
        "tree": "b" * 40,
        "scope": "git_visible_product_inputs_v1",
        "excludedPaths": ["release/"],
        "binding": "exact_git_head",
    }
    module.git_identity = lambda _root: source_identity
    module.verify_security = lambda _value, **_kwargs: None
    (tmp_path / "release/repository-archive-verification-failed.json").write_text(
        "{}\n", encoding="utf-8"
    )
    (tmp_path / "release/verification-report.json").write_text("{}\n", encoding="utf-8")
    for name in (
        "live-postgres-research-final.json",
        "verifier-container-run-final.exit.json",
        "verifier-image-build-final.exit.json",
        "verifier-preflight-scenario-final.json",
        "verifier-preflight-v20.json",
        "verifier-preflight.json",
    ):
        (tmp_path / "release" / name).write_text("{}\n", encoding="utf-8")
    for directory in ("private-inputs", ".codex-local", ".local-state", ".codex-tmp", ".playwright-cli", "output"):
        path = tmp_path / directory
        path.mkdir()
        (path / "private.txt").write_text("excluded", encoding="utf-8")
    for relative in (
        "assets/cards/packs/poker_double_backmarked_baloot_32/card.png",
        "src/baloot_platform/resources/assets/cards/packs/poker_double_backmarked_baloot_32/card.png",
    ):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("unresolved asset", encoding="utf-8")
    archive = module.build(tmp_path / "candidate.zip")
    with zipfile.ZipFile(archive) as zipped:
        names = zipped.namelist()
        manifest = json.loads(
            zipped.read(
                next(
                    name
                    for name in names
                    if name.endswith("/release/source-manifest.json")
                )
            )
        )
    assert any(name.endswith("/src/kept.txt") for name in names)
    assert any(name.endswith("/release/verification-report.json") for name in names)
    assert any(name.endswith("/release/security-report.json") for name in names)
    assert manifest["source"] == source_identity
    assert not any(
        f"/{directory}/" in name
        for name in names
        for directory in ("private-inputs", ".codex-local", ".local-state", ".codex-tmp", ".playwright-cli", "output")
    )
    assert not any("repository-archive-verification" in name for name in names)
    assert not any("live-postgres-research-" in name for name in names)
    assert not any("verifier-container-" in name for name in names)
    assert not any("verifier-image-build-" in name for name in names)
    assert not any("verifier-preflight" in name for name in names)
    assert not any("poker_double_backmarked_baloot_32" in name for name in names)


def test_supply_chain_inventory_covers_released_npm_and_bundled_assets(
    root: Path, tmp_path: Path
):
    sbom = tmp_path / "sbom.json"
    inventory = tmp_path / "licenses.json"
    subprocess.run(
        [
            sys.executable,
            str(root / "scripts/generate_supply_chain.py"),
            "--sbom-output",
            str(sbom),
            "--license-output",
            str(inventory),
        ],
        cwd=root,
        check=True,
    )
    value = json.loads(inventory.read_text(encoding="utf-8"))
    assert value["status"] == "passed"
    assert value["unresolvedReleasedComponents"] == []
    assert value["componentCount"] == len(value["components"])
    components = value["components"]
    ecosystems = {item.get("baloot:ecosystem") for item in components}
    asset_kinds = {item.get("baloot:asset-kind") for item in components}
    assert {"python", "npm"} <= ecosystems
    assert {
        "font",
        "playing-card-pack",
        "professional-video-svg",
        "voice-pack",
    } <= asset_kinds
    goodall = next(item for item in components if item["name"] == "goodall_modern_baloot_32")
    assert goodall["baloot:released"] == "true"
    unresolved_pack = next(
        (
            item
            for item in components
            if item["name"] == "poker_double_backmarked_baloot_32"
        ),
        None,
    )
    unresolved_manifest = (
        root / "assets/cards/packs/poker_double_backmarked_baloot_32/manifest.json"
    )
    if unresolved_manifest.is_file():
        assert unresolved_pack is not None
        assert unresolved_pack["baloot:released"] == "false"
        assert unresolved_pack["scope"] == "excluded-unresolved-asset"
    else:
        assert unresolved_pack is None


def test_authored_and_packaged_card_pack_profiles_disable_unresolved_assets(root: Path):
    import yaml

    paths = (
        root / "configs/assets/card_packs.yaml",
        root / "src/baloot_platform/resources/configs/assets/card_packs.yaml",
    )
    profiles = [yaml.safe_load(path.read_text(encoding="utf-8")) for path in paths]
    assert profiles[0] == profiles[1]
    for profile in profiles:
        assert profile["default_pack"] == "goodall_modern_baloot_32"
        assert profile["packs"]["goodall_modern_baloot_32"]["enabled"] is True
        assert profile["packs"]["poker_double_backmarked_baloot_32"]["enabled"] is False


def _episode(rules, convention):
    return generate_episode(
        rules,
        convention,
        bundle_hash=rules.sha256,
        request=ScenarioRequest.governed(
            seed=73,
            contract=Contract.HOKUM,
            buyer=Seat.SOUTH,
            trump_suit=Suit.HEARTS,
            require_project=False,
            requested_samples=3,
            exact_allocation_limit=120,
            exact_search_max_remaining=3,
            max_seed_attempts=30,
        ),
    )


def test_episode_spec_covers_shuffle_buy_projects_play_and_score(rules, convention):
    data = _episode(rules, convention).to_dict()
    assert data["shuffle"]["algorithm"]
    assert len(data["shuffle"]["deckOrder"]) == 32
    assert len(data["shuffle"]["deckCommitment"]) == 64
    assert data["purchaseCard"] and data["buyer"] and data["declarer"]
    assert data["firstLeader"] in {"north", "west", "south", "east"}
    assert data["contract"] == "hokum" and data["trumpSuit"] == "hearts"
    assert len(data["initialFive"]) == 4 and all(len(cards) == 5 for cards in data["initialFive"].values())
    assert len(data["initialHands"]) == 4 and all(len(cards) == 8 for cards in data["initialHands"].values())
    assert len(data["completedTricks"]) == 8
    assert sum(len(trick["plays"]) for trick in data["completedTricks"]) == 32
    assert data["roundScore"]["awardedPoints"]
    event_types = [event["type"] for event in data["events"]]
    for required in (
        "round_created", "deck_shuffled", "purchase_card_exposed", "initial_deal_complete",
        "contract_purchased", "final_deal_complete", "project_holdings_detected",
        "play_started", "round_scored",
    ):
        assert required in event_types


def test_effective_bundle_hash_tracks_rules_conventions_and_video_settings():
    base = VideoJobRequest(contract="hokum", trumpSuit="hearts")
    _, _, _, base_hash = _rules_for(base)
    variants = (
        VideoJobRequest(contract="hokum", trumpSuit="hearts", theme="royal"),
        VideoJobRequest(contract="hokum", trumpSuit="hearts", firstLeaderPolicy="buyer"),
        VideoJobRequest(contract="hokum", trumpSuit="hearts", conventionProfile="experimental_weighting"),
        VideoJobRequest(contract="hokum", trumpSuit="hearts", fps=30),
    )
    assert all(_rules_for(item)[3] != base_hash for item in variants)
    assert len({base_hash, *(_rules_for(item)[3] for item in variants)}) == 5


def test_video_job_visible_defaults_come_from_governed_video_copy():
    request = VideoJobRequest()
    copy = api_module.ACTIVE_BUNDLE.video["localizations"]
    assert request.titleAr == copy["video.decision.challenge_title"]
    assert request.questionAr == copy["video.decision.challenge_question"]


def test_theme_selection_changes_resolved_colors():
    _, _, emerald, _ = _rules_for(VideoJobRequest(contract="hokum", trumpSuit="hearts", theme="emerald"))
    _, _, royal, _ = _rules_for(VideoJobRequest(contract="hokum", trumpSuit="hearts", theme="royal"))
    assert emerald["selected_theme"] == "emerald"
    assert royal["selected_theme"] == "royal"
    assert emerald["colors"] != royal["colors"]


def test_friendly_configuration_normalizes_disabled_dependencies():
    candidate = VideoJobRequest.model_validate({"contract": "sun", "rulesProfile": "sun_only", "projectsEnabled": False})
    assert candidate.trumpSuit == "auto"
    assert not candidate.projectsEnabled and not candidate.balootEnabled and not candidate.requireProject


@pytest.mark.parametrize(
    ("model", "payload"),
    (
        (ChallengeRenderRequest, {"width": 1080, "height": 1080}),
        (ChallengeRenderRequest, {"width": 1080, "height": 1280}),
        (HistoricalReplayRenderRequest, {"width": 720, "height": 1920}),
        (ClipRequest, {"width": 1920, "height": 1080}),
        (ClipRequest, {"width": 1080}),
    ),
)
def test_all_release_request_models_reject_non_mobile_canvas(model, payload):
    with pytest.raises(ValueError):
        model.model_validate(payload)


def test_all_release_request_models_accept_governed_mobile_canvas():
    assert ChallengeRenderRequest(width=1080, height=1920)
    assert HistoricalReplayRenderRequest(width=720, height=1280)
    assert ClipRequest(width=1080, height=1920)
    assert ClipRequest()


def test_studio_exposes_supported_profiles_and_configured_leader(root: Path):
    text = (root / "src/baloot_platform/service/static/studio.html").read_text(encoding="utf-8")
    assert 'value="hard_facts_only"' in text
    assert 'value="experimental_display"' in text
    assert 'value="experimental_weighting"' in text
    assert 'id="configuredFirstLeader"' in text
    assert "premium_video" in text
    assert "premium_match_v4" not in text
    assert "premium_pillow" not in text


def test_local_rate_limiter_and_metrics(monkeypatch):
    monkeypatch.setenv("BALOOT_ENV", "production")
    monkeypatch.setenv("BALOOT_RATE_LIMIT_PER_MINUTE", "1")
    with api_module._RATE_LOCK:
        api_module._RATE_EVENTS.clear()
    client = TestClient(app)
    guest = api_module.IDENTITY.create_guest("rate-limit-test")
    client.cookies.set("baloot_session", guest["session"]["token"])
    assert client.get("/api/v1/plugins").status_code == 200
    limited = client.get("/api/v1/plugins")
    assert limited.status_code == 429 and int(limited.headers["retry-after"]) >= 1
    assert client.get("/healthz").status_code == 200
    metrics = client.get("/metrics")
    assert metrics.status_code == 200 and "baloot_http_requests_total" in metrics.text


def test_bundle_is_immutable_content_addressed_and_complete(root: Path):
    bundle = build_bundle(root)
    assert len(bundle.sha256) == 64
    expected = {"rules", "conventions", "analysis", "video", "game", "product", "security", "runtime", "strategy", "ml", "storage", "agents", "learning", "challenge", "history", "audit", "difficulty", "belief", "challenge_contracts", "database", "duplicate", "match_value", "identity", "shared", "live", "adjudication", "hitl", "certification", "benchmark", "operations", "configuration", "performance"}
    assert set(bundle.components) == expected
    assert bundle.rules.data["profile"]["status"] == "researched_default_unratified"
    assert bundle.video["renderer_plugin"] == "premium_video"


def test_zero_valued_enums_serialize_without_becoming_null(rules):
    from baloot_platform.analysis.models import HardDeduction, InformationState
    from baloot_platform.core.engine import BalootEngine
    from baloot_platform.core.models import BidRecord

    record = BidRecord(
        round_index=1,
        turn_index=0,
        seat=Seat.NORTH,
        action="hokum",
        contract=Contract.HOKUM,
        trump=Suit.SPADES,
        bidder=Seat.NORTH,
        buyer=Seat.NORTH,
    ).to_dict()
    assert record["trumpSuit"] == "spades"
    assert record["bidder"] == "north"
    assert record["buyer"] == "north"

    deduction = HardDeduction("void_suit", Seat.NORTH, Suit.SPADES, 1.0, "regression").to_dict()
    assert deduction["seat"] == "north" and deduction["suit"] == "spades"

    engine = BalootEngine(rules)
    state = engine.create_round(seed=211, dealer=Seat.SOUTH)
    engine.shuffle_and_initial_deal(state)
    assert engine.bid_and_complete_deal(
        state,
        forced_contract=Contract.HOKUM,
        forced_buyer=Seat.NORTH,
        forced_trump=Suit.SPADES,
    )
    assert state.buyer == Seat.NORTH
    assert state.trump_suit == Suit.SPADES
    engine.prepare_projects(state)
    info = InformationState.from_complete(state, state.current_player)
    assert info.to_dict()["trumpSuit"] == "spades"


def test_explicit_north_seat_is_not_replaced_by_current_player(rules):
    from baloot_platform.core.engine import BalootEngine

    engine = BalootEngine(rules)
    state = engine.create_round(seed=217, dealer=Seat.EAST)
    engine.shuffle_and_initial_deal(state)
    assert engine.bid_and_complete_deal(
        state,
        forced_contract=Contract.SUN,
        forced_buyer=Seat.SOUTH,
    )
    engine.prepare_projects(state)
    assert state.current_player == Seat.NORTH
    first = engine.legal_moves(state)[0]
    engine.play_card(state, first)
    assert state.current_player == Seat.WEST
    assert engine.legal_moves(state, Seat.NORTH) == ()
    assert engine.legal_moves(state, Seat.WEST)


def test_episode_exposes_all_purchase_and_contract_roles(rules, convention):
    data = _episode(rules, convention).to_dict()
    assert data["winningBidder"] in {"north", "west", "south", "east"}
    assert data["contractOwner"] == data["buyer"]
    assert data["purchaseRecipient"] == data["buyer"]
    assert data["roundResult"]["winner"] == data["roundScore"]["winner"]
    purchased = next(event for event in data["events"] if event["type"] == "contract_purchased")
    assert purchased["winningBidder"] == data["winningBidder"]
    assert purchased["contractOwner"] == data["contractOwner"]
    assert purchased["purchaseRecipient"] == data["purchaseRecipient"]
