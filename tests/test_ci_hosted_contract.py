"""Hosted workflow policy and its fail-closed producer contract."""
import ast
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from importlib.machinery import BYTECODE_SUFFIXES, EXTENSION_SUFFIXES
from io import BytesIO
from ipaddress import IPv4Address, IPv6Address
from itertools import permutations
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tomllib
from types import SimpleNamespace
from xml.etree import ElementTree
from zipfile import ZipFile

import pytest
import yaml
from jsonschema import Draft202012Validator, ValidationError

from ci import commit_screen, critical_review, flaky_quarantine, flaky_quarantine_evidence, source_literals
from ci import review_verdict_poster, tier3
from scripts import ci_scope
from scripts import run_heavy_pytest, run_isolated_pytest
from scripts import run_required_pytest
from scripts import verify_archive, verify_qa_journey
import asan_verifier_integration


FLAKY_NODE = "tests/test_example.py::test_example"
QUARANTINE_DAY = date(2026, 12, 14)
QUARANTINE_REPO = "BalootX/balootx-platform"


def quarantine_row(node=FLAKY_NODE):
    repo = f"https://github.com/{QUARANTINE_REPO}"
    return {
        "nodeid": node, "added": "2026-12-01", "expires": "2026-12-15", "bug": f"{repo}/issues/1",
        "reason": {
            "summary": "Observed both outcomes",
            "passedRun": f"{repo}/actions/runs/2", "failedRun": f"{repo}/actions/runs/3",
            "passedArtifact": 4, "failedArtifact": 5,
            "signature": {
                "nodeid": node, "exception": "builtins.AssertionError",
                "messageSha256": sha256(b"observed test failure").hexdigest(), "frames": [f"{node}#{'a' * 64}"],
            },
        },
    }


@pytest.fixture
def quarantine_config(root, tmp_path):
    (tmp_path / "AGENTS.md").write_bytes((root / "AGENTS.md").read_bytes())
    policy = tmp_path / flaky_quarantine.POLICY
    policy.parent.mkdir()
    critical_paths = Path(critical_review.POLICY_PATH)
    (tmp_path / critical_paths).write_bytes((root / critical_paths).read_bytes())
    workflows = tmp_path / ".github/workflows"
    workflows.mkdir(parents=True)
    for workflow in (root / ".github/workflows").glob("*.y*ml"):
        (workflows / workflow.name).write_bytes(workflow.read_bytes())
    (tmp_path / "tests").mkdir()
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\nmarkers =\n    quarantine_protected\n    quarantine_eligible\n", encoding="utf-8",
    )

    def write(rows):
        policy.write_text(json.dumps({"schemaVersion": 1, "tests": rows}), encoding="utf-8")
        declarations = {}
        for row in rows:
            file, _, node = row["nodeid"].partition("::")
            declarations.setdefault(file, set()).add(node.split("[", 1)[0].split("::")[-1])
        for file, names in declarations.items():
            (tmp_path / file).write_text(
                "import pytest\n" + "".join(
                    f"@pytest.mark.quarantine_eligible\ndef {name}(): pass\n" for name in sorted(names) if name
                ), encoding="utf-8",
            )
        return policy

    return write


@pytest.mark.parametrize(("change", "error"), [
    ({"bug": None}, "Bug issue"),
    ({"bug": "https://github.com/example/project/pull/1"}, "Bug issue"),
    ({"reason": "No run evidence"}, "run links"),
    ({"added": "20261201"}, "UTC date"),
    ({"expires": "2026-12-16"}, "14 days"),
    ({"nodeid": "tests/test_example.py"}, "exact repository pytest node ID"),
])
def test_flaky_quarantine_validates_entry_schema(tmp_path, quarantine_config, change, error):
    quarantine_config([quarantine_row() | change])
    with pytest.raises(ValueError, match=f"entry 1: .*{error}"):
        flaky_quarantine.load(tmp_path, today=QUARANTINE_DAY)


def test_flaky_quarantine_fails_closed_on_duplicate_keys_entries_and_overflow(tmp_path, quarantine_config):
    policy = quarantine_config([])
    for payload, error in (("{", "Expecting property name"),
                           ('{"schemaVersion":1,"tests":[],"tests":[]}', "duplicate key")):
        policy.write_text(payload, encoding="utf-8")
        with pytest.raises(ValueError, match=error):
            flaky_quarantine.load(tmp_path, today=QUARANTINE_DAY)
    quarantine_config([quarantine_row()] * 2)
    with pytest.raises(ValueError, match="unique"):
        flaky_quarantine.load(tmp_path, today=QUARANTINE_DAY)
    quarantine_config([quarantine_row(f"tests/test_example.py::test_{index}") for index in range(11)])
    with pytest.raises(ValueError, match="at most 10"):
        flaky_quarantine.load(tmp_path, today=QUARANTINE_DAY)


@pytest.mark.parametrize("node", [
    "tests/test_example.py::test_authorization",
    "tests/test_privacy.py::test_example",
    "tests/test_example.py::test_migrations",
    "tests/test_example.py::test_concurrent_requests",
    "tests/test_package_resources.py::test_example",
    "tests/test_nightly_candidates.py::test_example",
    "tests/test_ci_hosted_contract.py::test_example",
])
def test_flaky_quarantine_refuses_protected_names_and_project_enforcement(tmp_path, quarantine_config, node):
    quarantine_config([quarantine_row(node)])
    with pytest.raises(ValueError, match="protected test"):
        flaky_quarantine.load(tmp_path, today=QUARANTINE_DAY)


@pytest.mark.parametrize("node", [
    "tests/test_v8_api_sakka.py::test_operator_jobs_and_media_require_role_and_tenant_over_http_and_grpc",
    "tests/test_mcp_builtin.py::test_mcp_tool_failures_keep_safe_refusals_and_task_errors",
    "tests/test_configuration_postgres_migration_v25.py::test_v25_preserves_published_predecessor_migration_bytes",
    "tests/test_combined_finalist_policy_pilot.py::test_atomic_checkpoint_retries_while_a_real_reader_denies_delete",
    "tests/test_job_leases.py::test_reclaimed_job_rejects_stale_worker_events",
    "tests/test_v20_state_of_art_closure.py::test_v20_live_store_rejects_stale_writes_and_preserves_events",
    "tests/test_configuration_draft_governance.py::test_postgres_draft_patch_uses_same_optimistic_contract",
    "tests/test_configuration_draft_governance.py::test_sqlite_draft_patch_uses_etag_and_keeps_published_immutable",
    "tests/test_research_api_contract_closure.py::test_operator_audit_route_is_trusted_strict_and_integrity_checked",
    "tests/test_model_governance.py::test_governed_dataset_training_fails_closed_after_consent_withdrawal",
    "tests/test_research_audit_trace_retention.py::test_sqlite_old_draft_audit_schema_upgrades_without_losing_the_row",
    "tests/test_research_runtime_proposal_queue.py::test_parallel_queue_preserves_serial_data_hashes_and_closes_at_limit",
    "tests/test_research_ortools_nonplay_observation.py::test_project_disclosure_is_governed_and_path_dependent",
    "tests/test_observer_information_projection.py::test_runtime_rank_policy_is_optional_and_events_are_redacted",
    "tests/test_scene_timeline.py::test_scene_rejects_hidden_or_future_information",
    "tests/test_research_information_set_evidence.py::test_missing_action_or_hidden_state_method_fails_closed",
])
def test_existing_protected_contracts_are_ineligible(root, tmp_path, quarantine_config, node):
    path, name = node.split("::")
    assert any(isinstance(test, ast.FunctionDef) and test.name == name for test in ast.parse((root / path).read_bytes()).body)
    quarantine_config([quarantine_row(node)])
    with pytest.raises(ValueError, match="protected test"):
        flaky_quarantine.load(tmp_path, today=QUARANTINE_DAY)


def test_all_critical_and_fixed_workflow_test_nodes_are_protected(root, tmp_path, quarantine_config):
    protected = flaky_quarantine.protected_paths(root)
    assert {
        "tests/test_observer_information_projection.py", "tests/test_research_v4_observer_safety.py",
        "tests/test_research_information_set_evidence.py",
        "tests/test_scene_timeline.py", "tests/test_local_cpu_launcher.py", "tests/test_package_resources.py",
    } <= protected

    def test_nodes(path, body):
        for item in body:
            if isinstance(item, ast.ClassDef) and item.name.startswith("Test"):
                yield from test_nodes(f"{path}::{item.name}", item.body)
            elif isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test_"):
                yield f"{path}::{item.name}"

    for path in sorted(protected):
        source = root / path
        if source.is_file():
            for node in test_nodes(path, ast.parse(source.read_bytes()).body):
                quarantine_config([quarantine_row(node)])
                with pytest.raises(ValueError, match="protected test"):
                    flaky_quarantine.load(tmp_path, today=QUARANTINE_DAY)


def test_quarantine_refuses_unclassified_and_transitively_linked_tests(tmp_path, quarantine_config):
    file = tmp_path / "tests/test_example.py"
    quarantine_config([quarantine_row()])
    file.write_text("def test_example(): pass\n", encoding="utf-8")
    with pytest.raises(ValueError, match="declare quarantine eligibility"):
        flaky_quarantine.load(tmp_path, today=QUARANTINE_DAY)
    quarantine_config([quarantine_row()])
    assert FLAKY_NODE in flaky_quarantine.load(tmp_path, today=QUARANTINE_DAY)
    (tmp_path / "docs").mkdir()
    agents = tmp_path / "AGENTS.md"
    agents.write_text(
        agents.read_text(encoding="utf-8").replace(
            "| [Projection](tests/test_observer_information_projection.py)",
            "| [Indirect enforcement](docs/rules.md#enforcement) and [Projection](tests/test_observer_information_projection.py)",
        ), encoding="utf-8",
    )
    (tmp_path / "docs/rules.md").write_text(
        "# Rules\n\n## Enforcement\n[See proof](receipt.md)\n", encoding="utf-8",
    )
    (tmp_path / "docs/receipt.md").write_text(
        "[Test](../tests/test_example.py#test_example) and [rules](rules.md#enforcement)\n", encoding="utf-8",
    )
    with pytest.raises(ValueError, match="protected test"):
        flaky_quarantine.load(tmp_path, today=QUARANTINE_DAY)


def capture_signature(root, source, *, node=FLAKY_NODE, **globals_):
    path = root / "tests/test_example.py"
    path.write_text(source, encoding="utf-8")
    exec(compile(source, str(path), "exec"), globals_)
    with pytest.raises((AssertionError, ValueError)) as failure:
        globals_[node.split("::")[-1]]()
    error = failure.value
    signature = flaky_quarantine.failure_signature(error, node, error.__traceback__, root)
    assert signature is not None
    return signature


@pytest.mark.parametrize(("day", "mode", "exit_code", "outcome", "summary_status"), [
    (14, "fail", 0, "quarantined", "call failed (non-blocking)"),
    (14, "pass", 0, "passed", "call passed"),
    (14, "ordinary_failure", 1, "quarantined", "call failed (non-blocking)"),
    (14, "teardown_failure", 1, "quarantined", "teardown failed"),
    (14, "different_message", 1, "failed", "call failed"),
    (14, "different_type", 1, "failed", "call failed"),
    (14, "shared_helper", 1, "failed", "call failed"),
    (14, "empty_message", 1, "failed", "call failed"),
    (14, "call_skip", 1, "skipped", "call skipped"),
    (14, "setup_skip", 1, None, "setup skipped"),
    (14, "setup_failure", 1, None, "setup failed"),
    (14, "collection_failure", 2, None, None),
    (14, "usage_failure", 4, None, None),
    (15, "fail", 1, "failed", "call failed"),
    (14, "protected", 4, None, None),
    (14, "observer_protected", 4, None, None),
    (14, "unclassified", 4, None, None),
    (14, "runtime_unclassified", 4, None, None),
    (14, "missing", 4, None, None),
    (15, "deselected", 4, None, None),
    (14, "invalid", 4, None, None),
])
def test_flaky_quarantine_pytest_execution(
    root, tmp_path, quarantine_config, monkeypatch, day, mode, exit_code, outcome, summary_status,
):
    node = ("tests/test_research_information_set_evidence.py::test_missing_action_or_hidden_state_method_fails_closed"
            if mode == "observer_protected" else FLAKY_NODE)
    if mode == "missing":
        node += "[absent]"
    test_file, test_name = node.split("::")
    test_name = test_name.split("[", 1)[0]
    row = quarantine_row(node)
    if mode == "invalid":
        row.pop("bug")
    (tmp_path / "conftest.py").write_text(
        "from datetime import date\nfrom functools import partial\nfrom pathlib import Path\n"
        "from ci import flaky_quarantine\n"
        "flaky_quarantine.load = partial(flaky_quarantine.load, "
        f"root=Path(__file__).parent, today=date(2026, 12, {day}))\n"
        + ("def pytest_collection_modifyitems(items):\n"
           "    for item in items:\n"
           "        item.own_markers.clear()\n" if mode == "runtime_unclassified" else ""),
        encoding="utf-8",
    )
    source = "from pathlib import Path\nimport pytest\n"
    if mode == "shared_helper":
        helper = "def shared():\n    raise AssertionError('observed test failure')\n"
        sites = "    if original_site:\n        shared()\n    else:\n        shared()\n"
        row["reason"]["signature"] = capture_signature(tmp_path, helper + "def test_example():\n" + sites, original_site=True)
        source += "original_site = False\n" + helper
    elif mode in {"fail", "ordinary_failure", "teardown_failure"}:
        row["reason"]["signature"] = capture_signature(
            tmp_path, "def test_example():\n    raise AssertionError('observed test failure')\n",
        )
    if mode == "teardown_failure":
        source += "@pytest.fixture(autouse=True)\ndef cleanup():\n    yield\n    assert False, 'cleanup failure'\n"
    if mode in {"setup_skip", "setup_failure"}:
        operation = "pytest.skip('setup skip')" if mode == "setup_skip" else "raise RuntimeError('setup failure')"
        source += f"@pytest.fixture(autouse=True)\ndef fixture():\n    {operation}\n"
    if mode == "collection_failure":
        source += "raise RuntimeError('collection failure')\n"
    if mode == "protected":
        source += "pytestmark = pytest.mark.quarantine_protected\n"
    if mode != "unclassified":
        source += "@pytest.mark.quarantine_eligible\n"
    source += f"def {test_name}():\n    with Path('calls').open('a') as calls:\n        calls.write('call\\n')\n"
    if mode == "call_skip":
        source += "    pytest.skip('call skip')\n"
    elif mode == "shared_helper":
        source += sites
    elif mode != "pass":
        exception = "ValueError" if mode == "different_type" else "AssertionError"
        message = {"different_message": "unrelated test failure", "empty_message": ""}.get(mode, "observed test failure")
        source += f"    raise {exception}({message!r})\n"
    if mode in {"ordinary_failure", "deselected"}:
        source += "def test_other():\n    assert False, 'ordinary test failure'\n"
    quarantine_config([row])
    (tmp_path / test_file).write_text(source, encoding="utf-8")
    summary = tmp_path / "summary.md"
    receipt = tmp_path / "execution.json"
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")}
    env.update(PYTHONPATH=str(root), PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", GITHUB_STEP_SUMMARY=str(summary),
               BALOOT_CI_NODE_RECEIPT=str(receipt), **{flaky_quarantine.ENABLED: "1"})
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-qx", "-p", "ci.pytest_quarantine",
         "-p", "scripts.run_heavy_pytest", test_file,
         *(["--quarantine-nonexistent"] if mode == "usage_failure" else []),
         *(["-k", "test_other"] if mode == "deselected" else [])],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == exit_code, result.stdout + result.stderr
    if summary_status is None:
        error = {"protected": "names a protected test", "observer_protected": f"protected test: {node}",
                 "unclassified": "declare quarantine eligibility", "runtime_unclassified": "declare quarantine eligibility",
                 "missing": "were not collected",
                 "invalid": "entry 1", "deselected": "were deselected", "collection_failure": "collection failure",
                 "usage_failure": "unrecognized arguments: --quarantine-nonexistent"}
        assert error[mode] in result.stdout + result.stderr
        assert not (tmp_path / "calls").exists() and not summary.exists()
        return

    execution = json.loads(receipt.read_bytes())
    assert execution["exitstatus"] == exit_code
    assert f"**{summary_status}**" in summary.read_text(encoding="utf-8")
    if outcome is None:
        assert not (tmp_path / "calls").exists()
        assert [phase["phase"] for phase in execution["reports"][FLAKY_NODE]] == ["setup", "teardown"]
        return
    assert (tmp_path / "calls").read_text(encoding="utf-8") == "call\n"
    call = execution["reports"][FLAKY_NODE][1]
    assert call["outcome"] == outcome
    if day == 15:
        assert "expired" in summary.read_text(encoding="utf-8")
    if outcome == "quarantined":
        assert "QUARANTINED FAILURE" in result.stdout and "observed test failure" in call["longrepr"]
    if mode == "shared_helper":
        signature = row["reason"]["signature"]
        observed = call["failureSignature"]
        assert observed["messageSha256"] == signature["messageSha256"] and observed["exception"] == signature["exception"]
        assert observed["frames"][0].split("#")[0] == FLAKY_NODE
        assert observed["frames"][0] != signature["frames"][0]
        assert observed["frames"][1:] == signature["frames"][1:]
    if mode == "ordinary_failure":
        assert "ordinary test failure" in result.stdout
    if mode == "teardown_failure":
        assert "cleanup failure" in result.stdout
    if exit_code == 0:
        entries = flaky_quarantine.load(tmp_path, today=QUARANTINE_DAY)
        monkeypatch.setenv(flaky_quarantine.ENABLED, "1")
        monkeypatch.setattr(flaky_quarantine, "load", lambda: entries)
        assert run_isolated_pytest.validate_execution(execution, allow_quarantine=True)["callCount"] == 1
        run_heavy_pytest.validate_execution([FLAKY_NODE], execution, allow_quarantine=True)
        if outcome == "quarantined":
            entries.clear()
            with pytest.raises(ValueError, match="failed test phases"):
                run_isolated_pytest.validate_execution(execution, allow_quarantine=True)
            with pytest.raises(ValueError, match="did not pass"):
                run_heavy_pytest.validate_execution([FLAKY_NODE], execution, allow_quarantine=True)


def test_flaky_quarantine_keeps_listed_files_in_scoped_ci(monkeypatch):
    row = quarantine_row("tests/test_analysis_signals.py::test_example")
    monkeypatch.setattr(ci_scope, "has_repository_reference", lambda *_: False)
    monkeypatch.setattr(flaky_quarantine, "load", lambda _: {row["nodeid"]: row | {"active": False}})
    assert ci_scope.scoped_plan({"docs/example.md"})["tests"] == ["tests/test_analysis_signals.py"]


def test_quarantine_expiry_is_reported_without_any_collection(tmp_path, quarantine_config):
    quarantine_config([quarantine_row()])
    active = flaky_quarantine.load(tmp_path, today=QUARANTINE_DAY)
    expired = flaky_quarantine.load(tmp_path, today=date(2026, 12, 15))
    assert flaky_quarantine_evidence.expiry_summary(active, QUARANTINE_DAY) == ""
    assert f"**expired** on 2026-12-15 UTC. Failures block for <code>{FLAKY_NODE}</code>" in (
        flaky_quarantine_evidence.expiry_summary(expired, date(2026, 12, 15))
    )


def test_required_quarantine_receipts_reject_missing_calls_and_skips():
    other = "tests/test_example.py::test_other"
    passing = [{"phase": phase, "outcome": "passed", "xfail": False} for phase in ("setup", "call", "teardown")]
    receipt = {"exitstatus": 0, "collectionIssues": [], "deselected": [],
               "collected": [other], "reports": {other: passing}}
    with pytest.raises(ValueError, match="missing from the execution receipt"):
        run_isolated_pytest.validate_execution(receipt, required_nodes=[FLAKY_NODE])
    with pytest.raises(ValueError, match="missing or unexpected nodes ran"):
        run_heavy_pytest.validate_execution([FLAKY_NODE, other], receipt)
    receipt["collected"].append(FLAKY_NODE)
    receipt["reports"][FLAKY_NODE] = [
        {"phase": "setup", "outcome": "skipped", "xfail": False, "skipReason": "expected elsewhere"}, passing[2],
    ]
    with pytest.raises(ValueError, match="unexpected pytest skip"):
        run_isolated_pytest.validate_execution(receipt, required_nodes=[FLAKY_NODE])


def test_archive_release_verification_refuses_even_a_matching_quarantined_call(monkeypatch):
    call = {"phase": "call", "outcome": "quarantined", "xfail": False,
            "failureSignature": quarantine_row()["reason"]["signature"]}
    phases = [{"phase": phase, "outcome": "passed", "xfail": False} for phase in ("setup", "teardown")]
    phases.insert(1, call)
    execution = {"exitstatus": 0, "collectionIssues": [], "deselected": [],
                 "collected": [FLAKY_NODE], "reports": {FLAKY_NODE: phases}}
    monkeypatch.setenv(flaky_quarantine.ENABLED, "1")
    monkeypatch.setattr(run_isolated_pytest, "quarantined_call", lambda node, event: node == FLAKY_NODE and event == call)
    assert run_isolated_pytest.validate_execution(execution, allow_quarantine=True)["callCount"] == 1
    with pytest.raises(ValueError, match="failed test phases"):
        verify_archive._validate_archive_file({"returnCode": 0, "execution": execution}, [FLAKY_NODE], set())
    with pytest.raises(ValueError, match="failed test phases"):
        run_isolated_pytest.validate_execution(execution)


def test_quarantine_is_enabled_only_in_workflow_steps_that_schedule_listed_tests(root):
    ci = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())
    guard = (root / ".github/workflows/main-fast.yml").read_text(encoding="utf-8")
    assert flaky_quarantine.ENABLED not in guard and flaky_quarantine.ENABLED not in ci["env"]
    enabled = {name for name, job in ci["jobs"].items() if any(
        step.get("env", {}).get(flaky_quarantine.ENABLED) == "1" for step in job.get("steps", [])
    )}
    assert enabled == {"python-fast-run", "python-affected", "python-backend-run", "python-heavy"}
    verifier = [name for name, job in ci["jobs"].items() if any(
        step.get("env", {}).get("BALOOT_CI_VERIFY_QUARANTINE") == "1" for step in job.get("steps", [])
    )]
    assert verifier == ["python-coverage"]
    assert "permissions" not in ci["jobs"]["preflight"]


@pytest.mark.parametrize("fault", [
    None, "wrong_repo", "missing_run", "wrong_run", "unrelated_artifact", "wrong_node", "skipped_call", "bad_digest",
    "two_passes", "wrong_signature", "absent_signature", "xfail",
    "different_provider_head", "different_tested_revision", "different_lane", "failed_passing_teardown",
    "failed_failing_teardown", "missing_setup",
    "retention_one_second_inside", "retention_at_cutoff", "retention_one_second_past",
])
def test_flaky_run_links_require_exact_node_execution(monkeypatch, fault):
    admitted_at = datetime(2026, 12, 14, 12, tzinfo=UTC)
    seconds_left = {
        "retention_one_second_inside": 1, "retention_at_cutoff": 0, "retention_one_second_past": -1,
    }.get(fault, 86400)
    row = quarantine_row()
    reason = row["reason"]
    prefix = f"repos/{QUARANTINE_REPO}"
    responses = {}
    if fault == "wrong_repo":
        reason["passedRun"] = "https://github.com/example/project/actions/runs/2"
    for run_id, label in ((2, "passed"), (3, "failed")):
        run_path = f"{prefix}/actions/runs/{run_id}"
        responses[run_path] = {
            "id": run_id, "repository": {"full_name": QUARANTINE_REPO},
            "path": ".github/workflows/ci.yml", "status": "completed",
            "head_sha": "b" * 40 if label == "failed" and fault == "different_provider_head" else "a" * 40,
        }
        head = responses[run_path]["head_sha"]
        if fault == "missing_run":
            responses.pop(run_path)
        if fault == "wrong_run" and label == "failed":
            responses[run_path]["id"] = 9
        node = "tests/test_example.py::test_other" if fault == "wrong_node" else FLAKY_NODE
        outcome = {"skipped_call": "skipped", "two_passes": "passed"}.get(fault, label)
        call = {"phase": "call", "outcome": outcome, "xfail": fault == "xfail"}
        if label == "failed" and fault != "absent_signature":
            signature = reason["signature"]
            call["failureSignature"] = signature | {"messageSha256": "0" * 64} if fault == "wrong_signature" else signature
        stream = BytesIO()
        teardown = ("failed" if (label, fault) in {
            ("passed", "failed_passing_teardown"), ("failed", "failed_failing_teardown"),
        } else "passed")
        phases = [
            {"phase": "setup", "outcome": "passed", "xfail": False},
            call,
            {"phase": "teardown", "outcome": teardown, "xfail": False},
        ]
        if fault == "missing_setup":
            phases.pop(0)
        with ZipFile(stream, "w") as archive:
            archive.writestr("test_example.execution.json", json.dumps({
                "collected": [node], "deselected": [], "collectionIssues": [],
                "reports": {node: phases}, "exitstatus": int(outcome == "failed" or teardown == "failed"),
                "testedRevision": "d" * 40 if label == "failed" and fault == "different_tested_revision" else "c" * 40,
            }))
        raw = stream.getvalue()
        artifact_id = reason[label + "Artifact"]
        path = f"{prefix}/actions/artifacts/{artifact_id}"
        responses[path] = {
            "id": artifact_id, "expired": False, "size_in_bytes": len(raw),
            "name": "python-fast-run-3.12-1" if label == "failed" and fault == "different_lane" else "python-fast-run-3.13-1",
            "expires_at": (admitted_at + timedelta(seconds=seconds_left)).isoformat().replace("+00:00", "Z"),
            "digest": "sha256:" + ("0" * 64 if fault == "bad_digest" else sha256(raw).hexdigest()),
            "workflow_run": {"id": 9 if fault == "unrelated_artifact" else run_id, "head_sha": head},
        }
        responses[f"{path}/zip"] = raw

    def fake_api(path, *, binary=False):
        if path not in responses:
            raise ValueError("GitHub refused the evidence read")
        response = responses[path]
        assert binary == isinstance(response, bytes)
        return response

    monkeypatch.setattr(flaky_quarantine_evidence, "api", fake_api)
    if fault and fault != "retention_one_second_inside":
        message = "unavailable at admission" if seconds_left <= 0 else re.escape(FLAKY_NODE)
        with pytest.raises(ValueError, match=message):
            flaky_quarantine_evidence.verify({FLAKY_NODE: row}, QUARANTINE_REPO, admitted_at=admitted_at)
    else:
        flaky_quarantine_evidence.verify({FLAKY_NODE: row}, QUARANTINE_REPO, admitted_at=admitted_at)


@pytest.mark.parametrize("changed", [False, True])
def test_receipt_expiry_does_not_gate_unchanged_or_expired_rows(tmp_path, monkeypatch, quarantine_config, changed):
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz):
            assert tz == UTC
            return datetime(2026, 12, 14, tzinfo=UTC)

    original = quarantine_row()
    active = quarantine_row()
    if changed:
        active["reason"]["summary"] = "Updated admission evidence"
    expired = quarantine_row("tests/test_example.py::test_expired") | {"added": "2026-11-30", "expires": "2026-12-14"}
    quarantine_config([active, expired])
    base = tmp_path / "base-policy.json"
    base.write_text(json.dumps({"schemaVersion": 1, "tests": [original]}), encoding="utf-8")
    summary = tmp_path / "summary.md"
    verified = []
    load = flaky_quarantine.load
    monkeypatch.setattr(flaky_quarantine, "load", lambda **kwargs: load(tmp_path, **kwargs))
    monkeypatch.setattr(flaky_quarantine_evidence, "datetime", FixedClock)
    def verify(entries, repo, *, admitted_at):
        assert admitted_at == FixedClock.now(UTC)
        verified.extend(entries)

    monkeypatch.setattr(flaky_quarantine_evidence, "verify", verify)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_REPOSITORY", QUARANTINE_REPO)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    if changed:
        monkeypatch.setenv("GH_TOKEN", "test-only")
    flaky_quarantine_evidence.main(tmp_path, base)
    assert verified == ([FLAKY_NODE] if changed else [])
    assert expired["nodeid"] in summary.read_text(encoding="utf-8")


def test_flaky_signature_survives_unrelated_line_insertion(tmp_path):
    (tmp_path / "tests").mkdir()
    source = "def test_example():\n    helper()\n\ndef helper():\n    raise ValueError('message  with spacing')\n"
    shifted = "\n# Unrelated line above the test\n" + source.replace("    helper()", "    unrelated = 1\n    helper()")
    signature = capture_signature(tmp_path, source)
    assert signature == capture_signature(tmp_path, shifted)
    assert signature["messageSha256"] == sha256(b"message with spacing").hexdigest()
    assert [frame.split("#")[0] for frame in signature["frames"]] == [FLAKY_NODE, "tests/test_example.py::helper"]


def test_flaky_signature_normalizes_runtime_message_whitespace(tmp_path):
    (tmp_path / "tests").mkdir()
    source = "def test_example():\n    raise ValueError(message)\n"
    assert capture_signature(tmp_path, source, message="some  text\n") == capture_signature(tmp_path, source, message="some text")


def test_flaky_signature_stays_with_the_surviving_branch_after_a_call_is_deleted(tmp_path):
    (tmp_path / "tests").mkdir()
    source = ("def test_example():\n    if first:\n        helper()\n    else:\n        helper()\n\n"
              "def helper():\n    raise ValueError('same')\n")
    removed = capture_signature(tmp_path, source, first=True)
    surviving = capture_signature(tmp_path, source, first=False)
    edited = source.replace("    if first:\n        helper()", "    if first:\n        pass")
    assert surviving == capture_signature(tmp_path, edited, first=False)
    assert not flaky_quarantine.covers_signature({"active": True, "reason": {"signature": removed}}, surviving)


def test_deleting_an_identical_call_in_the_same_branch_invalidates_the_signature(tmp_path):
    (tmp_path / "tests").mkdir()
    prefix = "def test_example():\n    helper()\n"
    helper = "\ndef helper():\n    calls.append(1)\n    if len(calls) == fail_at:\n        raise ValueError('same')\n"
    removed = capture_signature(tmp_path, prefix + "    helper()\n" + helper, calls=[], fail_at=1)
    surviving = capture_signature(tmp_path, prefix + helper, calls=[], fail_at=1)
    assert not flaky_quarantine.covers_signature({"active": True, "reason": {"signature": removed}}, surviving)


def test_flaky_signature_distinguishes_inline_calls_to_the_same_helper(tmp_path):
    (tmp_path / "tests").mkdir()
    source = "def test_example():\n    helper() if first else helper()\n\ndef helper():\n    raise ValueError('same')\n"
    left = capture_signature(tmp_path, source, first=True)
    right = capture_signature(tmp_path, source, first=False)
    assert left["frames"][0] != right["frames"][0]
    assert left["frames"][1:] == right["frames"][1:]
    assert not flaky_quarantine.covers_signature({"active": True, "reason": {"signature": left}}, right)


def test_flaky_signature_cannot_transfer_when_equal_condition_branches_are_reordered(tmp_path):
    (tmp_path / "tests").mkdir()

    def signature(order, failing_backend, node=FLAKY_NODE):
        source = (
            "def verify(backend):\n"
            "    if backend == failing_backend:\n"
            "        raise ValueError('same failure')\n\n"
            f"def {node.split('::')[-1]}():\n"
        )
        for backend in order:
            source += f"    if enabled:\n        backend = {backend!r}\n        verify(backend)\n"
        return capture_signature(tmp_path, source, node=node, enabled=True, failing_backend=failing_backend)

    original = signature("abc", "a")
    row = {"active": True, "reason": {"signature": original}}
    for order in permutations("abc"):
        for backend in "abc":
            if backend != "a":
                assert not flaky_quarantine.covers_signature(row, signature(order, backend))
        other = signature(order, "a", "tests/test_example.py::test_other")
        assert other["nodeid"] != original["nodeid"]
        assert not flaky_quarantine.covers_signature(row, other)


@pytest.mark.parametrize(("base_checker", "fault", "diagnostic"), [
    (True, None, None), (False, None, None), (False, "oversized", None),
    (True, "oversized", "at most 10"), (True, "etag", "protected test"),
    (True, "enforcement", "protected test"), (True, "observer", "protected test"),
    (True, "expiry", "14 days"), (True, "schema", "schemaVersion"),
    (True, "linked", "protected test"), (True, "unclassified", "declare quarantine eligibility"),
])
def test_quarantine_run_check_uses_protected_git_bytes(root, tmp_path, base_checker, fault, diagnostic):
    ci = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())
    step = next(step for step in ci["jobs"]["ci-gate"]["steps"]
                if step.get("name") == "Verify quarantine run links with protected policy")
    workspace = tmp_path / "checkout"
    workspace.mkdir()

    def git(*arguments):
        return subprocess.check_output(
            ["git", "-C", str(workspace), "-c", "user.name=CI Contract",
             "-c", "user.email=ci@example.invalid", "-c", "commit.gpgsign=false", *arguments], text=True, timeout=10,
        ).strip()

    git("init", "-q", "--initial-branch=main")
    policy = workspace / flaky_quarantine.POLICY
    policy.parent.mkdir()
    policy.write_text('{\n  "schemaVersion": 1,\n  "tests": []\n}\n', encoding="utf-8")
    helpers = ("ci/flaky_quarantine_evidence.py", "ci/flaky_quarantine.py", "ci/critical_review.py")
    authority = ("AGENTS.md", critical_review.POLICY_PATH, ".github/workflows/ci.yml")
    if base_checker:
        for path in helpers + authority:
            (workspace / path).parent.mkdir(parents=True, exist_ok=True)
            (workspace / path).write_bytes((root / path).read_bytes())
        if fault == "linked":
            agents = workspace / "AGENTS.md"
            agents.write_text(agents.read_text(encoding="utf-8").replace(
                "[Projection](tests/test_observer_information_projection.py)", "[Evidence](docs/enforcement.md)",
            ), encoding="utf-8")
            linked = workspace / "docs/enforcement.md"
            linked.parent.mkdir()
            linked.write_text("[Evidence test](../tests/test_example.py)\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "protected main")
    base = git("rev-parse", "HEAD")
    for path in helpers:
        (workspace / path).write_text("raise SystemExit('candidate checker ran')\n", encoding="utf-8")
    for path in authority:
        (workspace / path).parent.mkdir(parents=True, exist_ok=True)
        (workspace / path).write_text("candidate data\n", encoding="utf-8")
    nodes = {
        "etag": "tests/test_configuration_draft_governance.py::test_sqlite_draft_patch_uses_etag_and_keeps_published_immutable",
        "enforcement": "tests/test_package_resources.py::test_example",
        "observer": "tests/test_research_information_set_evidence.py::test_missing_action_or_hidden_state_method_fails_closed",
    }
    if fault:
        node = nodes.get(fault, FLAKY_NODE)
        test_file = workspace / node.split("::", 1)[0]
        test_file.parent.mkdir()
        marker = "" if fault == "unclassified" else "@pytest.mark.quarantine_eligible\n"
        test_file.write_text(f"import pytest\n{marker}def {node.split('::')[-1]}(): pass\n", encoding="utf-8")
        row = quarantine_row(node)
        if fault == "expiry":
            row["expires"] = "2026-12-16"
        entries = [row] * (11 if fault == "oversized" else 1)
        policy.write_text(json.dumps({"schemaVersion": 2 if fault == "schema" else 1, "tests": entries}), encoding="utf-8")
    if fault == "linked":
        (workspace / "docs/enforcement.md").write_text("Candidate removes the link.\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "candidate")
    env = dict(os.environ, RUNNER_TEMP=str(tmp_path), POLICY_BASE=base, GITHUB_SHA=git("rev-parse", "HEAD"),
               GITHUB_WORKSPACE=str(workspace))
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", step["run"]], cwd=workspace, env=env,
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == int(fault is not None), result.stdout + result.stderr
    assert "candidate checker ran" not in result.stdout + result.stderr
    if diagnostic:
        assert diagnostic in result.stderr


NO_QA_JOURNEY = "(!inputs.qa-journey || inputs.qa-journey == 'none')"


SYNTHETIC_ENDPOINT = "https://service.source-literal-fixture.internal/v1"
SCHEMA_DIALECT = "https://json-schema.org/draft/2020-12/schema"
ATTESTATION_TYPE = "https://in-toto.io/Statement/v1"
# RFC 2544 and RFC 5180 reserve these ranges for benchmarking.
SYNTHETIC_IP = str(IPv4Address(bytes((198, 18, 0, 17))))
SYNTHETIC_IPV6 = str(IPv6Address(bytes.fromhex("2001 0002 0000 0000 0000 0000 0000 0017")))


@pytest.mark.parametrize(("path", "source"), [
    ("src/client.py", '''
# https://service.source-literal-fixture.internal/comments
samples = [
    "http://127.0.0.1:5000", "https://a.localhost.", "http://[::1]", "http://0.0.0.0",
    "::", "::ffff:127.0.0.1", "192.0.2.1", "198.51.100.2", "203.0.113.3", "2001:db8::5",
    "https://docs.example.com", "https://example.net", "https://a.example.org",
    "https://a.example", "https://a.test", "https://a.invalid",
    "http:///no-host", "/relative/path", "custom://fixture.internal",
    "file://fixture.internal/home",
]
'''),
    ("src/client.py", f'value = "urn:ip:{SYNTHETIC_IP}"\n'),
    ("src/view.svg", '''
<!-- https://fixture.internal/comment -->
<svg xmlns="https://fixture.internal/svg" xmlns:xlink="https://fixture.internal/xlink"/>
'''),
    ("src/client.ts", '''
// https://fixture.internal/line
/* https://fixture.internal/block */
'''),
    ("schemas/probe.schema.json", json.dumps({
        "$id": SYNTHETIC_ENDPOINT,
        "$schema": SCHEMA_DIALECT,
        "$defs": {"item": {"$ref": SYNTHETIC_ENDPOINT}},
    })),
    ("src/statement.json", json.dumps({
        "_type": ATTESTATION_TYPE,
        "subject": [{"name": "sample", "digest": {"sha256": "0" * 64}}],
        "predicateType": SYNTHETIC_ENDPOINT,
        "predicate": {},
    })),
    ("migrations/001.sql", """
-- https://fixture.internal/comment
/* https://fixture.internal/block */
SELECT 'https://fixture.example';
"""),
])
def test_source_literal_standard_exclusions(path, source):
    assert list(source_literals.find_literals(path, source)) == []


@pytest.mark.parametrize(("path", "source", "expected"), [
    ("src/client.py", f'url = "{SYNTHETIC_ENDPOINT}"  # ignored\nip = "{SYNTHETIC_IP}"\nport = "{SYNTHETIC_IP}:8443"\n',
     [(1, SYNTHETIC_ENDPOINT), (2, SYNTHETIC_IP), (3, SYNTHETIC_IP)]),
    ("src/client.ts", 'const endpoint = "wss://service.source-literal-fixture.internal/v1";\n',
     [(1, "wss://service.source-literal-fixture.internal/v1")]),
    ("src/client.js", 'const endpoint = "//service.source-literal-fixture.internal/v1";\n',
     [(1, "//service.source-literal-fixture.internal/v1")]),
    ("migrations/001.sql", f"SELECT '[{SYNTHETIC_IPV6}]'::text;\n", [(1, SYNTHETIC_IPV6)]),
    ("src/view.html", f'<a href="{SYNTHETIC_ENDPOINT}">service</a>\n', [(1, SYNTHETIC_ENDPOINT)]),
    ("src/record.json", f'{{"endpoint": "{SYNTHETIC_ENDPOINT}"}}\n', [(1, SYNTHETIC_ENDPOINT)]),
])
def test_source_literal_reports_network_values_in_source(path, source, expected):
    assert list(source_literals.find_literals(path, source)) == expected


@pytest.mark.parametrize(("path", "source", "match_count"), [
    ("src/client.py", f'entry = {{"$ref": "{SYNTHETIC_ENDPOINT}", "predicateType": "{SYNTHETIC_ENDPOINT}"}}\n', 2),
    ("src/application.json", json.dumps({
        key: SYNTHETIC_ENDPOINT for key in ("$id", "$schema", "$ref", "_type", "predicateType")
    }), 5),
    ("schemas/probe.schema.json", json.dumps({
        "$schema": SCHEMA_DIALECT,
        "$defs": {"item": {"$ref": SYNTHETIC_ENDPOINT}},
        "examples": [{"$ref": SYNTHETIC_ENDPOINT}],
    }), 1),
    ("src/statement.json", json.dumps({
        "_type": ATTESTATION_TYPE,
        "subject": [{"name": "sample", "digest": {"sha256": "0" * 64}}],
        "predicateType": SYNTHETIC_ENDPOINT,
        "predicate": {"predicateType": SYNTHETIC_ENDPOINT},
    }), 1),
    ("src/view.html", (
        f'<script>const s = "<svg xmlns=\'{SYNTHETIC_ENDPOINT}\'/>";</script>'
        f'<div data-note="xmlns=\'{SYNTHETIC_ENDPOINT}\'"></div>'
        f'<div xmlns="{SYNTHETIC_ENDPOINT}"></div><svg xmlns="{SYNTHETIC_ENDPOINT}"></svg>'
    ), 3),
])
def test_source_literal_requires_real_identifier_context(path, source, match_count):
    assert list(source_literals.find_literals(path, source)) == [(1, SYNTHETIC_ENDPOINT)] * match_count


@pytest.mark.parametrize(("path", "source", "expected"), [
    ("schemas/probe.schema.json", json.dumps({
        "$schema": SCHEMA_DIALECT,
        "$id": SYNTHETIC_IP,
        "$defs": {"valid": {"$ref": SYNTHETIC_ENDPOINT}, "invalid": {"$ref": f"{SYNTHETIC_ENDPOINT}%zz"}},
    }), [SYNTHETIC_IP, f"{SYNTHETIC_ENDPOINT}%zz"]),
    ("schemas/probe.schema.json", json.dumps({
        "$schema": SCHEMA_DIALECT,
        "$defs": {
            "ipvfuture": {"$ref": "https://[v1.fixture:part!]/%41"},
            "uppercase": {"$ref": "https://[Vf.fixture:part!]/schema"},
            "ipv6": {"$ref": f"https://[{SYNTHETIC_IPV6}]/schema"},
            "invalid": {"$ref": "https://[v1.fixture%41]/schema"},
        },
    }), ["https://[v1.fixture%41]/schema"]),
    ("src/statement.json", json.dumps({
        "_type": ATTESTATION_TYPE,
        "subject": [{"name": "sample", "digest": {"sha256": "0" * 64}}],
        "predicateType": SYNTHETIC_IPV6,
    }), [SYNTHETIC_IPV6]),
    ("src/view.svg", f'<svg xmlns="{SYNTHETIC_IP}" xmlns:valid="{SYNTHETIC_ENDPOINT}"/>', [SYNTHETIC_IP]),
])
def test_source_literal_requires_valid_identifier_uri(path, source, expected):
    assert list(source_literals.find_literals(path, source)) == [(1, literal) for literal in expected]


@pytest.mark.parametrize("rows", [
    [{"path": "src/client.py", "literal": SYNTHETIC_ENDPOINT}],
    [{"path": "src/client.py", "literal": SYNTHETIC_ENDPOINT, "reason": " \t"}],
    [{"path": "../src/client.py", "literal": SYNTHETIC_ENDPOINT, "reason": "Synthetic reason"}],
    [{"path": "src/client.py", "literal": SYNTHETIC_ENDPOINT, "reason": reason}
     for reason in ("First reason", "Second reason")],
])
def test_source_literal_requires_valid_exact_allowlist_rows(root, monkeypatch, rows):
    base, candidate = "1" * 40, "2" * 40
    committed = {
        f"{base}:{source_literals.SCHEMA_PATH}": (root / source_literals.SCHEMA_PATH).read_bytes(),
        f"{candidate}:{source_literals.POLICY_PATH}": json.dumps({"schemaVersion": 1, "allowlist": rows}).encode(),
    }

    def git(command, path):
        assert command == "show"
        return committed[path]

    monkeypatch.setattr(source_literals, "git", git)
    with pytest.raises(source_literals.ScreenError, match="allowlist or its base schema is invalid") as error:
        source_literals.load_allowlist(base, candidate)
    assert SYNTHETIC_ENDPOINT not in str(error.value)


@pytest.mark.parametrize("attributes", [
    b"src/client.py\0linguist-generated\0set",
    b"src/client.py\0linguist-generated\0",
    b"src/client.py\0linguist-generated\0set\0extra\0",
])
def test_source_literal_rejects_malformed_attribute_triples(monkeypatch, attributes):
    def git(*args, input=None):
        if args[0] == "ls-tree":
            return b"100644 blob " + b"1" * 40 + b"\tsrc/client.py\0"
        assert args[2] == "check-attr"
        return attributes

    monkeypatch.setattr(source_literals, "git", git)
    with pytest.raises(ValueError):
        list(source_literals.source_blobs("2" * 40, "3" * 40))


@pytest.mark.parametrize(("fault", "diagnostic"), [
    ("ls-tree", "unterminated source tree record"),
    ("cat-file", "unexpected trailing source blob data"),
])
def test_source_literal_rejects_malformed_git_framing(monkeypatch, fault, diagnostic):
    oid = b"1" * 40
    path = b"src/client.py"
    payload = b"value = None\n"
    responses = {
        "ls-tree": b"100644 blob " + oid + b"\t" + path + b"\0",
        "-c": path + b"\0linguist-generated\0unspecified\0",
        "cat-file": oid + b" blob " + str(len(payload)).encode() + b"\n" + payload + b"\n",
    }
    if fault == "ls-tree":
        responses[fault] = responses[fault][:-1]
    else:
        responses[fault] += b"trailing"

    monkeypatch.setattr(source_literals, "git", lambda command, *args, input=None: responses[command])
    with pytest.raises(source_literals.ScreenError, match=diagnostic):
        list(source_literals.source_blobs("2" * 40, "3" * 40))


@pytest.mark.parametrize("metadata", [
    b"100664 blob " + b"1" * 40,
    b"100644 commit " + b"1" * 40,
    b"100644  blob " + b"1" * 40,
    b"100644 blob " + b"1" * 39,
    b"100644 blob " + b"z" * 40,
    b"100644 blob " + b"0" * 40,
])
def test_source_literal_validates_excluded_tree_records(monkeypatch, metadata):
    def git(command, *args, input=None):
        assert command == "ls-tree"
        return metadata + b"\tdocs/guide.md\0"

    monkeypatch.setattr(source_literals, "git", git)
    with pytest.raises(source_literals.ScreenError, match="invalid source tree record"):
        list(source_literals.source_blobs("2" * 40, "3" * 40))


def test_source_literal_rejects_duplicate_tree_paths_before_source_filtering(monkeypatch):
    def git(command, *args, input=None):
        assert command == "ls-tree"
        return b"120000 blob " + b"1" * 40 + b"\tdocs/guide.md\0" + b"100644 blob " + b"2" * 40 + b"\tdocs/guide.md\0"

    monkeypatch.setattr(source_literals, "git", git)
    with pytest.raises(source_literals.ScreenError, match="duplicate source tree path"):
        list(source_literals.source_blobs("2" * 40, "3" * 40))


def test_source_literal_rejects_duplicate_event_keys(tmp_path, monkeypatch):
    payload = tmp_path / "event.json"
    payload.write_text('{"pull_request":{"base":{"sha":"first","sha":"second"}}}', encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(payload))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_SHA", "3" * 40)
    monkeypatch.setattr(source_literals, "screen", lambda *args: pytest.fail("Screened an ambiguous event"))

    with pytest.raises(SystemExit, match="could not read or verify the Git event inputs") as error:
        source_literals.main()
    assert "first" not in str(error.value)
    assert "second" not in str(error.value)


@pytest.mark.parametrize("event_name", ["pull_request", "merge_group"])
def test_source_literal_checks_the_event_tree_with_base_exclusions(root, tmp_path, monkeypatch, capsys, event_name):
    def git(*args, input=None):
        return subprocess.run(
            ["git", "--no-replace-objects", *args],
            cwd=tmp_path, input=input, check=True, capture_output=True, timeout=10,
        ).stdout

    def write(path, content):
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, encoding="utf-8")

    def commit(message):
        git("add", "--all")
        git("commit", "-qm", message)
        return git("rev-parse", "HEAD").decode("ascii").strip()

    git("init", "-qb", "main", "--template=")
    git("config", "user.name", "Synthetic CI")
    git("config", "user.email", "ci@example.com")
    git("config", "commit.gpgsign", "false")
    git("config", "core.hooksPath", str(tmp_path / "unused-hooks"))
    attributes = "src/generated.js linguist-generated\nsrc/source.js linguist-generated=false\n"
    write(".gitattributes", attributes)
    write(source_literals.SCHEMA_PATH, (root / source_literals.SCHEMA_PATH).read_text(encoding="utf-8"))
    write(source_literals.POLICY_PATH, (root / source_literals.POLICY_PATH).read_text(encoding="utf-8"))
    base = commit("Install screening policy")
    git("switch", "-qc", "topic")

    literal_source = f'value = "{SYNTHETIC_ENDPOINT}"\n'
    write(".gitattributes", attributes + "src/client.py linguist-generated\n")
    write(source_literals.SCHEMA_PATH, "{}")
    write(source_literals.POLICY_PATH, json.dumps({"schemaVersion": 1, "allowlist": [{
        "path": "src/approved.py", "literal": SYNTHETIC_ENDPOINT, "reason": "Synthetic reviewer-approved endpoint",
    }]}))
    for path in (
        "src/client.py", "src/approved.py", "src/generated.js", "configs/sample.json",
        "src/baloot_platform/resources/configs/sample.json", "tests/probe.py", "sdk/go/client_test.go",
        "src/dashboard/e2e/flows.spec.ts", "src/dashboard/tsconfig.tests.json",
    ):
        write(path, literal_source)
    write("src/source.js", f'const ip = "{SYNTHETIC_IP}";\n')
    head = commit("Add synthetic source literals")
    if event_name == "pull_request":
        git("switch", "-q", "main")
        git("merge", "--no-ff", "--no-edit", "topic")
        candidate = git("rev-parse", "HEAD").decode("ascii").strip()
        event = {"pull_request": {"base": {"sha": base}, "head": {"sha": head}}}
    else:
        candidate = head
        event = {"merge_group": {"base_sha": base, "head_sha": head}}
    write("src/client.py", "value = None\n")
    monkeypatch.chdir(tmp_path)

    with pytest.raises(source_literals.ScreenError, match="Move source network literals"):
        source_literals.screen(event_name, event, candidate)
    output = capsys.readouterr().out
    assert output.splitlines() == ['Network literal in "src/client.py":1.', 'Network literal in "src/source.js":1.']
    assert SYNTHETIC_ENDPOINT not in output
    assert SYNTHETIC_IP not in output
    with pytest.raises(source_literals.ScreenError, match="checkout must match the event commit"):
        source_literals.screen(event_name, event, base)


@pytest.fixture
def codeowners_rules(root):
    text = (root / ".github/CODEOWNERS").read_text(encoding="utf-8")
    return [line.split() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def test_codeowners_covers_hosted_ci_and_release_controls(root, codeowners_rules):
    assert all(owners == ["@BalootX/maintainers"] for _, *owners in codeowners_rules)
    paths = {pattern for pattern, *_ in codeowners_rules}
    assert "/" not in paths and "*" not in paths
    workflow_scripts = {
        "/" + script
        for workflow in (root / ".github/workflows").glob("*.yml")
        for script in re.findall(r"\bscripts/[\w.]+\.py\b", workflow.read_text(encoding="utf-8"))
    }
    required = {
        "/.github/", "/ci/", "/scripts/__init__.py", "/scripts/*/",
        "/scripts/run_required_pytest.py", "/scripts/run_local_capped.ps1",
        "/tests/conftest.py", "/tests/test_ci_hosted_contract.py",
        "/scripts/remotion_image_parity.py", "/tests/test_remotion_image_parity.py", "/tests/test_remotion_image_parity/",
        "/*.py", "/src/*.py", "/*/__init__.py", "/src/*/__init__.py",
        "/*/__init__.pyc", "/src/*/__init__.pyc", "/*/__init__*.so", "/src/*/__init__*.so",
        "/*/__init__*.pyd", "/src/*/__init__*.pyd",
        "/*.pyw", "/src/*.pyw", "/*/__init__.pyw", "/src/*/__init__.pyw",
        "/__pycache__/", "/src/__pycache__/", "/*/__pycache__/", "/src/*/__pycache__/", "/src/scripts/",
        "/*.pth", "/src/*.pth", "/pytest.ini", "/.pytest.ini", "/pytest.toml", "/.pytest.toml",
        "/setup.cfg", "/tox.ini", "/tests/setup.cfg", "/tests/tox.ini", "/tests/pyproject.toml",
        "/tests/pytest.ini", "/tests/.pytest.ini", "/tests/pytest.toml", "/tests/.pytest.toml",
        "/tests/deterministic_work.py", "/tests/conftest/", "/tests/deterministic_work/",
        "/tests/test_ci_hosted_contract/", "/tests/test_repository_structure/", "/tests/test_media_render_artifact/",
        "/tests/__pycache__/", "**/.npmrc",
        "/src/baloot_platform/service/foundry_dashboard/scripts/check-generated-api.mjs",
        "/src/baloot_platform/video/remotion/scripts/", "/scripts/render_remotion_plugin_parity.py",
        "/scripts/render_research_notice.py", "/scripts/render_research_scenario_v4_goldens.py",
        "/scripts/render_kickoff.py", "/scripts/render-kickoff.json", "/scripts/render-kickoff.schema.json",
        "/scripts/verify_professional_flagship.py", "/scripts/verify_professional_decision_clip.py",
        "/scripts/verify_professional_video_prototypes.py",
        "/scripts/build_reproducible_wheel.py", "/scripts/package_release*.py", "/scripts/verify_release*.py",
        "/scripts/check_release_readiness.py", "/scripts/migrate_postgres.py", "/migrations/", "/Dockerfile",
        "/pyproject.toml", "/sdk/go/go.mod", "/sdk/typescript/package.json",
        "/src/baloot_platform/service/foundry_dashboard/package.json",
        "/src/baloot_platform/service/foundry_dashboard/package-lock.json",
        "/src/baloot_platform/video/remotion/package.json", "/src/baloot_platform/video/remotion/package-lock.json",
    }
    suffixes = {".so", ".pyd", ".pyc"}  # Linux and Windows, including ABI-tagged variants.
    suffixes.update("." + suffix.rsplit(".", 1)[1] for suffix in (*EXTENSION_SUFFIXES, *BYTECODE_SUFFIXES))
    required.update(f"/{scope}*{suffix}" for scope in ("", "scripts/", "src/", "tests/") for suffix in suffixes)
    assert required | workflow_scripts <= paths


def test_codeowners_matches_gate_import_package_and_non_source_shadows(tmp_path, codeowners_rules):
    # These paths are evaluated as Git patterns without creating or importing modules.
    paths = [
        "scripts/run_isolated_pytest/__init__.py",
        "scripts/__pycache__/run_isolated_pytest.cpython-312.pyc",
        "scripts/run_heavy_pytest.abi3.so",
        "scripts/run_isolated_pytest.cp313-win_amd64.pyd",
        "scripts/run_isolated_pytest.pyc",
        "src/scripts/run_isolated_pytest/__init__.py",
        "tests/deterministic_work/__init__.py",
        "tests/.pytest.toml",
        ".npmrc",
        "src/baloot_platform/video/remotion/.npmrc",
    ]
    subprocess.run(["git", "init", "-q", "--template=", str(tmp_path)], check=True, timeout=10)
    patterns = [pattern for pattern, *owners in codeowners_rules if owners == ["@BalootX/maintainers"]]
    (tmp_path / ".gitignore").write_text("\n".join(patterns) + "\n", encoding="utf-8")
    result = subprocess.run(
        ["git", "-c", "core.excludesFile=", "check-ignore", "--no-index", "--stdin", "-z"],
        cwd=tmp_path, input="\0".join([*paths, "scripts/benchmark_agent_symmetry.py", ""]).encode(),
        capture_output=True, check=True, timeout=10,
    )
    assert result.stdout.decode().split("\0") == [*paths, ""]


def test_ci_shard_verifiers_use_python_safe_path(root):
    source = ast.parse((root / "scripts/render_release.py").read_bytes())
    shard = next(node for node in source.body if isinstance(node, ast.FunctionDef) and node.name == "render_ci_shard")
    commands = [
        node.elts for node in ast.walk(shard)
        if isinstance(node, ast.List) and node.elts and ast.unparse(node.elts[0]) == "sys.executable"
    ]
    assert len(commands) == 3
    assert all(len(command) >= 3 and ast.unparse(command[1]) == "'-P'" for command in commands)


@pytest.fixture
def commit_identity_policy(root):
    return json.loads((root / "ci/commit-identities.json").read_bytes())


def test_commit_identity_policy_schema(root, commit_identity_policy):
    policy = commit_identity_policy
    schema = json.loads((root / "schemas/contracts/commit-identities-v1.schema.json").read_bytes())
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    validator.validate(policy)
    rows = policy["identities"]
    assert len({(row["name"], row["email"]) for row in rows}) == len(rows)
    for invalid in ([], [0], [True], ["123"], [123, 123]):
        with pytest.raises(ValidationError):
            validator.validate({**policy, "pullRequestOpenerIds": invalid})
    _, domain = rows[0]["email"].split("@", 1)
    test_domain = "example.test"
    for field, invalid in (
        ("name", "Fixture *"), ("name", "Fixture Bot\n"),
        ("email", f"fixture@{test_domain}"), ("email", f"noreply@{test_domain}\n"),
        ("email", f"fixture@{domain}.{test_domain}"), ("reason", " "),
    ):
        with pytest.raises(ValidationError):
            validator.validate({**policy, "identities": [{**rows[0], field: invalid}]})


def test_commit_identity_schema_limits_dependabot_signoff(root, commit_identity_policy):
    policy = commit_identity_policy
    schema = json.loads((root / "schemas/contracts/commit-identities-v1.schema.json").read_bytes())
    validator = Draft202012Validator(schema)
    scoped, = (row for row in policy["identities"] if row["use"] == "Signed-off-by")
    assert scoped["name"] == "dependabot[bot]"
    validator.validate({**policy, "identities": [scoped]})
    local, domain = scoped["email"].split("@", 1)
    for field, invalid in (
        ("use", "all"), ("use", "Co-authored-by"), ("use", "author"), ("use", "committer"),
        ("name", "Dependabot Fixture"), ("email", f"{local}+fixture@{domain}"),
    ):
        with pytest.raises(ValidationError):
            validator.validate({**policy, "identities": [{**scoped, field: invalid}]})


SCREEN_NAME = "Screen Fixture Bot"
SCREEN_DOMAIN = "example.test"
SCREEN_ADDRESS = f"noreply@{SCREEN_DOMAIN}"
SCREEN_IDENTITY = f"{SCREEN_NAME} <{SCREEN_ADDRESS}>"
OTHER_ADDRESS = f"unlisted@{SCREEN_DOMAIN}"
DEPENDABOT_NAME = "dependabot[bot]"
SCREEN_OPENER_ID = 10001


@pytest.fixture
def screen_history(tmp_path, monkeypatch, root, commit_identity_policy):
    def git(*args):
        return subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, timeout=10).stdout

    def commit(message, *, author=SCREEN_IDENTITY, committer=SCREEN_ADDRESS, committer_name=SCREEN_NAME):
        git("-c", f"user.name={committer_name}", "-c", f"user.email={committer}", "commit",
            "--allow-empty", "-qm", message, f"--author={author}")
        return git("rev-parse", "HEAD").decode("ascii").strip()

    git("init", "-qb", "main")
    git("config", "user.name", SCREEN_NAME)
    git("config", "user.email", SCREEN_ADDRESS)
    git("config", "commit.gpgsign", "false")
    monkeypatch.setenv("GIT_AUTHOR_DATE", "2025-01-01T00:00:00Z")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2025-01-01T00:00:00Z")
    legacy = commit("Existing history", author=f"Unlisted <{OTHER_ADDRESS}>")
    schema = tmp_path / commit_screen.SCHEMA_PATH
    schema.parent.mkdir(parents=True)
    schema.write_bytes((root / commit_screen.SCHEMA_PATH).read_bytes())
    policy = tmp_path / commit_screen.POLICY_PATH
    policy.parent.mkdir()
    row = {"name": SCREEN_NAME, "email": SCREEN_ADDRESS, "use": "all", "reason": "Synthetic test identity"}
    provider_rows = [
        entry for entry in commit_identity_policy["identities"] if entry["name"] in {DEPENDABOT_NAME, "GitHub"}
    ]
    provider_addresses = {(entry["name"], entry["use"]): entry["email"] for entry in provider_rows}
    policy.write_text(json.dumps({
        "schemaVersion": 1, "pullRequestOpenerIds": [SCREEN_OPENER_ID], "identities": [row, *provider_rows],
    }), encoding="utf-8")
    git("add", ".")
    base = commit("Install identity policy")
    git("update-ref", "refs/remotes/origin/main", base)
    git("switch", "-qc", "topic")
    monkeypatch.setattr(commit_screen, "git", git)
    return SimpleNamespace(git=git, commit=commit, base=base, legacy=legacy, policy=policy, schema=schema, row=row,
                           provider_addresses=provider_addresses)


def screen_push(before, head, *, branch="topic", commits=(), forced=False):
    deleted = head == commit_screen.ZERO
    return {
        "ref": f"refs/heads/{branch}", "after": head, "before": before,
        "created": before == commit_screen.ZERO, "deleted": deleted, "forced": forced,
        "repository": {"default_branch": "main"}, "commits": [{"id": sha} for sha in commits],
        "head_commit": None if deleted else {"id": head},
    }


def screen_pull_request(history, head, opener):
    history.git("switch", "-q", "main")
    history.git("merge", "--no-ff", "topic", "-m", "PR merge checkout")
    candidate = history.git("rev-parse", "HEAD").decode("ascii").strip()
    pr = {"base": {"sha": history.base}, "head": {"sha": head}}
    if opener is not None:
        pr["user"] = opener
    return candidate, {"pull_request": pr}


@pytest.mark.parametrize(("message", "overrides", "field"), [
    ("Change", {"author": f"Other Bot <{SCREEN_ADDRESS}>"}, "author"),
    ("Change", {"committer": OTHER_ADDRESS}, "committer"),
    (f"Change\n\nCo-authored-by: Wrong Bot <{SCREEN_ADDRESS}>", {}, "Co-authored-by"),
    (f"Change\n\nSigned-off-by: Screen Fixture Bot <{OTHER_ADDRESS}>", {}, "Signed-off-by"),
    (f"Change\n\nReviewed-by: Screen Fixture Bot <{OTHER_ADDRESS}>", {}, "trailer #1"),
    ("Change\n\nSigned-off-by: Missing address", {}, "Signed-off-by"),
    ("Change\n\nCo-authored-by: Missing address", {}, "Co-authored-by"),
    ("Change\n\nReviewed-by: Missing address", {}, "trailer #1"),
    ("Change\n\nTested-by: Missing address", {}, "trailer #1"),
    ("Change\n\nAuthor: Missing address", {}, "trailer #1"),
    ("Change\n\nCc: Missing address", {}, "trailer #1"),
    (f"Change\n\nContact {OTHER_ADDRESS} for details.", {}, "message"),
    (f"Change\n\nCo-authored-by: {SCREEN_IDENTITY}\nSigned-off-by: {SCREEN_IDENTITY}\n"
     f"Reviewed-by: {SCREEN_IDENTITY}\nCc: {SCREEN_IDENTITY}\nRefs: #1", {}, None),
])
def test_commit_screen_checks_identity_pairs_and_message(screen_history, message, overrides, field, capsys):
    history = screen_history
    head = history.commit(message, **overrides)
    event = screen_push(history.base, head)
    if field is None:
        commit_screen.screen("push", event, head)
        assert "Screened 1 commits" in capsys.readouterr().out
    else:
        with pytest.raises(commit_screen.ScreenError, match=f"Commit {head} {field}") as error:
            commit_screen.screen("push", event, head)
        assert OTHER_ADDRESS not in str(error.value)


@pytest.mark.parametrize("shape", ["branch", "squash", "folded"])
def test_commit_screen_accepts_dependabot_signoff_shapes(screen_history, shape, capsys):
    history = screen_history
    author_address = history.provider_addresses[(DEPENDABOT_NAME, "all")]
    signer_address = history.provider_addresses[(DEPENDABOT_NAME, "Signed-off-by")]
    author = f"{DEPENDABOT_NAME} <{author_address}>"
    separator = "\n " if shape == "folded" else " "
    message = f"Update a dependency\n\nSigned-off-by: {DEPENDABOT_NAME}{separator}<{signer_address}>"
    if shape == "squash":
        message += f"\nCo-authored-by: {author}"
    head = history.commit(message, author=author, committer_name="GitHub",
                          committer=history.provider_addresses[("GitHub", "all")])
    if shape == "squash":
        commit_screen.screen("merge_group", {"merge_group": {"base_sha": history.base, "head_sha": head}}, head)
    else:
        commit_screen.screen("push", screen_push(history.base, head), head)
    assert "Screened 1 commits" in capsys.readouterr().out


@pytest.mark.parametrize("case", [
    "author", "committer", "co-author", "other-trailer", "cc", "message", "wrong-name", "lookalike",
    "extra-value",
])
def test_commit_screen_restricts_the_dependabot_signoff_use(screen_history, case):
    history = screen_history
    mailbox = history.provider_addresses[(DEPENDABOT_NAME, "Signed-off-by")]
    signer = f"{DEPENDABOT_NAME} <{mailbox}>"
    local, domain = mailbox.split("@", 1)
    lookalike = f"{local}+fixture@{domain}"
    cases = {
        "author": ("Update", {"author": signer}, "author"),
        "committer": ("Update", {"committer_name": DEPENDABOT_NAME, "committer": mailbox}, "committer"),
        "co-author": (f"Update\n\nCo-authored-by: {signer}", {}, "Co-authored-by"),
        "other-trailer": (f"Update\n\nReviewed-by: {signer}", {}, "trailer #1"),
        "cc": (f"Update\n\nCc: {signer}", {}, "trailer #1"),
        "message": (f"Update\n\nContact {mailbox} for details.\n\nSigned-off-by: {signer}", {}, "message"),
        "wrong-name": (f"Update\n\nSigned-off-by: Dependabot Fixture <{mailbox}>", {}, "Signed-off-by"),
        "lookalike": (f"Update\n\nSigned-off-by: {DEPENDABOT_NAME} <{lookalike}>", {}, "Signed-off-by"),
        "extra-value": (f"Update\n\nSigned-off-by: {signer}\u2028Extra text", {}, "Signed-off-by"),
    }
    message, overrides, field = cases[case]
    head = history.commit(message, **overrides)
    with pytest.raises(commit_screen.ScreenError, match=f"Commit {head} {field}") as error:
        commit_screen.screen("push", screen_push(history.base, head), head)
    assert mailbox not in str(error.value)
    assert lookalike not in str(error.value)


def test_commit_screen_checks_the_merge_group_range(screen_history):
    history = screen_history
    earlier = history.commit("Earlier group entry", author=f"Wrong Bot <{SCREEN_ADDRESS}>")
    head = history.commit(f"Queue candidate\n\nCo-authored-by: Wrong Bot <{SCREEN_ADDRESS}>")
    event = {"merge_group": {"base_sha": history.base, "head_sha": head}}
    with pytest.raises(commit_screen.ScreenError) as error:
        commit_screen.screen("merge_group", event, head)
    assert f"Commit {earlier} author" in str(error.value)
    assert f"Commit {head} Co-authored-by" in str(error.value)
    assert history.legacy not in str(error.value)


def test_commit_screen_for_a_new_branch_requires_history_after_the_trusted_base(screen_history, capsys):
    history = screen_history
    first = history.commit("First pushed commit")
    head = history.commit("Last pushed commit")
    event = screen_push(commit_screen.ZERO, head, commits=(first, head))
    commit_screen.screen("push", event, head)
    assert "Screened 2 commits" in capsys.readouterr().out
    broken = history.commit("Later push", author=f"Wrong Bot <{SCREEN_ADDRESS}>")
    event = screen_push(commit_screen.ZERO, broken, commits=(first, head, broken))
    with pytest.raises(commit_screen.ScreenError, match=f"Commit {broken} author"):
        commit_screen.screen("push", event, broken)


def test_commit_screen_rejects_an_omitted_commit_outside_the_trusted_base(screen_history):
    history = screen_history
    first = history.commit("First topic commit")
    history.commit("Second topic commit")
    head = history.commit("Pushed tip")
    event = screen_push(commit_screen.ZERO, head, commits=(first, head))
    with pytest.raises(commit_screen.ScreenError, match="must cover all commits outside the trusted base"):
        commit_screen.screen("push", event, head)


@pytest.mark.parametrize(("case", "diagnostic"), [
    ("missing-list", "needs a commit list"),
    ("wrong-list-type", "needs a commit list"),
    ("missing-id", "needs a commit list"),
    ("invalid-id", "full commit SHA"),
    ("inconsistent-created", "consistent branch creation and deletion metadata"),
    ("missing-head-record", "consistent head commit metadata"),
    ("empty-ahead", "must cover all commits outside the trusted base"),
    ("missing-head", "must include the pushed head"),
    ("duplicate", "unique IDs"),
    ("too-many", "GitHub payload limit"),
    ("unrelated", "outside the pushed head history"),
    ("tag", "must identify commit objects"),
])
def test_commit_screen_rejects_invalid_new_branch_selection(screen_history, case, diagnostic):
    history = screen_history
    head = history.commit("Pushed change")
    event = screen_push(commit_screen.ZERO, head, commits=(head,))
    if case == "missing-list":
        event.pop("commits")
    elif case == "wrong-list-type":
        event["commits"] = {"id": head}
    elif case == "missing-id":
        event["commits"] = [{}]
    elif case == "invalid-id":
        event["commits"] = [{"id": "HEAD"}]
    elif case == "inconsistent-created":
        event["created"] = False
    elif case == "missing-head-record":
        event["head_commit"] = None
    elif case == "empty-ahead":
        event["commits"] = []
    elif case == "missing-head":
        event["commits"] = [{"id": history.base}]
    elif case == "duplicate":
        event["commits"] *= 2
    elif case == "too-many":
        event["commits"] *= 2048
    elif case == "unrelated":
        history.git("switch", "-qc", "other", history.base)
        unrelated = history.commit("Different branch")
        history.git("switch", "-q", "topic")
        event["commits"].append({"id": unrelated})
    elif case == "tag":
        history.git("tag", "-a", "fixture", "-m", "Fixture tag", head)
        tag = history.git("rev-parse", "refs/tags/fixture").decode("ascii").strip()
        event["commits"].append({"id": tag})
    with pytest.raises(commit_screen.ScreenError, match=diagnostic):
        commit_screen.screen("push", event, head)


def test_commit_screen_accepts_empty_new_branch_at_trusted_tip(screen_history, capsys):
    history = screen_history
    event = screen_push(commit_screen.ZERO, history.base)
    commit_screen.screen("push", event, history.base)
    assert "Screened 0 commits" in capsys.readouterr().out


def test_commit_screen_accepts_consistent_topic_deletion(screen_history, capsys):
    history = screen_history
    event = screen_push(history.legacy, commit_screen.ZERO)
    commit_screen.screen("push", event, history.base)
    assert "Screened 0 commits. The branch was deleted." in capsys.readouterr().out


@pytest.mark.parametrize(("overrides", "diagnostic"), [
    ({"ref": "refs/tags/fixture"}, "needs a branch ref"),
    ({"ref": "refs/heads/topic..invalid"}, "needs valid branch refs"),
    ({"ref": "refs/heads/main"}, "consistent branch creation and deletion metadata"),
    ({"repository": {}}, "needs a branch ref"),
    ({"before": "HEAD"}, "full commit SHA"),
    ({"before": commit_screen.ZERO}, "consistent branch creation and deletion metadata"),
    ({"after": "1" * 40}, "consistent branch creation and deletion metadata"),
    ({"created": True}, "consistent branch creation and deletion metadata"),
    ({"deleted": "true"}, "consistent branch creation and deletion metadata"),
    ({"deleted": False}, "consistent branch creation and deletion metadata"),
    ({"forced": True}, "deletion must have no pushed commits"),
    ({"commits": [{"id": "1" * 40}]}, "deletion must have no pushed commits"),
    ({"head_commit": {"id": commit_screen.ZERO}}, "deletion must have no pushed commits"),
])
def test_commit_screen_rejects_contradictory_deletion(screen_history, overrides, diagnostic):
    history = screen_history
    event = {**screen_push(history.legacy, commit_screen.ZERO), **overrides}
    with pytest.raises(commit_screen.ScreenError, match=diagnostic):
        commit_screen.screen("push", event, history.base)


@pytest.mark.parametrize("case", ["duplicate", "already-reachable", "unrelated"])
def test_commit_screen_rejects_invalid_branch_update_records(screen_history, case):
    history = screen_history
    head = history.commit("Pushed change")
    unexpected = head if case == "duplicate" else history.base
    if case == "unrelated":
        history.git("switch", "-qc", "other", history.base)
        unexpected = history.commit("Other branch")
        history.git("switch", "-q", "topic")
    event = screen_push(history.base, head, commits=(head, unexpected))
    with pytest.raises(commit_screen.ScreenError, match="unique IDs within the Git update range"):
        commit_screen.screen("push", event, head)


def test_commit_screen_rejects_non_commit_previous_tip(screen_history):
    history = screen_history
    history.git("tag", "-a", "previous", "-m", "Fixture tag", history.base)
    tag = history.git("rev-parse", "refs/tags/previous").decode("ascii").strip()
    head = history.commit("Pushed change")
    with pytest.raises(commit_screen.ScreenError, match="previous tip must be a commit object"):
        commit_screen.screen("push", screen_push(tag, head, commits=(head,), forced=True), head)


@pytest.mark.parametrize("forced", [False, True])
def test_commit_screen_requires_force_metadata_for_non_fast_forward(screen_history, forced, capsys):
    history = screen_history
    before = history.commit("Previous branch tip")
    history.git("switch", "-qc", "rewrite", history.base)
    first = history.commit("Rewritten first commit")
    head = history.commit("Rewritten tip")
    event = screen_push(before, head, branch="rewrite", commits=(first, head), forced=forced)
    if forced:
        commit_screen.screen("push", event, head)
        assert "Screened 2 commits" in capsys.readouterr().out
    else:
        with pytest.raises(commit_screen.ScreenError, match="non-forced branch update must be a fast-forward"):
            commit_screen.screen("push", event, head)


def test_commit_screen_checks_unlisted_commits_in_a_truncated_update(screen_history, capsys):
    history = screen_history
    history.commit("Omitted allowed commit")
    head = history.commit("Reported tip")
    commit_screen.screen("push", screen_push(history.base, head, commits=(head,)), head)
    assert "Screened 2 commits" in capsys.readouterr().out

    omitted = history.commit("Omitted unlisted commit", author=f"Wrong Bot <{SCREEN_ADDRESS}>")
    later = history.commit("Later reported tip")
    with pytest.raises(commit_screen.ScreenError, match=f"Commit {omitted} author"):
        commit_screen.screen("push", screen_push(head, later, commits=(later,)), later)


def test_commit_screen_accepts_a_forced_rewind_with_no_new_commits(screen_history, capsys):
    history = screen_history
    before = history.commit("Previous branch tip")
    history.git("checkout", "--detach", history.base)
    event = screen_push(before, history.base, forced=True)
    commit_screen.screen("push", event, history.base)
    assert "Screened 0 commits" in capsys.readouterr().out


@pytest.mark.parametrize("event_name", ["pull_request", "push"])
def test_commit_screen_does_not_use_candidate_policy(screen_history, event_name):
    history = screen_history
    changed_row = {**history.row, "name": "Wrong Bot"}
    history.policy.write_text(json.dumps({
        "schemaVersion": 1, "pullRequestOpenerIds": [SCREEN_OPENER_ID], "identities": [changed_row],
    }), encoding="utf-8")
    history.schema.write_text("{}", encoding="utf-8")
    history.git("add", ".")
    head = history.commit("Change the identity policy", author=f"Wrong Bot <{SCREEN_ADDRESS}>")
    if event_name == "pull_request":
        candidate, event = screen_pull_request(history, head, {"id": SCREEN_OPENER_ID, "type": "Bot"})
    else:
        candidate = head
        history.git("update-ref", "refs/remotes/origin/main", candidate)
        event = screen_push(history.base, candidate, branch="main")
    with pytest.raises(commit_screen.ScreenError, match=f"Commit {head} author"):
        commit_screen.screen(event_name, event, candidate)


@pytest.mark.parametrize(("opener", "approved"), [
    ({"type": "Bot", "id": SCREEN_OPENER_ID}, True),
    ({"type": "Bot", "id": SCREEN_OPENER_ID + 1}, False),
    ({"type": "User", "id": SCREEN_OPENER_ID}, False),
    ({"type": "Bot", "id": str(SCREEN_OPENER_ID)}, False),
    ({"type": "Bot", "id": True}, False),
    ({"type": "Bot"}, False),
    ({"id": SCREEN_OPENER_ID}, False),
    (None, False),
])
def test_commit_screen_uses_base_policy_for_pull_request_opener(screen_history, opener, approved, capsys):
    history = screen_history
    policy = json.loads(history.policy.read_bytes())
    policy["pullRequestOpenerIds"] = [SCREEN_OPENER_ID + 1]
    history.policy.write_text(json.dumps(policy), encoding="utf-8")
    history.git("add", str(history.policy))
    head = history.commit("Change the candidate opener policy")
    candidate, event = screen_pull_request(history, head, opener)
    if approved:
        commit_screen.screen("pull_request", event, candidate)
        assert f"Screened 1 commits using the policy at {history.base}." in capsys.readouterr().out
    else:
        with pytest.raises(commit_screen.ScreenError, match="Open this pull request through an approved GitHub App"):
            commit_screen.screen("pull_request", event, candidate)


def test_commit_screen_requires_a_valid_base_policy(screen_history):
    history = screen_history
    with pytest.raises(commit_screen.ScreenError, match="needs a valid base"):
        commit_screen.load_policy(history.legacy)
    history.policy.write_text('{"schemaVersion": 1, "identities": []}', encoding="utf-8")
    history.git("add", ".")
    invalid = history.commit("Invalid policy")
    with pytest.raises(commit_screen.ScreenError, match="needs a valid base"):
        commit_screen.load_policy(invalid)



def test_commit_screen_workflow_contract(root):
    caller = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())
    shared = yaml.safe_load((root / ".github/workflows/commit-screen.yml").read_bytes())
    assert "pull_request_target" not in caller[True]
    assert shared[True] == {"push": {"branches": ["**", "!main"]}, "workflow_call": None}
    assert shared["concurrency"] == {
        "group": "${{ github.workflow }}-${{ github.run_id }}", "cancel-in-progress": False,
    }
    jobs = caller["jobs"]
    assert jobs["commit-screen"] == {
        "if": "github.event_name != 'workflow_dispatch' && github.event_name != 'schedule'",
        "uses": "./.github/workflows/commit-screen.yml",
    }
    assert "commit-screen" in jobs["ci-gate"]["needs"]
    assert "secrets" not in json.dumps(shared).lower()
    assert "github.token" not in json.dumps(shared).lower()
    assert shared["permissions"] == {"contents": "read"}
    assert set(shared["jobs"]) == {"screen"}
    job = shared["jobs"]["screen"]
    assert job["concurrency"] == {
        "group": "balootx-commit-screen-${{ github.event_name == 'push' && "
        "github.ref == 'refs/heads/main' && 'main' || github.event_name }}",
        "queue": "max",
    }
    assert "permissions" not in job and job["timeout-minutes"] > 0
    assert not job.get("continue-on-error")
    assert job["steps"][0]["with"] == {"fetch-depth": 0, "persist-credentials": False}
    assert job["steps"][-2]["run"] == "python -I -m pip install 'jsonschema>=4.23'"
    assert job["steps"][-1]["shell"] == "bash"
    assert job["steps"][-1]["env"] == {
        "GROUP_BASE": "${{ github.event.merge_group.base_sha }}",
        "PUSH_BEFORE": "${{ github.event.before }}",
        "PUSH_REF": "${{ github.event.ref }}",
        "DEFAULT_BRANCH": "${{ github.event.repository.default_branch }}",
    }
    for step in job["steps"]:
        assert not step.get("continue-on-error")
        if "uses" in step:
            assert re.fullmatch(r"[0-9a-f]{40}", step["uses"].rsplit("@", 1)[-1])
    config = json.loads((root / critical_review.POLICY_PATH).read_bytes())
    assert {commit_screen.POLICY_PATH, commit_screen.SCHEMA_PATH, "ci/commit_screen.py"} <= set(
        config["classes"]["repo-settings-branch-protection-and-release-gates"]
    )


@pytest.mark.parametrize(("event_name", "ref", "present"), [
    ("pull_request", "", True),
    ("merge_group", "", True),
    ("push", "refs/heads/main", True),
    ("push", "refs/heads/topic", True),
    ("push", "refs/heads/topic", False),
])
def test_commit_screen_workflow_loads_only_trusted_evaluator(root, tmp_path, screen_history, event_name, ref, present):
    shared = yaml.safe_load((root / ".github/workflows/commit-screen.yml").read_bytes())
    script = shared["jobs"]["screen"]["steps"][-1]["run"]
    history = screen_history
    history.git("switch", "-qc", "review-base")
    evaluator = tmp_path / "ci/commit_screen.py"
    if present:
        evaluator.write_text("print('trusted evaluator')\n", encoding="utf-8")
        history.git("add", "ci/commit_screen.py")
    base = history.commit("Trusted base")
    history.git("update-ref", "refs/remotes/origin/main", base)
    history.git("switch", "-qc", "candidate")
    evaluator.write_text("print('candidate evaluator')\n", encoding="utf-8")
    history.git("add", "ci/commit_screen.py")
    history.commit("Candidate evaluator fixture")
    if event_name == "pull_request":
        history.git("switch", "-q", "review-base")
        history.git("merge", "--no-ff", "-m", "Synthetic PR merge", "candidate")
    runner_temp = tmp_path / "runner"
    runner_temp.mkdir()
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", script],
        cwd=tmp_path, capture_output=True, text=True, timeout=10,
        env={**os.environ, "RUNNER_TEMP": str(runner_temp), "GITHUB_EVENT_NAME": event_name,
             "GROUP_BASE": base, "PUSH_BEFORE": base, "PUSH_REF": ref, "DEFAULT_BRANCH": "main"},
    )
    if present:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "trusted evaluator"
    else:
        assert result.returncode != 0
        assert not result.stdout


def test_hosted_ci_contract(root):
    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())
    triggers = workflow[True]  # PyYAML's YAML 1.1 spelling of on.
    assert triggers["schedule"] == [{"cron": "7 2,8,14,20 * * *"}]
    assert triggers["push"] == {"branches": ["main"]}
    assert triggers["merge_group"] == {"types": ["checks_requested"], "branches": ["main"]}
    assert "pull_request_target" not in triggers
    assert not {"paths", "paths-ignore"} & triggers["pull_request"].keys()
    assert triggers["pull_request"]["types"] == ["opened", "synchronize", "reopened"]
    assert workflow["permissions"] == {"contents": "read"}
    jobs = workflow["jobs"]
    main_push = "github.event_name == 'push' && github.ref == 'refs/heads/main' && "
    for name, job in jobs.items():
        if name in {"viewer-seat-proof", "commit-screen"}:
            continue  # Reusable workflow jobs have their own contract tests.
        assert job["runs-on"] == ("windows-latest" if name == "python-windows" else "ubuntu-24.04"), name
        assert job["timeout-minutes"] > 0
        for step in job["steps"]:
            if "uses" in step:
                assert re.fullmatch(r"[0-9a-f]{40}", step["uses"].rsplit("@", 1)[-1])
                if step["uses"].startswith("actions/checkout@"):
                    assert step["with"]["persist-credentials"] is False
                    assert not {"ref", "repository"} & step["with"].keys(), name
                if step["uses"].startswith(("actions/cache/save@", "actions/cache@")):
                    condition = step.get("if") or ""
                    assert condition.startswith(main_push) and "||" not in condition, name
            assert not step.get("continue-on-error")
    assert " ".join(jobs["ci-gate"]["name"].split()) == (
        "${{ github.event_name == 'schedule' && 'Nightly full suite result' || "
        "github.event_name == 'workflow_dispatch' && 'CI diagnostic result' || 'ci-gate' }}"
    )
    assert " ".join(jobs["plan"]["if"].split()) == (
        "${{ !inputs.viewer-seat-proof && " + NO_QA_JOURNEY + " }}"
    )
    assert jobs["plan"]["steps"][0]["with"]["fetch-depth"] == 2
    plan_env = jobs["plan"]["steps"][-1]["env"]
    assert set(plan_env) == {"PR_BASE", "PR_HEAD", "PR_HOSTED_SLOT_COUNT"}
    assert plan_env["PR_BASE"] == "${{ github.event.pull_request.base.sha }}"
    assert plan_env["PR_HEAD"] == "${{ github.event.pull_request.head.sha }}"
    assert jobs["dependency-review"]["if"] == "github.event_name == 'pull_request'"
    smoke = jobs["python-version-smoke"]
    assert smoke["needs"] == "plan"
    assert smoke["if"] == (
        "github.event_name == 'pull_request' && "
        "(needs.plan.outputs.full == 'true' || needs.plan.outputs.tests != '[]')"
    )
    assert smoke["steps"][1]["with"]["python-version"] == "3.12"
    assert "python -m pytest" in smoke["steps"][-1]["run"]
    assert set(jobs["python-affected"]["needs"]) == {"plan", *ci_scope.TEST_SETUP}
    for job in ci_scope.FULL:
        predicate = "needs.plan.outputs.full == 'true'"
        if job in ci_scope.TEST_SETUP:
            predicate += " || needs.plan.outputs.tests != '[]'"
        assert jobs[job]["if"] == predicate
    gate_step, nightly_receipt = jobs["ci-gate"]["steps"][-2:]
    assert gate_step["id"] == "validate-results"
    assert gate_step["env"] == {"CI_RESULTS": "${{ toJSON(needs) }}"}
    assert gate_step["run"] == "python3 -P scripts/ci_scope.py gate"
    assert nightly_receipt["if"] == (
        "${{ !cancelled() && github.event_name == 'schedule' && steps.validate-results.outcome != 'skipped' }}"
    )
    assert nightly_receipt["uses"].startswith("actions/upload-artifact@")
    assert nightly_receipt["with"] == {
        "name": "nightly-full-result-${{ github.run_attempt }}",
        "path": "${{ runner.temp }}/nightly-full-result.json",
        "if-no-files-found": "error",
        "retention-days": 7,
    }
    expected_producers = ci_scope.FULL | ci_scope.SCOPED.keys() | {
        "plan", "preflight", "commit-screen", "dependency-review", "python-version-smoke", "python-affected",
    }
    assert set(jobs["ci-gate"]["needs"]) == expected_producers
    # Dev publication starts after ci-gate passes.
    assert set(jobs) == expected_producers | {
        "ci-gate", "viewer-seat-proof", "qa-journey", "dev-runtime",
    }
    assert jobs["ci-gate"]["if"] == "${{ always() && !inputs.viewer-seat-proof && " + NO_QA_JOURNEY + " }}"
    assert jobs["ci-gate"]["permissions"] == {"contents": "read", "pull-requests": "read", "actions": "read"}
    review_step = next(step for step in jobs["ci-gate"]["steps"] if "GH_TOKEN" in step.get("env", {}))
    assert review_step["if"] == (
        "github.event_name == 'pull_request' || github.event_name == 'merge_group'"
    )
    assert review_step["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert review_step["env"]["REVIEW_BASE"] == "${{ github.event.merge_group.base_sha }}"
    resolve_base, _ = review_step["run"].split("base_files=", 1)
    assert 'if [[ "$GITHUB_EVENT_NAME" == pull_request ]]' in resolve_base
    assert "git rev-parse --verify 'HEAD^1^{commit}'" in resolve_base
    assert 'git show "$REVIEW_BASE:ci/critical_review.py"' in review_step["run"]
    assert 'python3 -I "$RUNNER_TEMP/critical-review.py"' in review_step["run"]
    assert "python3 -I ci/critical_review.py" not in review_step["run"]
    assert not re.search(r"^\s*exit\s+0\s*$", review_step["run"], re.MULTILINE)
    for name in (
        "plan", "ci-gate", "python-coverage", "python-fast-run", "python-backend-run", "python-heavy",
        "media-inputs", "media-render", "media-release-smoke",
    ):
        commands = "\n".join(step.get("run", "") for step in jobs[name]["steps"])
        flags = re.findall(r"\bpython3? ([^;\n]*?)scripts/[\w.]+\.py\b", commands)
        assert flags and all("-P" in options.split() for options in flags), name


def test_preflight_requires_an_approved_pull_request_opener(root, commit_identity_policy):
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    checkout, step = jobs["preflight"]["steps"][:2]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["persist-credentials"] is False
    assert step["name"] == "Check pull request opener"
    assert step["if"] == "github.event_name == 'pull_request'"
    assert step["env"] == {
        "PR_OPENER_ID": "${{ github.event.pull_request.user.id }}",
        "PR_OPENER_TYPE": "${{ github.event.pull_request.user.type }}",
    }
    approved_ids = [str(account_id) for account_id in commit_identity_policy["pullRequestOpenerIds"]]
    assert approved_ids and all(account_id.isascii() and account_id.isdecimal() for account_id in approved_ids)
    command = shlex.split(step["run"])
    assert command[:3] == ["python3", "-I", "-c"]
    cases = [(account_id, "Bot", 0) for account_id in approved_ids] + [
        (approved_ids[0], "User", 1),
        (approved_ids[0], "", 1),
        (approved_ids[0][:-1], "Bot", 1),
        ("", "Bot", 1),
    ]
    for opener_id, opener_type, expected in cases:
        result = subprocess.run(
            [sys.executable, *command[1:]],
            cwd=root,
            env={**os.environ, "PR_OPENER_ID": opener_id, "PR_OPENER_TYPE": opener_type},
            capture_output=True, text=True, timeout=10,
        )
        assert result.returncode == expected, result.stderr
        if expected:
            assert result.stderr.strip() == "::error::Open this pull request through an approved GitHub App."


def test_preflight_checks_committed_package_resources(root):
    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())
    jobs = workflow["jobs"]
    commands = "\n".join(step.get("run", "") for step in jobs["preflight"]["steps"])
    assert "tests/test_package_resources.py::test_generated_package_resources_match_authoritative_files" in commands
    assert "sync_package_resources.py" not in commands
    assert "preflight" in jobs["ci-gate"]["needs"]


REVIEW_TEST_MODULE = "tests/test_coverage_case.py"
REVIEW_TEST_SOURCE = "def test_existing(example):\n    assert example == (1, 2)\n"
REVIEW_TEST_ADDITION = "\n\ndef test_added():\n    assert (1, 2)[0] == 1\n"
REVIEW_R8_FIXTURE = "examples/research-r8/research-scenario-v4-single-winner-r8-261218178-25.json"
REVIEW_PACKAGE = "sdk/typescript/package.json"
REVIEW_LOCK = "src/baloot_platform/service/foundry_dashboard/package-lock.json"
REVIEW_REQUIRED_CI_SCRIPTS = (
    "scripts/generate_media_probe.py",
    "scripts/generate_scene_preview.py",
    "scripts/remotion_image_parity.py",
    "scripts/render_release.py",
    "scripts/run_local_capped.ps1",
    "scripts/verify_professional_decision_clip.py",
    "scripts/verify_professional_flagship.py",
    "scripts/verify_professional_video_prototypes.py",
    "scripts/verify_remotion_plugin_parity.py",
)


@pytest.fixture
def review_history(tmp_path, monkeypatch, root):
    def git(*args):
        return subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, timeout=10).stdout

    git("init", "-q", "-b", "main")
    git("config", "user.name", "CI review fixture")
    git("config", "user.email", "ci-fixture@users.noreply.github.com")
    git("config", "commit.gpgsign", "false")
    git("remote", "add", "origin", ".")
    policy = tmp_path / critical_review.POLICY_PATH
    policy.parent.mkdir()
    config = json.loads((root / critical_review.POLICY_PATH).read_bytes())
    config["reviewerAccountIds"] = [1001]
    policy.write_text(json.dumps(config), encoding="utf-8")
    (policy.parent / "critical_review.py").write_bytes((root / "ci/critical_review.py").read_bytes())
    kickoff = tmp_path / "scripts/render_kickoff.py"
    kickoff.parent.mkdir()
    kickoff.write_text("base content\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / REVIEW_TEST_MODULE).write_text(REVIEW_TEST_SOURCE, encoding="utf-8")
    (tmp_path / "tests/support.py").write_text("EXPECTED = (1, 2)\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text('[tool.pytest.ini_options]\naddopts = "-q"\n', encoding="utf-8")
    for name, content in (
        (REVIEW_R8_FIXTURE, '{"coverage":"original"}\n'),
        (REVIEW_PACKAGE, '{"description":"Old text","devDependencies":{"vitest":"1.0.0"}}\n'),
        (REVIEW_LOCK, '{"lockfileVersion":3,"packages":{"node_modules/vitest":{"version":"1.0.0"}}}\n'),
    ):
        file = tmp_path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, encoding="utf-8")
    for name in REVIEW_REQUIRED_CI_SCRIPTS:
        (tmp_path / name).write_text("EXPECTED_COUNT = 2\n", encoding="utf-8")
    (tmp_path / flaky_quarantine.POLICY).write_text('{"schemaVersion":1,"tests":[]}\n', encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD").decode().strip()
    monkeypatch.setattr(critical_review, "git", git)
    monkeypatch.setattr(review_verdict_poster, "git", git)
    load_review = review_verdict_poster.load_review

    def load_fixture_review(base):
        evaluate = load_review(base)
        evaluate.__globals__.update(git=critical_review.git, github=critical_review.github)
        return evaluate

    monkeypatch.setattr(review_verdict_poster, "load_review", load_fixture_review)

    def commit(path, followup=None, remove=False, squash=False, *, changes=None):
        git("switch", "-qc", "topic")
        target = tmp_path / path
        if changes is None:
            changes = {path: "synthetic change\n"}
        for filename, content in changes.items():
            file = tmp_path / filename
            if content is None:
                file.unlink()
            else:
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(content, encoding="utf-8")
        git("add", ".")
        git("commit", "-qm", "change")
        reviewed = git("rev-parse", "HEAD").decode().strip()
        if followup is not None or remove:
            if remove:
                target.unlink()
            else:
                (tmp_path / followup).write_text("later change\n", encoding="utf-8")
            git("add", "-A")
            git("commit", "-qm", "followup")
        head = git("rev-parse", "HEAD").decode().strip()
        git("switch", "-q", "main")
        if squash:
            git("merge", "--squash", "topic")
            git("commit", "-qm", "queued change")
        else:
            git("merge", "--no-ff", "topic", "-m", "PR merge")
        candidate = git("rev-parse", "HEAD").decode().strip()
        ref = f"refs/heads/gh-readonly-queue/main/pr-104-{base}" if squash else "refs/pull/104/merge"
        git("update-ref", ref, candidate)
        return base, reviewed, head, candidate

    return commit


@pytest.mark.parametrize(("path", "followup", "remove", "records", "other_verdict", "error"), [
    ("scripts/render_kickoff.py", None, False, (), False, "needs a VERDICT"),
    ("scripts/render_kickoff.py", None, False, (), True, "needs a VERDICT"),
    ("scripts/render_kickoff.py", None, False, ("VERDICT: GO {head}",), False, None),
    ("scripts/render_kickoff.py", "scripts/render_kickoff.py", False, ("VERDICT: GO {reviewed}",), False, "changed or missing"),
    ("scripts/render_kickoff.py", "README.md", False, ("VERDICT: GO {reviewed}",), False, None),
    ("scripts/render_kickoff.py", None, True, ("VERDICT: GO {reviewed}",), False, "changed or missing"),
    ("scripts/render_kickoff.py", None, True, ("VERDICT: GO {head}",), False, None),
    ("scripts/render-kickoff.json", None, False, ("VERDICT: GO {head}", "VERDICT: NO_GO {head}"), False, "NO_GO verdict"),
    ("scripts/render-kickoff.json", None, False, ("VERDICT: NO_GO {head}", "VERDICT: GO {head}"), False, None),
    ("scripts/render-kickoff.json", None, False, ("VERDICT: GO {head}", "VERDICT: GO ffffffff"), False, "malformed VERDICT"),
    ("scripts/render-kickoff.json", None, False, ("PR #104 verdict GO on {head}",), False, "needs a VERDICT"),
    ("scripts/render-kickoff.schema.json", None, False, (), False, "needs a VERDICT"),
    ("ci/critical-paths.json", None, False, (), False, "needs a VERDICT"),
    ("ci/critical_review.py", None, False, (), False, "needs a VERDICT"),
    ("ci/flaky-quarantine.json", None, False, (), False, "needs a VERDICT"),
    ("ci/flaky-quarantine.json", "README.md", False, ("VERDICT: GO {reviewed}",), False, "naming the current head"),
    ("ci/flaky-quarantine.json", "README.md", False, ("VERDICT: GO {head}",), False, None),
    ("README.md", None, False, (), False, None),
])
def test_critical_review_on_pull_request(review_history, monkeypatch, path, followup, remove, records, other_verdict, error):
    base, reviewed, head, candidate = review_history(path, followup=followup, remove=remove)
    reviewer_ids, *_ = critical_review.policy(base)
    author = {"id": next(iter(reviewer_ids))}
    repo = "test/example"
    event = {"pull_request": {"number": 104, "base": {"sha": base}, "head": {"sha": head}}}
    endpoint = f"repos/{repo}/pulls/104"
    files = [{"filename": path, "status": "removed" if remove else "modified"}]
    if followup and followup != path:
        files.append({"filename": followup, "status": "added"})

    def github(*args):
        if args == (endpoint,):
            return {**event["pull_request"], "state": "open", "changed_files": len(files)}
        if args == ("--paginate", "--slurp", f"{endpoint}/files?per_page=100"):
            return [files]
        assert path != "README.md"
        assert args == ("--paginate", "--slurp", f"repos/{repo}/issues/104/comments?per_page=100")
        pages = [
            [{"id": index, "user": author, "body": record.format(head=head, reviewed=reviewed)}]
            for index, record in enumerate(records, start=1)
        ]
        if other_verdict:
            pages.append([{"user": {"id": max(reviewer_ids) + 1}, "body": f"VERDICT: GO {head}"}])
        return pages

    monkeypatch.setattr(critical_review, "github", github)
    args = ("pull_request", event, repo, "refs/pull/104/merge", candidate)
    if error:
        with pytest.raises(ValueError, match=error):
            critical_review.check(*args)
    else:
        critical_review.check(*args)
    state, reason = review_verdict_poster.decision(
        repo, "main", {"number": 104, "headRefOid": head, "baseRefOid": base}, "refs/heads/main", args[3], candidate,
        reviewer_input=(1003, "success"),
    )
    if error:
        assert state == "failure" and error in reason
    else:
        assert state == "success"
        state, reason = review_verdict_poster.decision(
            repo, "main", {"number": 104, "headRefOid": head, "baseRefOid": base},
            "refs/heads/main", args[3], candidate, reviewer_input=(author["id"], "success"),
        )
        if path == "README.md":
            assert state == "success"
        else:
            assert state == "failure" and "needs independent reviewer input" in reason


def test_pull_request_review_uses_merge_base_and_binds_head(review_history, monkeypatch):
    path = "scripts/render_kickoff.py"
    base, _, head, candidate = review_history(path)
    git = critical_review.git
    provider_base = git("commit-tree", f"{base}^{{tree}}", "-p", base, "-m", "advanced base").decode().strip()
    pr = {"number": 104, "base": {"sha": provider_base}, "head": {"sha": head}}
    endpoint = "repos/test/example/pulls/104"

    def github(*args):
        if args == (endpoint,):
            return {**pr, "state": "open", "changed_files": 1}
        if args == ("--paginate", "--slurp", f"{endpoint}/files?per_page=100"):
            return [[{"filename": path, "status": "modified"}]]
        if args == (f"repos/test/example/compare/{provider_base}...{head}?per_page=1",):
            return {"base_commit": {"sha": provider_base}, "merge_base_commit": {"sha": base}}
        assert args == ("--paginate", "--slurp", "repos/test/example/issues/104/comments?per_page=100")
        return []

    monkeypatch.setattr(critical_review, "github", github)
    args = ("pull_request", {"pull_request": pr}, "test/example", "refs/pull/104/merge", candidate)
    with pytest.raises(ValueError, match="needs a VERDICT"):
        critical_review.check(*args)
    state, reason = review_verdict_poster.decision(
        args[2], "main", {"number": 104, "headRefOid": head, "baseRefOid": pr["base"]["sha"]},
        "refs/heads/main", args[3], candidate, reviewer_input=(1003, "success"),
    )
    assert state == "failure" and "needs a VERDICT" in reason

    pr["head"]["sha"] = base
    with pytest.raises(ValueError, match="second parent.*Update the PR branch"):
        critical_review.check(*args)


@pytest.mark.parametrize("queue", [False, True], ids=["pull_request", "merge_group"])
@pytest.mark.parametrize(("case", "path", "content", "status", "needs_review"), [
    ("delete", REVIEW_TEST_MODULE, None, "removed", True),
    ("weaken", REVIEW_TEST_MODULE, REVIEW_TEST_SOURCE.replace("(1, 2)", "example"), "modified", True),
    ("skip", REVIEW_TEST_MODULE, "import pytest\n\n@pytest.mark.skip\n" + REVIEW_TEST_SOURCE, "modified", True),
    ("disable", REVIEW_TEST_MODULE, REVIEW_TEST_SOURCE.replace("test_existing", "disabled_existing"), "modified", True),
    ("redefine", REVIEW_TEST_MODULE, REVIEW_TEST_SOURCE + REVIEW_TEST_SOURCE, "modified", True),
    ("append", REVIEW_TEST_MODULE, REVIEW_TEST_SOURCE + REVIEW_TEST_ADDITION, "modified", False),
    ("add", "tests/test_new.py", REVIEW_TEST_ADDITION, "added", False),
    ("append-call", REVIEW_TEST_MODULE, REVIEW_TEST_SOURCE + REVIEW_TEST_ADDITION.replace("(1, 2)[0]", "helper()"),
     "modified", True),
    ("append-fixture", REVIEW_TEST_MODULE, REVIEW_TEST_SOURCE + REVIEW_TEST_ADDITION.replace("():", "(example):"),
     "modified", True),
    ("support", "tests/support.py", "EXPECTED = (1,)\n", "modified", True),
    ("new-conftest", "tests/conftest.py", "collect_ignore = ['test_coverage_case.py']\n", "added", True),
    ("javascript-focus", "tests/frontend/case.spec.ts", "test.only('example', () => {});\n", "added", True),
    ("collection", "pyproject.toml", '[tool.pytest.ini_options]\naddopts = "-k only"\n', "modified", True),
    ("version", "pyproject.toml", '[project]\nversion = "1.0"\n[tool.pytest.ini_options]\naddopts = "-q"\n',
     "modified", True),
    ("fixture", REVIEW_R8_FIXTURE, '{"coverage":"changed"}\n', "modified", True),
    ("package-dependency", REVIEW_PACKAGE, '{"description":"Old text","devDependencies":{"vitest":"2.0.0"}}\n',
     "modified", True),
    ("package-description", REVIEW_PACKAGE, '{"description":"New text","devDependencies":{"vitest":"1.0.0"}}\n',
     "modified", False),
    ("lockfile", REVIEW_LOCK, '{"lockfileVersion":3,"packages":{"node_modules/vitest":{"version":"2.0.0"}}}\n',
     "modified", True),
    ("rename", "docs/coverage_case.py", REVIEW_TEST_SOURCE, "renamed", True),
    ("wrong-base", REVIEW_TEST_MODULE, REVIEW_TEST_SOURCE + REVIEW_TEST_ADDITION, "modified", True),
    ("missing-blob", REVIEW_TEST_MODULE, REVIEW_TEST_SOURCE + REVIEW_TEST_ADDITION, "modified", True),
    ("unavailable-diff", REVIEW_TEST_MODULE, REVIEW_TEST_SOURCE + REVIEW_TEST_ADDITION, "modified", True),
    ("incomplete-files", REVIEW_TEST_MODULE, REVIEW_TEST_SOURCE + REVIEW_TEST_ADDITION, "modified", True),
    ("omitted-path", REVIEW_R8_FIXTURE, '{"coverage":"changed"}\n', "modified", True),
    ("wrong-status", REVIEW_TEST_MODULE, REVIEW_TEST_SOURCE + REVIEW_TEST_ADDITION, "added", True),
    *((Path(path).stem, path, "EXPECTED_COUNT = 1\n", "modified", True) for path in REVIEW_REQUIRED_CI_SCRIPTS),
])
def test_review_gate_and_poster_classify_test_coverage(review_history, monkeypatch, queue, case, path, content,
                                                     status, needs_review):
    changes = {path: content}
    file = {"filename": path, "status": status}
    if status == "renamed":
        changes[REVIEW_TEST_MODULE] = None
        file["previous_filename"] = REVIEW_TEST_MODULE
    if case == "omitted-path":
        changes["README.md"] = "Unchanged review classification\n"
        file = {"filename": "README.md", "status": "added"}
    base, _, head, candidate = review_history(path, squash=queue, changes=changes)
    git = critical_review.git
    provider_base = git("commit-tree", f"{head}^{{tree}}", "-p", base, "-m", "advanced base").decode().strip()
    ref = f"refs/heads/gh-readonly-queue/main/pr-104-{base}" if queue else "refs/pull/104/merge"
    pr = {"number": 104, "headRefOid": head, "baseRefOid": provider_base, "mergeQueueEntry": {
        "baseCommit": {"oid": base}, "headCommit": {"oid": candidate},
    }}
    snapshot = {"number": 104, "state": "open", "head": {"sha": head}, "base": {"sha": provider_base},
                "changed_files": 2 if case == "incomplete-files" else 1}
    if queue:
        event_name = "merge_group"
        event = {"merge_group": {"base_ref": "refs/heads/main", "base_sha": base, "head_ref": ref,
                                 "head_sha": candidate}}
    else:
        event_name = "pull_request"
        event = {"pull_request": snapshot}
    comments = []
    repo = "test/example"
    endpoint = f"repos/{repo}"
    def read_git(*args):
        if case == "missing-blob" and args[:2] == ("cat-file", "blob") and re.fullmatch(critical_review.SHA, args[2]):
            raise subprocess.CalledProcessError(128, "git cat-file")
        return git(*args)

    def github(*args):
        if args[0] == "graphql":
            return {"data": {"repository": {"pullRequest": pr}}}
        if args == (f"{endpoint}/pulls/104",):
            return snapshot
        if args == ("--paginate", "--slurp", f"{endpoint}/pulls/104/files?per_page=100"):
            return [[file]]
        if args == (f"{endpoint}/compare/{provider_base}...{head}?per_page=1",):
            if case == "unavailable-diff":
                raise subprocess.TimeoutExpired("compare", 30)
            return {"base_commit": {"sha": base if case == "wrong-base" else provider_base},
                    "merge_base_commit": {"sha": base}}
        assert args == ("--paginate", "--slurp", f"{endpoint}/issues/104/comments?per_page=100")
        assert needs_review, "An additive change must not read reviewer comments"
        return [comments]

    monkeypatch.setattr(critical_review, "git", read_git)
    monkeypatch.setattr(critical_review, "github", github)
    args = (event_name, event, repo, ref, candidate)
    poster_args = (repo, "main", pr, "refs/heads/main", ref, candidate)
    poster_options = {"queue": queue, "reviewer_input": (1003, "success")}

    if not needs_review:
        assert critical_review.evaluate(*args).startswith("No critical paths")
        assert review_verdict_poster.decision(*poster_args, **poster_options)[0] == "success"
        return

    errors = {
        "wrong-base": (ValueError, "no exact base", "failure"),
        "missing-blob": (subprocess.CalledProcessError, "git cat-file", "pending"),
        "unavailable-diff": (subprocess.TimeoutExpired, "compare", "pending"),
        "incomplete-files": (ValueError, "snapshot is incomplete", "failure"),
        "omitted-path": (ValueError, "disagrees with the watched-path delta", "failure"),
        "wrong-status": (ValueError, "snapshot disagrees", "failure"),
    }
    if case in errors:
        error, message, poster_state = errors[case]
        comments.append({"id": 1, "user": {"id": 1001}, "body": f"VERDICT: GO {head}"})
        with pytest.raises(error, match=message):
            critical_review.evaluate(*args)
        assert review_verdict_poster.decision(*poster_args, **poster_options)[0] == poster_state
        return

    with pytest.raises(ValueError, match="needs a VERDICT.*test coverage"):
        critical_review.evaluate(*args)
    state, reason = review_verdict_poster.decision(*poster_args, **poster_options)
    assert state == "failure" and "test coverage" in reason
    comments.append({"id": 1, "user": {"id": 1001}, "body": f"VERDICT: GO {head}"})
    assert f"GO on {head}" in critical_review.evaluate(*args)
    assert review_verdict_poster.decision(*poster_args, **poster_options)[0] == "success"


def test_critical_review_binds_queue_entry_to_pr_head(review_history, monkeypatch):
    base, _, head, candidate = review_history("scripts/render-kickoff.json", squash=True)
    reviewer_ids, *_ = critical_review.policy(base)
    ref = f"refs/heads/gh-readonly-queue/main/pr-104-{base}"
    event = {"merge_group": {"base_ref": "refs/heads/main", "base_sha": base, "head_ref": ref, "head_sha": candidate}}
    entry = {"baseCommit": {"oid": base}, "headCommit": {"oid": candidate}}
    pr = {"mergeQueueEntry": entry, "headRefOid": head, "baseRefOid": base}
    comment = {"user": {"id": next(iter(reviewer_ids))}, "body": f"VERDICT: GO {base}"}
    snapshot = {"number": 104, "state": "open", "head": {"sha": head}, "base": {"sha": base}, "changed_files": 1}
    files = [{"filename": "scripts/render-kickoff.json", "status": "added"}]

    def github(*args):
        if args[0] == "graphql":
            assert args[-6:] == ("-f", "owner=test", "-f", "name=example", "-F", "number=104")
            return {"data": {"repository": {"pullRequest": pr}}}
        if args == ("repos/test/example/pulls/104",):
            return snapshot
        if args == ("--paginate", "--slurp", "repos/test/example/pulls/104/files?per_page=100"):
            return [files]
        assert args == ("--paginate", "--slurp", "repos/test/example/issues/104/comments?per_page=100")
        assert files[0]["filename"] != "README.md"
        return [[comment]]

    monkeypatch.setattr(critical_review, "github", github)
    args = ("merge_group", event, "test/example", ref, candidate)
    with pytest.raises(ValueError, match="changed or missing"):
        critical_review.check(*args)
    comment["body"] = f"VERDICT: GO {head}"
    critical_review.check(*args)
    assert review_verdict_poster.decision(
        "test/example", "main", {"number": 104, **pr}, "refs/heads/main", ref, candidate, queue=True,
        reviewer_input=(1003, "success"),
    )[0] == "success"
    state, reason = review_verdict_poster.decision(
        "test/example", "main", {"number": 104, **pr, "headRefOid": "f" * 40},
        "refs/heads/main", ref, candidate, queue=True,
    )
    assert state == "failure" and "discovered queue head" in reason
    pr["baseRefOid"] = "f" * 40
    with pytest.raises(ValueError, match="matches the event's head or base"):
        critical_review.check(*args)
    pr["baseRefOid"] = base
    files[0]["filename"] = "ci/fixture.json"
    with pytest.raises(ValueError, match="disagrees with the watched-path delta"):
        critical_review.check(*args)
    files[0]["filename"] = "README.md"
    with pytest.raises(ValueError, match="disagrees with the watched-path delta"):
        critical_review.check(*args)
    snapshot["changed_files"] = 2
    with pytest.raises(ValueError, match="snapshot is incomplete"):
        critical_review.check(*args)
    entry["headCommit"]["oid"] = "f" * 40
    with pytest.raises(ValueError, match="no longer has the event's merge-queue entry"):
        critical_review.check(*args)
    with pytest.raises(ValueError, match="Merge-group ref"):
        critical_review.check("merge_group", event, "test/example", "refs/heads/main", candidate)


def test_critical_review_rejects_wrong_queue_parent(review_history):
    base, _, head, candidate = review_history("scripts/render-kickoff.json")
    ref = f"refs/heads/gh-readonly-queue/main/pr-104-{base}"
    wrong = critical_review.git("commit-tree", f"{candidate}^{{tree}}", "-p", head, "-m", "wrong parent").decode().strip()
    critical_review.git("update-ref", ref, wrong)
    critical_review.git("update-ref", "--no-deref", "HEAD", wrong)
    event = {"merge_group": {"base_ref": "refs/heads/main", "base_sha": base, "head_ref": ref, "head_sha": wrong}}
    with pytest.raises(ValueError, match="base parent"):
        critical_review.evaluate("merge_group", event, "test/example", ref, wrong)
    pr = {"number": 104, "headRefOid": head, "baseRefOid": base, "mergeQueueEntry": {"baseCommit": {"oid": base}}}
    state, reason = review_verdict_poster.decision(
        "test/example", "main", pr, "refs/heads/main", ref, wrong, queue=True,
    )
    assert state == "failure" and "base parent" in reason


def test_poster_waits_for_current_pr_merge_parents(review_history):
    _, _, _, candidate = review_history("README.md")
    state, reason = review_verdict_poster.decision(
        "test/example", "main", {"number": 104, "headRefOid": "f" * 40},
        "refs/heads/main", "refs/pull/104/merge", candidate,
    )
    assert state == "pending" and "test merge" in reason


def test_poster_does_not_load_a_base_outside_main(review_history, monkeypatch):
    base, _, head, candidate = review_history("README.md")
    git = critical_review.git
    git("update-ref", "refs/heads/main", base)
    merge = git("commit-tree", f"{candidate}^{{tree}}", "-p", head, "-p", base, "-m", "retargeted").decode().strip()
    ref = "refs/pull/104/merge"
    git("update-ref", ref, merge)

    def load_review(_):
        pytest.fail("Loaded a review evaluator from an untrusted base")

    monkeypatch.setattr(review_verdict_poster, "load_review", load_review)
    assert review_verdict_poster.decision(
        "test/example", "main", {"number": 104, "headRefOid": base, "baseRefOid": base},
        "refs/heads/main", ref, merge,
    )[0] == "pending"


@pytest.mark.parametrize(("error", "state"), [
    (subprocess.CalledProcessError(1, "gh api"), "pending"),
    (subprocess.TimeoutExpired("gh api", 30), "pending"),
    (json.JSONDecodeError("invalid response", "", 0), "pending"),
    (None, "failure"),
])
def test_poster_fails_closed_on_api_error_or_moved_snapshot(review_history, monkeypatch, error, state):
    base, _, head, candidate = review_history("scripts/render-kickoff.json")
    ref = "refs/pull/104/merge"
    snapshot = {"number": 104, "state": "open", "head": {"sha": head}, "base": {"sha": base}, "changed_files": 1}

    def github(*args):
        if error:
            raise error
        if args == ("repos/test/example/pulls/104",):
            return snapshot
        assert args == ("--paginate", "--slurp", "repos/test/example/pulls/104/files?per_page=100")
        snapshot["head"] = {"sha": "f" * 40}
        return [[{"filename": "scripts/render-kickoff.json", "status": "added"}]]

    monkeypatch.setattr(critical_review, "github", github)
    result = review_verdict_poster.decision(
        "test/example", "main", {"number": 104, "headRefOid": head, "baseRefOid": base},
        "refs/heads/main", ref, candidate,
    )
    assert result[0] == state
    if error:
        assert result[1] == f"Verdict not re-checked: {type(error).__name__}"
    else:
        assert "snapshot is incomplete or has moved" in result[1]


@pytest.mark.parametrize(("change", "replacement"), [
    ("edit", "failure"),
    ("delete", "failure"),
    ("body disagreement", "pending"),
    ("offset shift", "pending"),
    ("cursor drift", "pending"),
    ("missing receipt", "pending"),
    ("independent denial", "failure"),
    ("missing independent verdict", "failure"),
    ("independent status read error", "pending"),
    ("identity drift", "pending"),
    ("retarget during files", "pending"),
    ("dequeue during files", "pending"),
    ("dequeue during history", "pending"),
    ("retarget during failed history", "pending"),
    ("retarget cached", "pending"),
    ("dequeue cached", "pending"),
    ("requeue cached", "pending"),
    ("identity read error", "pending"),
])
def test_poster_replaces_both_successes_when_review_inputs_change(review_history, monkeypatch, change, replacement):
    path = "scripts/render-kickoff.json"
    base, _, head, queued = review_history(path, squash=True)
    git = critical_review.git
    merge = git("commit-tree", f"{queued}^{{tree}}", "-p", base, "-p", head, "-m", "test merge").decode().strip()
    git("update-ref", "refs/pull/104/merge", merge)
    bot_id = 1003
    pr = {"number": 104, "headRefOid": head, "baseRefOid": base, "mergeQueueEntry": {
        "id": "fixture-queue", "baseCommit": {"oid": base}, "headCommit": {"oid": queued},
    }}
    endpoint = "repos/test/example"
    clock = SimpleNamespace(now=0)
    writes = []
    file_reads = []
    moved = False
    reevaluate = change.endswith(("during files", "during history", "during failed history"))
    cached_drift = change.endswith("cached")
    verdict_id = 101 if change == "body disagreement" else 100
    unrelated = {"id": 1002, "node_id": "fixture-user"}
    reviewer = {"id": 1001, "node_id": "fixture-reviewer"}

    def reviewer_status(repo, sha, account):
        assert (repo, sha, account) == ("test/example", head, bot_id)
        if clock.now >= 30:
            if change == "independent denial":
                return 2, "failure"
            if change == "missing independent verdict":
                return None
            if change == "independent status read error":
                raise subprocess.CalledProcessError(1, "status history")
        return 1, "success"

    def comments(rest=False):
        rows = [{"id": index, "user": unrelated, "body": "Unrelated comment"} for index in range(1, 103)]
        rows[verdict_id - 1] = {"id": verdict_id, "user": reviewer, "body": f"VERDICT: GO {head}"}
        if clock.now >= 30:
            if change == "edit" or (rest and change == "body disagreement"):
                rows[verdict_id - 1]["body"] = f"VERDICT: NO_GO {head}"
            if change == "delete" or (rest and change == "offset shift"):
                rows.pop(verdict_id - 1)
            if reevaluate:
                rows[-1]["body"] = "Changed unrelated comment"
        return rows

    def graph_page(after=0):
        rows = comments()
        return {
            "totalCount": len(rows) - (clock.now >= 30 and change == "cursor drift" and after != 0),
            "pageInfo": {"hasNextPage": after == 0, "endCursor": "fixture-page-2"},
            "nodes": [
                {"fullDatabaseId": str(row["id"]), "body": row["body"], "author": {"id": row["user"]["node_id"]}}
                for row in rows[after:after + 100]
            ],
        }

    def github(*args):
        nonlocal moved
        if args[:3] == ("--paginate", "--slurp", "graphql"):
            assert args[4] == f"query={review_verdict_poster.QUERY}"
            return [{"data": {"repository": {"pullRequests": {"nodes": [pr]}}}}]
        if args[0] == "graphql":
            if args[2] == f"query={review_verdict_poster.COMMENTS}":
                assert args[-1] in ("number=104", "cursor=fixture-page-2")
                after = 100 if args[-1].startswith("cursor=") else 0
                snapshot = {**pr, "state": "OPEN", "baseRefName": "main"}
                if clock.now < 30 or change != "missing receipt":
                    snapshot["comments"] = graph_page(after)
                if clock.now >= 30 and change == "identity drift" and after:
                    snapshot["headRefOid"] = "f" * 40
                return {"data": {"repository": {"pullRequest": snapshot}}}
            if args[2] == f"query={review_verdict_poster.IDENTITY}":
                snapshot = {**pr, "state": "OPEN", "baseRefName": "main"}
                if 30 <= clock.now < 60:
                    if change == "identity read error":
                        raise subprocess.TimeoutExpired("gh api graphql", 30)
                    if moved or cached_drift:
                        if change.startswith("retarget"):
                            snapshot["baseRefName"] = "another-branch"
                        elif change == "requeue cached":
                            snapshot["mergeQueueEntry"] = {**pr["mergeQueueEntry"], "id": "fixture-requeue"}
                        else:
                            snapshot["mergeQueueEntry"] = None
                return {"data": {"repository": {"pullRequest": snapshot}}}
            return {"data": {"repository": {"pullRequest": pr}}}
        if args == (f"{endpoint}/pulls/104",):
            return {"number": 104, "state": "open", "head": {"sha": head}, "base": {"sha": base}, "changed_files": 1}
        if args[-1] == f"{endpoint}/pulls/104/files?per_page=100":
            file_reads.append(clock.now // 30)
            if change.endswith("during files") and file_reads.count(1) == 2:
                moved = True
            return [[{"filename": path, "status": "added"}]]
        if args[-1] == f"{endpoint}/issues/104/comments?per_page=100":
            rows = comments(rest=True)
            return [rows[:100], rows[100:]]
        if args[:2] == ("--method", "POST"):
            writes.append((args[2].rsplit("/", 1)[1], args[6].removeprefix("state="), args[8]))
            return {}
        target = args[-1].split("/")[-2]
        assert args[-1] == f"{endpoint}/commits/{target}/statuses?per_page=100"
        if 30 <= clock.now < 60 and change.endswith(("during history", "during failed history")):
            moved = True
            if change == "retarget during failed history":
                raise subprocess.CalledProcessError(1, "status history")
        return [[{"creator": {"id": bot_id}, "context": "review-verdict", "state": state}
                 for sha, state, _ in reversed(writes) if sha == target]]

    monkeypatch.setattr(critical_review, "github", github)
    monkeypatch.setattr(review_verdict_poster, "github", github)
    monkeypatch.setattr(review_verdict_poster, "reviewer_status", reviewer_status)
    monkeypatch.setattr(review_verdict_poster, "time", SimpleNamespace(
        monotonic=lambda: clock.now, sleep=lambda delay: setattr(clock, "now", clock.now + delay),
    ))
    review_verdict_poster.poll("test/example", "main", "https://github.example", bot_id, seconds=61 if cached_drift else 31)
    expected = [
        (head, "success"), (queued, "success"), (head, replacement), (queued, replacement),
    ]
    if cached_drift:
        expected.extend([(head, "success"), (queued, "success")])
        assert file_reads == [0, 0, 2, 2]
    if change.endswith("during files"):
        assert file_reads == [0, 0, 1, 1]
    assert [(sha, state) for sha, state, _ in writes] == expected, writes


@pytest.mark.parametrize("fault", ["first comments page", "merge refs", "missing queue base"])
def test_poster_blocks_discovered_targets_on_cold_start_read_error(monkeypatch, fault):
    head, queued, base = "a" * 40, "b" * 40, "c" * 40
    bot_id = 1001
    pr = {"number": 104, "headRefOid": head, "baseRefOid": base, "mergeQueueEntry": {
        "headCommit": {"oid": queued}, "baseCommit": None if fault == "missing queue base" else {"oid": base},
    }}
    clock = SimpleNamespace(now=0)
    reads, writes = [], []

    def git(*args):
        if args[0] == "ls-remote":
            if fault == "merge refs":
                raise subprocess.TimeoutExpired("git ls-remote", 10)
            return f"{base}\trefs/heads/main\n".encode()
        assert args == ("rev-parse", "refs/heads/main")
        return base.encode()

    def github(*args):
        if args[:3] == ("--paginate", "--slurp", "graphql"):
            assert args[4] == f"query={review_verdict_poster.QUERY}"
            assert "comments(" not in args[4]
            reads.append("targets")
            return [{"data": {"repository": {"pullRequests": {"nodes": [pr]}}}}]
        if args[0] == "graphql":
            assert args[2] == f"query={review_verdict_poster.COMMENTS}"
            assert args[-2:] == ("-F", "number=104")
            reads.append("first comments page")
            raise subprocess.CalledProcessError(1, "gh api graphql")
        if args[:2] == ("--paginate", "--slurp"):
            assert args[-1] in {f"repos/test/example/commits/{sha}/statuses?per_page=100" for sha in (head, queued)}
            return [[{"creator": {"id": bot_id}, "context": "review-verdict", "state": "success"}]]
        assert args[:2] == ("--method", "POST")
        writes.append((args[2], args[6], args[-1]))
        return {}

    monkeypatch.setattr(review_verdict_poster, "git", git)
    monkeypatch.setattr(review_verdict_poster, "github", github)
    monkeypatch.setattr(review_verdict_poster, "decision", lambda *args, **kwargs: pytest.fail("Evaluated an incomplete snapshot"))
    monkeypatch.setattr(review_verdict_poster, "time", SimpleNamespace(
        monotonic=lambda: clock.now, sleep=lambda delay: setattr(clock, "now", clock.now + delay),
    ))
    review_verdict_poster.poll("test/example", "main", "https://github.example", bot_id, seconds=1)
    assert reads == (["targets"] if fault == "merge refs" else ["targets", "first comments page"])
    assert writes == [
        (f"repos/test/example/statuses/{sha}", "state=pending", "target_url=https://github.example/test/example/pull/104")
        for sha in (head, queued)
    ]


@pytest.mark.parametrize(("state", "retire_queue"), [
    ("pending", False), ("failure", False), ("success", False), ("pending", True),
])
def test_status_history_error_only_allows_blocking_writes_and_retries_failed_post(monkeypatch, state, retire_queue):
    head, queued = "a" * 40, "b" * 40
    pr = {"number": 104, "headRefOid": head}
    found = {head: [(pr, False)], queued: [(pr, True)]}
    clock = SimpleNamespace(now=0)
    writes = []

    def github(*args):
        if args[:2] == ("--paginate", "--slurp"):
            raise subprocess.CalledProcessError(1, "status history")
        assert args[:2] == ("--method", "POST")
        sha = args[2].rsplit("/", 1)[1]
        assert args[6] == f"state={state}"
        writes.append(sha)
        if writes.count(sha) == 1:
            raise subprocess.CalledProcessError(1, "status post")
        return {}

    monkeypatch.setattr(
        review_verdict_poster, "targets", lambda *args: {head: found[head]} if retire_queue and clock.now >= 30 else found,
    )
    monkeypatch.setattr(review_verdict_poster, "merge_refs", lambda *args: {})
    monkeypatch.setattr(review_verdict_poster, "comment_snapshot", lambda *args: [])
    monkeypatch.setattr(review_verdict_poster, "reviewer_status", lambda *args: (1, "success"))
    monkeypatch.setattr(review_verdict_poster, "read_pr", lambda *args: pr)
    monkeypatch.setattr(review_verdict_poster, "decision", lambda *args, **kwargs: (state, "fixture result"))
    monkeypatch.setattr(review_verdict_poster, "github", github)
    monkeypatch.setattr(review_verdict_poster, "time", SimpleNamespace(
        monotonic=lambda: clock.now, sleep=lambda delay: setattr(clock, "now", clock.now + delay),
    ))
    review_verdict_poster.poll("test/example", "main", "https://github.example", 1001, seconds=31)
    assert writes == ([] if state == "success" else [head, queued, head, queued])


@pytest.mark.parametrize(("previous", "state", "posts"), [
    (None, "success", True),
    (None, "failure", True),
    ("success", "pending", True),
    ("failure", "pending", False),
    ("failure", "failure", False),
])
def test_poster_uses_only_its_own_previous_status(monkeypatch, previous, state, posts):
    repo, target, bot_id = "test/example", "a" * 40, 1001
    endpoint = f"repos/{repo}"
    sent = []

    def github(*args):
        if args == ("--paginate", "--slurp", f"{endpoint}/commits/{target}/statuses?per_page=100"):
            workflow_status = {"context": "review-verdict", "state": "success", "creator": {"id": 1002}}
            app_status = {**workflow_status, "state": previous, "creator": {"id": bot_id}}
            return [[workflow_status], [app_status] if previous else []]
        sent.append(args)

    monkeypatch.setattr(review_verdict_poster, "github", github)
    monkeypatch.setattr(review_verdict_poster, "time", SimpleNamespace(sleep=lambda seconds: None))
    review_verdict_poster.publish(repo, "https://github.example", bot_id, 104, target, state, "reason")
    assert sent == ([(
        "--method", "POST", f"{endpoint}/statuses/{target}",
        "-f", "context=review-verdict", "-f", f"state={state}", "-f", "description=reason",
        "-f", f"target_url=https://github.example/{repo}/pull/104",
    )] if posts else [])


def test_reviewer_status_ignores_writing_app_and_reads_newest_trusted_input(monkeypatch):
    head = "a" * 40
    endpoint = f"repos/test/example/commits/{head}/statuses?per_page=100"
    context = review_verdict_poster.INPUT_CONTEXT
    writing_app = {"id": 5, "context": context, "state": "success", "creator": {"id": 1001}}
    derived = {"id": 4, "context": "review-verdict", "state": "success", "creator": {"id": 1003}}
    denial = {"id": 3, "context": context, "state": "failure", "creator": {"id": 1003}}
    old_go = {**denial, "id": 2, "state": "success"}
    pages = [[writing_app, derived]]

    def github(*args):
        assert args == ("--paginate", "--slurp", endpoint)
        return pages

    monkeypatch.setattr(review_verdict_poster, "github", github)
    assert review_verdict_poster.reviewer_status("test/example", head, 1003) is None
    pages.append([denial, old_go])
    assert review_verdict_poster.reviewer_status("test/example", head, 1003) == (3, "failure")


def _assert_single_ci_check_producers(workflows):
    names = {
        (path.name, job_id): str(job.get("name") or job_id)
        for path in sorted(workflows.iterdir())
        if path.is_file() and path.suffix in {".yml", ".yaml"}
        for job_id, job in yaml.safe_load(path.read_bytes())["jobs"].items()
    }
    expected = {
        "ci-gate": [("ci.yml", "ci-gate")],
        "CI result": [],
    }
    for check, producers in expected.items():
        actual = [source for source, name in names.items() if check in name]
        assert actual == producers, f"{check} producers: expected {producers}, found {actual}"


def test_qa_journey_dispatch_rejects_unknown_and_conflicting_choices(root, monkeypatch):
    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())
    option = workflow[True]["workflow_dispatch"]["inputs"]["qa-journey"]
    journeys = ["foundry", "api-sdk", "replay-adjudication", "clip-render-bundle"]
    assert option["type"] == "choice" and option["default"] == "none"
    assert option["options"] == ["none", *journeys]
    job = workflow["jobs"]["qa-journey"]
    assert job["if"] == (
        "${{ github.event_name == 'workflow_dispatch' && inputs.qa-journey && inputs.qa-journey != 'none' }}"
    )
    steps = {step.get("name"): step for step in job["steps"]}
    assert "go test -count=1 -json ./..." in steps["Exercise Go SDK"]["run"]
    assert 'verify_qa_journey.py go "$RUNNER_TEMP/qa-journey/go.jsonl"' in steps["Exercise Go SDK"]["run"]
    assert all("runner." not in value for value in job["env"].values())
    source = steps["Bind evidence to the dispatched source"]
    browser = steps["Exercise Foundry authoring and research on desktop and mobile"]
    output_step = steps["Set the Foundry Playwright output directory"]
    foundry_steps = workflow["jobs"]["foundry"]["steps"]
    assert any(step is output_step for step in foundry_steps)
    output_dir = f"${{{{ steps.{output_step['id']}.outputs.path }}}}"
    suite = next(step for step in foundry_steps if step.get("name") == "Run Foundry Playwright suite")
    assert (
        source["env"]["BALOOT_OPERATOR_E2E_OUTPUT_DIR"]
        == browser["env"]["BALOOT_OPERATOR_E2E_OUTPUT_DIR"]
        == suite["env"]["BALOOT_OPERATOR_E2E_OUTPUT_DIR"]
        == output_dir
    )
    assert (
        "printf 'foundry-screenshots=%s/*/alternate-first-result-*.png\\n' "
        '"$BALOOT_OPERATOR_E2E_OUTPUT_DIR" >> "$GITHUB_OUTPUT"'
    ) in source["run"]
    assert "--output" not in browser["run"]
    foundry = steps["Verify Foundry journey evidence"]
    assert '"$FOUNDRY_JOURNEY_SCREENSHOTS"' in foundry["run"]
    screenshots = steps["Upload Foundry journey screenshots"]["with"]
    assert screenshots["path"] == foundry["env"]["FOUNDRY_JOURNEY_SCREENSHOTS"] == "${{ steps.source.outputs.foundry-screenshots }}"
    assert screenshots["if-no-files-found"] == "error"
    validation = job["steps"][0]
    assert validation["shell"] == "python"
    validate = compile(validation["run"], "QA journey dispatch validation", "exec")
    monkeypatch.setenv("VIEWER_SEAT_PROOF", "false")
    for journey in journeys:
        monkeypatch.setenv("QA_JOURNEY", journey)
        exec(validate, {})
    for journey in ("", "none", "unknown", "foundry; exit 0"):
        monkeypatch.setenv("QA_JOURNEY", journey)
        with pytest.raises(SystemExit, match="Select a declared QA journey"):
            exec(validate, {})
    monkeypatch.setenv("QA_JOURNEY", "foundry")
    monkeypatch.setenv("VIEWER_SEAT_PROOF", "true")
    with pytest.raises(SystemExit, match="Turn off viewer-seat-proof"):
        exec(validate, {})


def test_go_qa_journey_uses_the_sdk_module_identity(root):
    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())
    steps = workflow["jobs"]["sdks"]["steps"]
    proof = next(step for step in steps if step.get("name") == "Verify Go SDK module identity")
    assert '["go", "mod", "edit", "-json"], cwd="sdk/go"' in proof["run"]
    assert 'metadata["Module"]["Path"] != GO_PACKAGE' in proof["run"]
    assert "from scripts.verify_qa_journey import GO_PACKAGE" in proof["run"]


@pytest.mark.parametrize("defect", [None, "skipped", "failed", "missing", "repeated", "no-package-pass", "cached"])
def test_go_qa_journey_requires_complete_uncached_test_and_package_results(tmp_path, defect):
    verifier = verify_qa_journey
    rows = [{"Action": "start"}]
    for name in verifier.GO_TESTS[1:]:
        rows.extend({"Action": action, "Test": name} for action in ("run", "pass"))
    phases = {
        "skipped": ("run", "skip"), "failed": ("run", "fail"), "missing": (),
        "repeated": ("run", "pass", "run", "pass"),
    }.get(defect, ("run", "pass"))
    rows.extend({"Action": action, "Test": verifier.GO_TESTS[0]} for action in phases)
    if defect == "cached":
        rows.append({"Action": "output", "Output": f"ok  \t{verifier.GO_PACKAGE}\t(cached)\n"})
    if defect != "no-package-pass":
        rows.append({"Action": "pass"})
    receipt = tmp_path / "go.jsonl"
    receipt.write_text("\n".join(json.dumps({"Package": verifier.GO_PACKAGE, **row}) for row in rows))
    if defect is None:
        verifier.verify_go(receipt)
    else:
        with pytest.raises(ValueError, match="Go SDK"):
            verifier.verify_go(receipt)


@pytest.mark.parametrize("defect,message", [
    (None, ""),
    ("skipped", "complete passing browser results"),
    ("failure", "incomplete browser result"),
    ("error", "incomplete browser result"),
    ("missing-project", "one suite for each journey project"),
    ("wrong-test", "requires the named journey"),
    ("missing-screenshot", "three screenshots per browser project"),
    ("wrong-view", "screenshot set differs"),
    ("wrong-project", "screenshot set differs"),
])
def test_foundry_qa_journey_requires_the_named_test_and_screenshot_set(tmp_path, defect, message):
    verifier = verify_qa_journey
    counts = {"errors": "0", "failures": "0", "skipped": "0"}
    report = ElementTree.Element("testsuites", tests="2", **counts)
    for project in sorted(verifier.FOUNDRY_PROJECTS):
        suite = ElementTree.SubElement(report, "testsuite", hostname=project, tests="1", **counts)
        case = ElementTree.SubElement(suite, "testcase", name=verifier.FOUNDRY_TEST, classname=verifier.FOUNDRY_SPEC)
        directory = tmp_path / f"operator-journey-{project}"
        directory.mkdir()
        for name in sorted(verifier.FOUNDRY_SCREENSHOTS):
            screenshot = directory / name
            screenshot.write_bytes(verifier.PNG_SIGNATURE + b"synthetic")
    if defect == "skipped":
        suite.set("skipped", "1")
        ElementTree.SubElement(case, "skipped")
    elif defect in {"failure", "error"}:
        ElementTree.SubElement(case, defect)
    elif defect == "missing-project":
        report.remove(suite)
    elif defect == "wrong-test":
        case.set("name", "different browser case")
    elif defect == "missing-screenshot":
        screenshot.unlink()
    elif defect == "wrong-view":
        screenshot.rename(directory / "alternate-first-result-other.png")
    elif defect == "wrong-project":
        directory.rename(tmp_path / "operator-journey-wrong-chrome")
    receipt = tmp_path / "foundry.xml"
    ElementTree.ElementTree(report).write(receipt, encoding="utf-8")
    screenshot_glob = str(tmp_path / "*" / "alternate-first-result-*.png")
    if defect is None:
        verifier.verify_foundry(receipt, screenshot_glob)
    else:
        with pytest.raises(ValueError, match=message):
            verifier.verify_foundry(receipt, screenshot_glob)


def test_ci_check_names_have_single_producers(root):
    _assert_single_ci_check_producers(root / ".github/workflows")


def test_ci_check_producer_contract_rejects_duplicate_workflow_job(root, tmp_path):
    (tmp_path / "ci.yml").write_bytes((root / ".github/workflows/ci.yml").read_bytes())
    (tmp_path / "extra.yml").write_text(
        "on: push\njobs:\n  ci-gate:\n    runs-on: ubuntu-24.04\n    steps:\n      - run: exit 0\n",
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match="ci-gate producers"):
        _assert_single_ci_check_producers(tmp_path)


def test_dev_runtime_publication_follows_the_exact_main_gate(root):
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    runtime = jobs["dev-runtime"]
    assert runtime["needs"] == ["ci-gate"]
    assert " ".join(runtime["if"].split()) == (
        "!cancelled() && github.ref == 'refs/heads/main' && needs.ci-gate.result == 'success' && "
        "(github.event_name == 'push' || (github.event_name == 'schedule' && github.ref_protected))"
    )
    assert runtime["permissions"] == {
        "contents": "read",
        "actions": "read",
        "security-events": "read",
        "id-token": "write",
        "attestations": "write",
    }
    foundry = next(
        step
        for step in jobs["foundry"]["steps"]
        if step.get("name") == "Retain the tested Foundry build for dev"
    )
    assert foundry["if"] == (
        "success() && github.ref == 'refs/heads/main' && "
        "(github.event_name == 'push' || (github.event_name == 'schedule' && github.ref_protected))"
    )
    assert jobs["foundry"]["outputs"]["dev-artifact-id"] == (
        "${{ steps." + foundry["id"] + ".outputs.artifact-id }}"
    )
    assert jobs["ci-gate"]["outputs"]["dev-foundry-artifact-id"] == (
        "${{ needs.foundry.outputs.dev-artifact-id }}"
    )
    checkout, require_artifact, full, codeql, download, stage, smoke, attest, bundle, verify, publish = runtime["steps"]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["persist-credentials"] is False
    artifact_id = "${{ needs.ci-gate.outputs.dev-foundry-artifact-id }}"
    assert require_artifact["env"] == {"FOUNDRY_ARTIFACT_ID": artifact_id}
    assert '[[ "$FOUNDRY_ARTIFACT_ID" =~ ^[1-9][0-9]*$ ]]' in require_artifact["run"]
    assert "exit 1" in require_artifact["run"]
    assert download["with"] == {
        "artifact-ids": artifact_id,
        "path": "${{ runner.temp }}/dev-foundry",
        "digest-mismatch": "error",
    }
    assert stage["shell"] == "python"
    assert "docker build --target runtime" in smoke["run"]
    assert "balootx-dev:$GITHUB_SHA" in smoke["run"]
    assert all(path in smoke["run"] for path in ("/healthz", "/readyz", "/foundry", "/foundry-assets/assets/"))
    assert attest["with"]["subject-path"] == "${{ runner.temp }}/dev-runtime.tar.gz"
    assert bundle["env"]["BUNDLE_PATH"] == "${{ steps.dev-attestation.outputs.bundle-path }}"
    assert full["if"] == codeql["if"] == verify["if"] == "github.event_name == 'schedule'"
    assert full["with"]["name"] == "nightly-full-result-${{ github.run_attempt }}"
    assert full["with"]["digest-mismatch"] == "error"
    assert codeql["run"] == "python -I ci/tier3.py security"
    inventory = next(step for step in jobs["preflight"]["steps"] if step.get("id") == "tier3-inventory")
    assert inventory["if"] == "github.event_name == 'schedule'"
    assert inventory["env"]["TIER3_GATE_NAME"] == jobs["ci-gate"]["name"]
    assert jobs["preflight"]["outputs"]["tier3-jobs"] == "${{ steps.tier3-inventory.outputs.jobs }}"
    assert jobs["ci-gate"]["outputs"]["tier3-jobs"] == "${{ needs.preflight.outputs.tier3-jobs }}"
    assert codeql["env"]["TIER3_JOBS"] == "${{ needs.ci-gate.outputs.tier3-jobs }}"
    assert codeql["env"]["FOUNDRY_ARTIFACT_ID"] == verify["env"]["FOUNDRY_ARTIFACT_ID"] == artifact_id
    assert codeql["env"]["FOUNDRY_ARTIFACT_NAME"] == verify["env"]["FOUNDRY_ARTIFACT_NAME"] == foundry["with"]["name"]
    assert '--source-ref "$GITHUB_REF"' in verify["run"] and '--source-digest "$GITHUB_SHA"' in verify["run"]
    assert '--signer-digest "$GITHUB_SHA" --format json' in verify["run"]
    assert verify["shell"] == "bash"
    assert verify["run"].splitlines()[-1] == "python -I ci/tier3.py lkgr"
    assert publish["with"]["name"] == (
        "${{ format('{0}-{1}-{2}', github.event_name == 'schedule' && 'tier3-lkgr-runtime' || "
        "'dev-runtime', github.sha, github.run_attempt) }}"
    )
    assert publish["with"]["path"].splitlines() == [
        "${{ runner.temp }}/dev-runtime.tar.gz",
        "${{ runner.temp }}/dev-runtime.intoto.jsonl",
        "${{ github.event_name == 'schedule' && format('{0}/tier3-lkgr.json', runner.temp) || '' }}",
    ]


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("pass", None),
        ("older-analysis-error", None),
        ("earlier-independent-analysis", None),
        ("overlapping-analyses", "ambiguous latest managed CodeQL analysis"),
        ("pending", "incomplete or failed"),
        ("failed-rerun", "incomplete or failed"),
        ("newer-run-pending", "latest default CodeQL run is incomplete or failed"),
        ("old-run-rerun", "latest default CodeQL attempt is incomplete or failed"),
        ("older-green-rerun-masks-missing-job", "five configured"),
        ("older-failed-run", None),
        ("ambiguous-run-time", "ambiguous latest managed CodeQL run"),
        ("incomplete-page", "incomplete GitHub response"),
        ("invalid-run-id", "positive, unique provider IDs"),
        ("invalid-attempt", "positive provider attempt"),
        ("duplicate-run-id", "positive, unique provider IDs"),
        ("missing-job", "five configured"),
        ("failed-job", "provider job is incomplete"),
        ("carried-job", "provider job is incomplete"),
        ("wrong-job-run", "provider job is incomplete"),
        ("duplicate-job-id", "positive, unique provider IDs"),
        ("invalid-job-time", "explicit UTC"),
        ("missing-analysis", "missing managed"),
        ("wrong-sha", "missing managed"),
        ("failed-analysis", "latest managed CodeQL analysis is failed or incomplete"),
        (
            "newer-analysis-error",
            "latest managed CodeQL analysis is failed or incomplete",
        ),
        (
            "newer-analysis-wrong-tool",
            "latest managed CodeQL analysis is failed or incomplete",
        ),
        ("zero-rules", "latest managed CodeQL analysis is failed or incomplete"),
        ("wrong-mode", "build mode differs"),
        ("duplicate-analysis-id", "positive, unique provider IDs"),
        ("invalid-analysis-id", "positive, unique provider IDs"),
        ("invalid-analysis-time", "explicit UTC"),
        ("duplicate-upload-id", "unique, non-zero provider SARIF IDs"),
        ("failed-upload", "upload processing is incomplete"),
        ("high", "open high"),
        ("critical", "open critical"),
        ("invalid-alerts", "invalid alert evidence"),
        ("alerts-unavailable", "synthetic API failure"),
        ("analyses-unavailable", "synthetic API failure"),
        ("wrong-initial-head", "protected main differs"),
        ("drift", "protected main differs"),
        ("attempt-changed", "changed during qualification"),
        ("analysis-changed", "changed during qualification"),
    ],
)
def test_tier3_managed_codeql_requires_complete_exact_evidence(
    monkeypatch, case, message
):
    head, other = "a" * 40, "b" * 40
    attempt = 2 if case in {"failed-rerun", "carried-job"} else 1
    modes = {
        "actions": "none",
        "c-cpp": "none",
        "go": "autobuild",
        "javascript-typescript": "none",
        "python": "none",
    }
    run = {
        "id": 5,
        "run_attempt": attempt,
        "event": "dynamic",
        "path": "dynamic/github-code-scanning/codeql",
        "head_branch": "main",
        "head_sha": head,
        "created_at": "2026-12-04T10:00:00Z",
        "run_started_at": "2026-12-04T10:00:01Z",
        "status": "completed",
        "conclusion": "success",
    }
    jobs = [
        {
            "name": f"Analyze ({lang})",
            "id": i,
            "head_sha": head,
            "head_branch": "main",
            "run_id": 5,
            "run_attempt": attempt,
            "status": "completed",
            "conclusion": "success",
            "started_at": "2026-12-04T10:00:01Z",
            "completed_at": "2026-12-04T10:00:03Z",
        }
        for i, lang in enumerate(modes, 1)
    ]
    analyses = []
    for i, (lang, mode) in enumerate(modes.items(), 11):
        category = f"/language:{lang}"
        analyses.append(
            {
                "id": i,
                "sarif_id": f"00000000-0000-0000-0000-{i:012x}",
                "commit_sha": head,
                "ref": "refs/heads/main",
                "category": category,
                "analysis_key": "dynamic/github-code-scanning/codeql:analyze",
                "rules_count": 10,
                "error": "",
                "warning": "synthetic informational warning",
                "tool": {"name": "CodeQL"},
                "created_at": "2026-12-04T12:00:02Z",
                "environment": json.dumps({"build-mode": mode}),
            }
        )
    if case == "pending":
        run["status"] = "in_progress"
    if case == "failed-rerun":
        run["conclusion"] = "failure"
    if case == "invalid-run-id":
        run["id"] = False
    if case == "invalid-attempt":
        run["run_attempt"] = 0
    if case == "missing-job":
        jobs.pop()
    if case == "failed-job":
        jobs[-1]["conclusion"] = "failure"
    if case == "carried-job":
        jobs[-1]["run_attempt"] = 1
    if case == "wrong-job-run":
        jobs[-1]["run_id"] = 2
    if case == "duplicate-job-id":
        jobs[-1]["id"] = jobs[0]["id"]
    if case == "invalid-job-time":
        jobs[-1]["completed_at"] = "2026-12-04T10:00:03"
    if case == "missing-analysis":
        analyses.pop()
    if case == "wrong-sha":
        analyses[-1]["commit_sha"] = other
    if case == "failed-analysis":
        analyses[-1]["error"] = "synthetic failure"
    if case == "zero-rules":
        analyses[-1]["rules_count"] = 0
    if case == "duplicate-analysis-id":
        analyses[-1]["id"] = analyses[0]["id"]
    if case == "invalid-analysis-id":
        analyses[-1]["id"] = 0
    if case == "invalid-analysis-time":
        analyses[-1]["created_at"] = "2026-12-04T11:00:02+01:00"
    if case == "duplicate-upload-id":
        analyses[-1]["sarif_id"] = analyses[0]["sarif_id"]
    if case == "earlier-independent-analysis":
        analyses[-1]["created_at"] = "2026-12-04T09:59:59Z"
    if case == "wrong-mode":
        analyses[-1]["environment"] = analyses[-1]["environment"].replace(
            '"none"', '"autobuild"'
        )
    if case in {
        "overlapping-analyses",
        "older-analysis-error",
        "newer-analysis-error",
        "newer-analysis-wrong-tool",
    }:
        row = analyses[0]
        created_at = {
            "overlapping-analyses": row["created_at"],
            "older-analysis-error": "2026-12-04T01:00:00Z",
            "newer-analysis-error": "2026-12-04T13:00:00Z",
            "newer-analysis-wrong-tool": "2026-12-04T13:00:00Z",
        }[case]
        analyses.append(
            {
                **row,
                "id": 90,
                "sarif_id": "00000000-0000-0000-0000-000000000090",
                "created_at": created_at,
                "error": "synthetic upload error"
                if case.endswith("analysis-error")
                else "",
                "tool": {"name": "other"}
                if case == "newer-analysis-wrong-tool"
                else row["tool"],
            }
        )
    analyses.sort(key=lambda row: row["created_at"], reverse=True)
    calls = []
    rerun = {**run, "run_attempt": 2, "run_started_at": "2026-12-04T10:30:00Z"}
    older_rerun = {
        **rerun,
        "id": 4,
        "created_at": "2026-12-04T09:55:00Z",
        "conclusion": "failure",
    }

    if case == "older-green-rerun-masks-missing-job":
        older_rerun["conclusion"] = "success"

    def api(path, **params):
        calls.append(f"{path}:terminal" if params.get("page") == 2 else path)
        if path == "branches/main":
            drifted = case == "wrong-initial-head" or (
                case == "drift" and calls.count(path) > 1
            )
            return {"protected": True, "commit": {"sha": other if drifted else head}}
        if path == "actions/runs":
            assert params["head_sha"] == head and params["event"] == "dynamic"
            rows = [run]
            if case in {"old-run-rerun", "older-green-rerun-masks-missing-job"}:
                rows.append(older_rerun)
            if case == "older-failed-run":
                rows.insert(
                    0,
                    {
                        **run,
                        "id": 99,
                        "created_at": "2026-12-04T09:55:00Z",
                        "conclusion": "failure",
                    },
                )
            if case == "ambiguous-run-time":
                rows.append({**run, "id": 4})
            if case == "duplicate-run-id":
                rows.append({**run, "run_attempt": 2})
            if case == "newer-run-pending":
                rows.insert(
                    0,
                    {
                        **run,
                        "id": 6,
                        "created_at": "2026-12-04T10:01:00Z",
                        "status": "in_progress",
                    },
                )
            if case == "attempt-changed" and calls.count(path) > 1:
                rows[-1] = rerun
            return {
                "total_count": len(rows) + (case == "incomplete-page"),
                "workflow_runs": rows,
            }
        if path == "actions/runs/4/attempts/2":
            return older_rerun
        if path == "actions/runs/5/attempts/2":
            return run if attempt == 2 else rerun
        if path == "actions/runs/4/attempts/2/jobs" and case == "older-green-rerun-masks-missing-job":
            older_jobs = [{**job, "run_id": 4, "run_attempt": 2} for job in jobs]
            return {"total_count": len(older_jobs), "jobs": older_jobs}
        if path.startswith("actions/runs/5/attempts/") and path.endswith("/jobs"):
            current = jobs[:-1] if case == "older-green-rerun-masks-missing-job" else jobs
            if case == "attempt-changed" and calls.count("actions/runs") > 1:
                assert path == "actions/runs/5/attempts/2/jobs"
                current = [{**job, "run_attempt": 2} for job in jobs]
            else:
                assert path == f"actions/runs/5/attempts/{attempt}/jobs"
            return {"total_count": len(current), "jobs": current}
        if path == "code-scanning/analyses":
            if params.get("page") == 2:
                return []
            assert params == {
                "paginate": True,
                "ref": "refs/heads/main",
                "sort": "created",
                "direction": "desc",
                "per_page": 100,
            }
            if case == "analyses-unavailable":
                raise ValueError("synthetic API failure")
            if case == "analysis-changed" and calls.count(path) > 1:
                return [[{**analyses[0], "id": 201}, *analyses[1:]]]
            return [analyses]
        if path.startswith("code-scanning/sarifs/"):
            assert path.rsplit("/", 1)[-1] in {row["sarif_id"] for row in analyses}
            return {
                "processing_status": "pending"
                if case == "failed-upload"
                else "complete",
                "errors": None,
            }
        assert path == "code-scanning/alerts"
        assert params == {
            "ref": "refs/heads/main",
            "state": "open",
            "severity": params["severity"],
            "per_page": 1,
        }
        if case == "alerts-unavailable":
            raise ValueError("synthetic API failure")
        if case == "invalid-alerts":
            return {}
        return [{"number": 1}] if case == params["severity"] else []

    monkeypatch.setattr(tier3, "api", api)
    if message:
        with pytest.raises(ValueError, match=message):
            tier3.managed_evidence(head)
    else:
        evidence = tier3.managed_evidence(head)
        assert calls[0] == calls[-1] == "branches/main"
        assert calls.count("actions/runs") == calls.count("code-scanning/analyses") == 2
        assert calls.count("code-scanning/analyses:terminal") == 2
        assert calls.count("code-scanning/alerts") == 2
        assert evidence["runId"] == 5
        assert evidence["runAttempt"] == attempt
        assert evidence["jobs"] == {job["name"]: job["id"] for job in jobs}
        assert {analysis["analysisId"] for analysis in evidence["analyses"]} == set(
            range(11, 16)
        )
        assert {path for path in calls if path.startswith("code-scanning/sarifs/")} == {
            f"code-scanning/sarifs/{row['sarif_id']}"
            for row in analyses
            if row["id"] != 90
        }


@pytest.mark.parametrize(
    ("status", "conclusion"),
    [
        ("completed", "failure"),
        ("completed", "cancelled"),
        ("queued", None),
        ("in_progress", None),
    ],
)
def test_tier3_newer_bad_run_cannot_fall_back_to_older_success(
    monkeypatch, status, conclusion
):
    head = "a" * 40
    old = {
        "id": 90,
        "run_attempt": 1,
        "event": "dynamic",
        "path": "dynamic/github-code-scanning/codeql",
        "head_branch": "main",
        "head_sha": head,
        "created_at": "2026-12-04T10:00:00Z",
        "status": "completed",
        "conclusion": "success",
    }
    new = {
        **old,
        "id": 1,
        "created_at": "2026-12-04T10:01:00Z",
        "status": status,
        "conclusion": conclusion,
    }
    monkeypatch.setattr(
        tier3,
        "api",
        lambda path, **params: {"total_count": 2, "workflow_runs": [old, new]},
    )
    with pytest.raises(
        ValueError, match="latest default CodeQL run is incomplete or failed"
    ):
        tier3.latest_managed_attempt(head)


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("newer-green-rerun", None),
        ("missing-attempt-order", "cannot establish managed CodeQL rerun order"),
        ("stale-attempt-order", "cannot establish managed CodeQL rerun order"),
        ("attempt-detail-disagrees", "changed or could not be confirmed"),
        ("newer-queued-rerun", "latest default CodeQL attempt is incomplete or failed"),
        ("latest-run-red", "latest default CodeQL run is incomplete or failed"),
    ],
)
def test_tier3_orders_reruns_only_from_provider_attempt_metadata(
    monkeypatch, case, message
):
    head = "a" * 40
    old = {
        "id": 5,
        "run_attempt": 2,
        "event": "dynamic",
        "path": "dynamic/github-code-scanning/codeql",
        "head_branch": "main",
        "head_sha": head,
        "created_at": "2026-12-04T10:00:00Z",
        "run_started_at": "2026-12-04T13:00:00Z",
        "status": "completed",
        "conclusion": "success",
    }
    recent = {**old, "id": 6, "run_attempt": 1, "created_at": "2026-12-04T12:00:00Z"}
    if case == "missing-attempt-order":
        old["run_started_at"] = None
    if case == "stale-attempt-order":
        old["run_started_at"] = old["created_at"]
    if case == "latest-run-red":
        recent["conclusion"] = "failure"
    if case == "newer-queued-rerun":
        old.update(status="queued", conclusion=None, run_started_at=None)
    detail = {
        **old,
        "created_at": "2026-12-04T13:00:01Z"
        if case in {"newer-green-rerun", "newer-queued-rerun"}
        else old["created_at"],
        "run_attempt": 1 if case == "attempt-detail-disagrees" else old["run_attempt"],
    }

    def api(path, **params):
        if path == "actions/runs":
            return {"total_count": 2, "workflow_runs": [recent, old]}
        assert path == "actions/runs/5/attempts/2"
        return detail

    monkeypatch.setattr(tier3, "api", api)
    if message:
        with pytest.raises(ValueError, match=message):
            tier3.latest_managed_attempt(head)
    else:
        assert tier3.latest_managed_attempt(head) == (6, 1)


@pytest.mark.parametrize(
    ("status", "conclusion", "attempt_minute", "veto"),
    [
        ("completed", "failure", 20, True),
        ("completed", "cancelled", 20, True),
        ("in_progress", None, 20, True),
        ("queued", None, 20, True),
        ("completed", "failure", 10, True),
        ("completed", "failure", 5, False),
        ("completed", "success", 20, False),
    ],
)
def test_tier3_every_newer_managed_attempt_can_veto_promotion(
    monkeypatch, status, conclusion, attempt_minute, veto
):
    head = "a" * 40
    selected = {
        "id": 6,
        "run_attempt": 1,
        "event": "dynamic",
        "path": "dynamic/github-code-scanning/codeql",
        "head_branch": "main",
        "head_sha": head,
        "created_at": "2026-12-04T12:10:00Z",
        "run_started_at": "2026-12-04T12:10:00Z",
        "status": "completed",
        "conclusion": "success",
    }
    attempt_created = f"2026-12-04T12:{attempt_minute:02}:00Z"
    observed = {
        **selected,
        "id": 5,
        "run_attempt": 2,
        "created_at": "2026-12-04T12:04:00Z",
        "run_started_at": None if status == "queued" else attempt_created,
        "status": status,
        "conclusion": conclusion,
    }
    later_green_rerun = {
        **selected,
        "id": 4,
        "run_attempt": 2,
        "created_at": "2026-12-04T12:01:00Z",
        "run_started_at": "2026-12-04T12:30:00Z",
    }

    def api(path, **params):
        if path == "actions/runs":
            return {
                "total_count": 3,
                "workflow_runs": [selected, later_green_rerun, observed],
            }
        if path == "actions/runs/5/attempts/2":
            return {**observed, "created_at": attempt_created}
        assert path == "actions/runs/4/attempts/2"
        return {**later_green_rerun, "created_at": later_green_rerun["run_started_at"]}

    monkeypatch.setattr(tier3, "api", api)
    if veto:
        with pytest.raises(
            ValueError, match="default CodeQL attempt is incomplete or failed"
        ):
            tier3.latest_managed_attempt(head)
    else:
        assert tier3.latest_managed_attempt(head) == (6, 1)


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("complete", None),
        ("exact-boundary", None),
        ("short-intermediate-page", "incomplete CodeQL analysis pagination"),
        ("truncated-at-boundary", "incomplete CodeQL analysis pagination"),
        ("truncated-after-short-page", "incomplete CodeQL analysis pagination"),
        ("overlap", "positive, unique provider IDs"),
        ("out-of-order", "ambiguous CodeQL analysis pagination order"),
    ],
)
def test_tier3_requires_complete_ordered_analysis_pages(monkeypatch, case, message):
    first = [{"id": i, "created_at": "2026-12-04T10:00:00Z"} for i in range(1, 101)]
    second = [{"id": 101, "created_at": "2026-12-04T09:00:00Z"}]
    pages = [first, second]
    if case in {"exact-boundary", "truncated-at-boundary"}:
        pages = [first]
    if case == "short-intermediate-page":
        first.pop()
    if case == "overlap":
        second[0]["id"] = 100
    if case == "out-of-order":
        second[0]["created_at"] = "2026-12-04T11:00:00Z"

    def api(path, **params):
        assert path == "code-scanning/analyses"
        if params.get("paginate") is True:
            return pages
        assert params["page"] == len(pages) + 1
        return second if case.startswith("truncated-") else []

    monkeypatch.setattr(tier3, "api", api)
    if message:
        with pytest.raises(ValueError, match=message):
            tier3.code_scanning_analyses()
    else:
        assert tier3.code_scanning_analyses() == [row for page in pages for row in page]


@pytest.fixture
def tier3_full_suite():
    source = {
        "event": "schedule",
        "ref": "refs/heads/main",
        "head": "a" * 40,
        "tree": "b" * 40,
        "runId": "123",
        "runAttempt": "2",
    }
    producers = {
        name: details["result"]
        for name, details in full_gate_results("schedule").items()
    }
    return source, {
        **source,
        "eventHead": source["head"],
        "profile": "full",
        "result": "success",
        "producers": producers,
    }


def test_tier3_requires_green_full_suite_from_the_scheduled_attempt(tier3_full_suite):
    source, full = tier3_full_suite
    tier3.verify_full_suite(source, full)
    with pytest.raises(ValueError, match="full-suite"):
        tier3.verify_full_suite(source, {**full, "result": "failure"})
    with pytest.raises(ValueError, match="different source or attempt"):
        tier3.verify_full_suite(source, {**full, "runAttempt": "1"})
    with pytest.raises(ValueError, match="missing its producer results"):
        tier3.verify_full_suite(source, {**full, "producers": None})
    with pytest.raises(ValueError, match="CI producers differ"):
        tier3.verify_full_suite(
            source,
            {**full, "producers": {**full["producers"], "python-coverage": "failure"}},
        )
    del full["producers"]["python-coverage"]
    with pytest.raises(ValueError, match="CI producers differ"):
        tier3.verify_full_suite(source, full)


@pytest.fixture
def tier3_inventory(root):
    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())
    return tier3.scheduled_inventory(workflow["jobs"], "Nightly full suite result")


def test_tier3_inventory_expands_matrix_legs_and_transitive_prerequisites(
    tier3_inventory,
):
    assert tier3_inventory["python-backend-run"] == [
        f"python-backend-run ({version}, {shard})"
        for version in ("3.12", "3.13")
        for shard in range(1, 5)
    ]
    assert tier3_inventory["native-sanitizers"] == [
        "native-sanitizers (address)",
        "native-sanitizers (undefined, -fno-sanitize-recover=all)",
    ]
    assert tier3.scheduled_inventory(
        {
            "ci-gate": {"needs": ["coverage"]},
            "coverage": {"needs": "wheel"},
            "wheel": {},
        },
        "result",
    ) == {"ci-gate": ["result"], "coverage": ["coverage"], "wheel": ["wheel"]}


@pytest.mark.parametrize(
    ("defect", "message"),
    [
        (None, None),
        ("current-attempt-changed", "current provider CI run or attempt differs"),
        ("carried-matrix-leg", "provider job is incomplete"),
        ("carried-prerequisite", "provider job is incomplete"),
        ("carried-gate", "provider job is incomplete"),
        ("missing-matrix-leg", "missing required provider jobs"),
        ("missing-prerequisite", "missing required provider jobs"),
        ("ambiguous-job", "ambiguous scheduled provider job"),
        ("duplicate-job-id", "positive, unique provider IDs"),
        ("partial-jobs-page", "incomplete GitHub response"),
        ("missing-inventory", "inventory differs"),
        ("ambiguous-inventory", "ambiguous scheduled provider inventory"),
        ("stale-artifact-name", "Foundry artifact does not match"),
        ("mismatched-artifact-id", "Foundry artifact does not match"),
        ("stale-artifact-clock", "Foundry artifact does not match"),
        ("artifact-wrong-run", "Foundry artifact does not match"),
        ("expired-artifact", "Foundry artifact does not match"),
        ("ambiguous-artifact", "exactly one Foundry artifact"),
        ("missing-artifact", "exactly one Foundry artifact"),
    ],
)
def test_tier3_requires_provider_jobs_and_foundry_from_current_attempt(
    monkeypatch,
    tier3_full_suite,
    tier3_inventory,
    defect,
    message,
):
    source, full = tier3_full_suite
    inventory = tier3_inventory
    run = {
        "id": 123,
        "run_attempt": 2,
        "event": "schedule",
        "path": ".github/workflows/ci.yml",
        "head_branch": "main",
        "head_sha": source["head"],
    }
    names = {
        name: full["producers"].get(key, "success")
        for key, legs in inventory.items()
        for name in legs
    }
    jobs = [
        {
            "id": i,
            "name": name,
            "head_sha": source["head"],
            "head_branch": "main",
            "run_id": 123,
            "run_attempt": 2,
            "status": "completed",
            "conclusion": conclusion,
            "started_at": "2026-12-04T10:00:01Z",
            "completed_at": "2026-12-04T10:00:03Z",
        }
        for i, (name, conclusion) in enumerate(names.items(), 1)
    ]
    jobs_by_name = {row["name"]: row for row in jobs}
    artifact = {
        "id": 891,
        "name": "dev-foundry-2",
        "expired": False,
        "created_at": "2026-12-04T10:00:02Z",
        "workflow_run": {"id": 123, "head_branch": "main", "head_sha": source["head"]},
    }
    artifacts = [artifact]
    leg = "python-backend-run (3.12, 4)"
    if defect == "current-attempt-changed":
        run["run_attempt"] = 3
    if defect == "carried-matrix-leg":
        jobs_by_name[leg]["run_attempt"] = 1
    if defect == "carried-prerequisite":
        jobs_by_name["ffmpeg-packages"]["run_attempt"] = 1
    if defect == "carried-gate":
        jobs_by_name["Nightly full suite result"]["run_attempt"] = 1
    if defect == "missing-matrix-leg":
        jobs.remove(jobs_by_name[leg])
    if defect == "missing-prerequisite":
        jobs.remove(jobs_by_name["ffmpeg-packages"])
    if defect == "ambiguous-job":
        jobs.append({**jobs_by_name[leg], "id": 999})
    if defect == "duplicate-job-id":
        jobs_by_name[leg]["id"] = jobs_by_name["foundry"]["id"]
    if defect == "missing-inventory":
        del inventory["ffmpeg-packages"]
    if defect == "ambiguous-inventory":
        inventory["foundry"] = inventory["preflight"]
    if defect == "stale-artifact-name":
        artifact["name"] = "dev-foundry-1"
    if defect == "mismatched-artifact-id":
        artifact["id"] = 890
    if defect == "stale-artifact-clock":
        artifact["created_at"] = "2026-12-04T09:00:02Z"
    if defect == "artifact-wrong-run":
        artifact["workflow_run"]["id"] = 222
    if defect == "expired-artifact":
        artifact["expired"] = True
    if defect == "ambiguous-artifact":
        artifacts.append({**artifact, "id": 892})
    if defect == "missing-artifact":
        artifacts.clear()

    def api(path, **params):
        if path == "actions/runs/123":
            return run
        if path == "actions/runs/123/attempts/2/jobs":
            return {
                "total_count": len(jobs) + (defect == "partial-jobs-page"),
                "jobs": jobs,
            }
        assert path == "actions/runs/123/artifacts"
        assert params["name"] == "dev-foundry-2"
        return {"total_count": len(artifacts), "artifacts": artifacts}

    monkeypatch.setattr(tier3, "api", api)
    if message:
        with pytest.raises(ValueError, match=message):
            tier3.ci_attempt_evidence(source, full, inventory, 891, "dev-foundry-2")
    else:
        receipt = tier3.ci_attempt_evidence(
            source, full, inventory, 891, "dev-foundry-2"
        )
        assert receipt["jobs"] == {
            name: jobs_by_name[name]["id"]
            for name, conclusion in names.items()
            if conclusion == "success"
        }
        assert receipt["foundryArtifact"] == {
            "id": 891,
            "name": "dev-foundry-2",
            "jobId": jobs_by_name["foundry"]["id"],
        }


@pytest.mark.parametrize(
    ("defect", "message"),
    [
        (None, None),
        ("run", "attestation"),
        ("attempt", "attestation"),
        ("event", "attestation"),
        ("unverified", "attestation"),
        ("unexpected-runner", "GitHub-hosted runner"),
        ("missing-runner", "GitHub-hosted runner"),
        ("main-drift", "protected main differs"),
        ("main-drift-after-alerts", "protected main differs"),
        ("codeql-rerun", "changed across signing"),
        ("codeql-rerun-after-alerts", "changed during qualification"),
        ("analysis-replaced", "changed across signing"),
        ("analysis-replaced-after-alerts", "changed during qualification"),
        ("job-replaced-after-alerts", "changed during qualification"),
        ("upload-pending-after-signing", "upload processing is incomplete"),
        ("ci-rerun-after-alerts", "current provider CI run or attempt differs"),
        ("high-after-signing", "open high"),
        ("critical-after-signing", "open critical"),
        ("alerts-unavailable-after-signing", "synthetic alert read failure"),
        ("different-foundry", "artifact differs"),
    ],
)
def test_tier3_marks_lkgr_only_with_current_evidence(
    monkeypatch, tmp_path, tier3_full_suite, defect, message
):
    source, full = tier3_full_suite
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/project")
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("FOUNDRY_ARTIFACT_ID", "891")
    monkeypatch.setenv("FOUNDRY_ARTIFACT_NAME", "dev-foundry-2")
    monkeypatch.setattr(tier3, "identity", lambda: source)
    monkeypatch.setattr(tier3.sys, "argv", ["tier3.py", "lkgr"])
    run_id = "456" if defect == "run" else "123"
    attempt = "1" if defect == "attempt" else "2"
    event = "push" if defect == "event" else "schedule"
    invocation = (
        f"https://github.com/example/project/actions/runs/{run_id}/attempts/{attempt}"
    )
    predicate = {
        "buildDefinition": {
            "internalParameters": {
                "github": {"event_name": event, "runner_environment": "github-hosted"}
            }
        },
        "runDetails": {"metadata": {"invocationId": invocation}},
    }
    certificate = {}
    if defect != "missing-runner":
        certificate["runnerEnvironment"] = (
            "isolated-runner" if defect == "unexpected-runner" else "github-hosted"
        )
    verified = (
        []
        if defect == "unverified"
        else [
            {
                "verificationResult": {
                    "signature": {"certificate": certificate},
                    "statement": {"predicate": predicate},
                }
            }
        ]
    )
    upload = "00000000-0000-0000-0000-000000000011"
    codeql = {
        "head": source["head"],
        "runId": 5,
        "runAttempt": 1,
        "jobs": {"Analyze (python)": 8},
        "analyses": [
            {"category": "/language:python", "analysisId": 17, "sarifId": upload}
        ],
    }
    ci = {
        "foundryArtifact": {
            "id": 890 if defect == "different-foundry" else 891,
            "name": "dev-foundry-2",
        }
    }
    (tmp_path / "tier3-full").mkdir()
    (tmp_path / "tier3-full/nightly-full-result.json").write_text(json.dumps(full))
    (tmp_path / "tier3-codeql.json").write_text(
        json.dumps({**source, "managed": codeql, "ciAttempt": ci})
    )
    (tmp_path / "tier3-runtime-provenance.json").write_text(json.dumps(verified))
    runtime = tmp_path / "dev-runtime.tar.gz"
    bundle = tmp_path / "dev-runtime.intoto.jsonl"
    runtime.write_bytes(b"synthetic runtime")
    bundle.write_bytes(b"synthetic bundle")
    calls = []
    alerts = []

    def managed_state(head):
        assert head == source["head"]
        calls.append("managed-state")
        if defect == "codeql-rerun" or (
            alerts and defect == "codeql-rerun-after-alerts"
        ):
            return {**codeql, "runAttempt": 2}
        if defect == "analysis-replaced" or (
            alerts and defect == "analysis-replaced-after-alerts"
        ):
            return {**codeql, "analyses": [{**codeql["analyses"][0], "analysisId": 18}]}
        if alerts and defect == "job-replaced-after-alerts":
            return {**codeql, "jobs": {"Analyze (python)": 9}}
        return codeql

    def api(path, **params):
        calls.append(path)
        if path == "branches/main":
            drift = defect == "main-drift" or (
                alerts and defect == "main-drift-after-alerts"
            )
            return {
                "protected": True,
                "commit": {"sha": "c" * 40 if drift else source["head"]},
            }
        if path == "actions/runs/123":
            return {
                "id": 123,
                "run_attempt": 3 if alerts and defect == "ci-rerun-after-alerts" else 2,
                "event": "schedule",
                "path": ".github/workflows/ci.yml",
                "head_branch": "main",
                "head_sha": source["head"],
            }
        if path == f"code-scanning/sarifs/{upload}":
            return {
                "processing_status": "pending"
                if defect == "upload-pending-after-signing"
                else "complete",
                "errors": None,
            }
        assert path == "code-scanning/alerts"
        assert params["ref"] == "refs/heads/main" and params["state"] == "open"
        severity = params["severity"]
        alerts.append(severity)
        if defect == "alerts-unavailable-after-signing":
            raise ValueError("synthetic alert read failure")
        return [{"number": 1}] if defect == f"{severity}-after-signing" else []

    monkeypatch.setattr(tier3, "managed_state", managed_state)
    monkeypatch.setattr(tier3, "api", api)
    destination = tmp_path / "tier3-lkgr.json"
    if message:
        with pytest.raises(ValueError, match=message):
            tier3.main()
        assert not destination.exists()
    else:
        tier3.main()
        assert calls == [
            "branches/main",
            "actions/runs/123",
            "managed-state",
            f"code-scanning/sarifs/{upload}",
            "code-scanning/alerts",
            "code-scanning/alerts",
            "managed-state",
            "actions/runs/123",
            "branches/main",
        ]
        assert alerts == ["high", "critical"]
        receipt = json.loads(destination.read_bytes())
        final = receipt.pop("finalCodeqlAlerts")
        assert tier3.utc_timestamp(final.pop("observedAt"))
        assert final == {
            "head": source["head"],
            "runId": 5,
            "runAttempt": 1,
            "openAlerts": {"high": 0, "critical": 0},
        }
        assert receipt == {
            **source,
            "kind": "lkgr",
            "fullSuite": full,
            "codeql": codeql,
            "ciAttempt": ci,
            "foundryArtifactId": "891",
            "runtimeSha256": sha256(runtime.read_bytes()).hexdigest(),
            "attestationSha256": sha256(bundle.read_bytes()).hexdigest(),
        }


@pytest.mark.parametrize(
    "failure",
    [subprocess.CalledProcessError(1, "gh"), subprocess.TimeoutExpired("gh", 20)],
)
def test_tier3_api_failure_never_yields_evidence(monkeypatch, failure):
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/project")

    def unavailable(*args, **kwargs):
        raise failure

    monkeypatch.setattr(tier3.subprocess, "check_output", unavailable)
    with pytest.raises(ValueError, match="did not provide usable Tier 3 evidence"):
        tier3.api("code-scanning/alerts", severity="critical")


@pytest.mark.skipif(
    os.name == "nt", reason="hosted producer uses Linux Bash and Docker"
)
@pytest.mark.parametrize("final_state", ["running healthy", "exited starting"])
@pytest.mark.requires_posix
def test_dev_runtime_waits_for_startup_before_using_the_published_port(
    root, tmp_path, final_state
):
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    smoke = next(
        step["run"]
        for step in jobs["dev-runtime"]["steps"]
        if step.get("name") == "Build and smoke-check the runtime with synthetic data"
    )
    fake = r'''#!/usr/bin/env bash
set -eu
tool=${0##*/}
printf '%s %s\n' "$tool" "${1:-}" >>"$RUNNER_TEMP/calls"
case "$tool:${1:-}" in
  docker:run) printf 'container\n' ;;
  docker:inspect)
    if [[ ! -e "$RUNNER_TEMP/inspected" ]]; then
      touch "$RUNNER_TEMP/inspected"
      printf 'running starting\n'
    else
      printf '%s\n' "$FINAL_STATE"
      [[ "$FINAL_STATE" != 'running healthy' ]] || touch "$RUNNER_TEMP/healthy"
    fi ;;
  docker:port)
    test -e "$RUNNER_TEMP/healthy"
    printf '127.0.0.1:18080\n' ;;
  docker:save) printf 'runtime image\n' ;;
  docker:logs) printf 'startup diagnostic\n' ;;
  docker:build|docker:rm|sleep:1) ;;
  curl:*)
    test -e "$RUNNER_TEMP/healthy"
    case "${@: -1}" in
      */healthz) printf '{"status":"ok"}\n' ;;
      */readyz) printf '{"status":"ready"}\n' ;;
      */foundry) printf '<script src="/foundry-assets/assets/entry.js"></script>\n' ;;
      */foundry-assets/assets/entry.js) ;;
      *) exit 2 ;;
    esac ;;
  *) exit 2 ;;
esac
'''
    for name in ("curl", "docker", "sleep"):
        tool = tmp_path / name
        tool.write_text(fake, encoding="utf-8")
        tool.chmod(0o755)

    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", smoke],
        cwd=root,
        env={
            **os.environ,
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_SHA": head,
            "FINAL_STATE": final_state,
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    calls = (tmp_path / "calls").read_text(encoding="utf-8").splitlines()
    assert calls[:5] == ["docker build", "docker run", "docker inspect", "sleep 1", "docker inspect"]
    assert calls[-1] == "docker rm"
    archive = tmp_path / "dev-runtime.tar.gz"
    if final_state == "running healthy":
        assert result.returncode == 0, result.stderr
        assert calls[5:-1] == ["docker port"] + ["curl --fail"] * 4 + ["docker save"]
        assert archive.is_file()
    else:
        assert result.returncode != 0
        assert calls[5:-1] == ["docker logs"]
        assert "startup diagnostic" in result.stderr
        assert not archive.exists()


@pytest.mark.parametrize("has_entry_script", [True, False])
def test_dev_runtime_replaces_packaged_foundry_only_with_a_valid_build(root, tmp_path, has_entry_script):
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    stage = next(
        step
        for step in jobs["dev-runtime"]["steps"]
        if step.get("name") == "Replace packaged Foundry with the tested build"
    )
    workspace = tmp_path / "workspace"
    runtime = tmp_path / "run"
    staged = runtime / "dev-foundry"
    packaged = workspace / "src/baloot_platform/service/static/foundry"
    (staged / "assets").mkdir(parents=True)
    (packaged / "assets").mkdir(parents=True)
    stale = packaged / "assets" / "previous.js"
    stale.write_text("previous", encoding="utf-8")
    entry = '<script type="module" src="/foundry-assets/assets/entry-fresh.js"></script>'
    (staged / "index.html").write_text(entry, encoding="utf-8")
    if has_entry_script:
        (staged / "assets" / "entry-fresh.js").write_text("fresh", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-I", "-c", stage["run"]],
        env={**os.environ, "RUNNER_TEMP": str(runtime), "GITHUB_WORKSPACE": str(workspace)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    if has_entry_script:
        assert result.returncode == 0, result.stderr
        assert sorted(p.name for p in (packaged / "assets").iterdir()) == ["entry-fresh.js"]
        assert (packaged / "index.html").read_text(encoding="utf-8") == entry
    else:
        assert result.returncode != 0
        assert "missing its entry script" in result.stderr
        assert stale.read_text(encoding="utf-8") == "previous"


def test_workflow_only_cancels_superseded_runs_of_the_same_pr(root):
    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())
    # A PR group has its PR number and a stable suffix. Push, dispatch and merge
    # group events include their unique run ID, protecting pending runs as well.
    assert workflow["concurrency"] == {
        "group": (
            "ci-${{ github.event_name }}-${{ github.event.pull_request.number || github.ref }}-"
            "${{ github.event_name != 'pull_request' && github.run_id || 'pr' }}"
        ),
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }


def test_main_fast_guard_runs_every_push_without_blocking_pr_slots(root):
    workflow = yaml.load((root / ".github/workflows/main-fast.yml").read_bytes(), Loader=yaml.BaseLoader)
    assert workflow["on"] == {"push": {"branches": ["main"]}}
    assert workflow["concurrency"] == {
        "group": "main-fast-guard",
        "cancel-in-progress": "true",
    }
    assert workflow["permissions"] == {"contents": "read"}
    jobs = workflow["jobs"]
    assert set(jobs) == {"main-python-integration", "main-foundry-build"}
    for job in jobs.values():
        assert not {"concurrency", "if", "needs", "continue-on-error"} & job.keys()
        assert all("if" not in step and "continue-on-error" not in step for step in job["steps"])
    smoke = next(
        step["run"] for step in jobs["main-python-integration"]["steps"]
        if step.get("name") == "Check packaged API and run fast integration"
    )
    assert "python -I -c" in smoke and "require_verified_configuration()" in smoke
    assert "python -m scripts.run_required_pytest" in smoke


def test_foundry_requires_checkout_and_installed_bundle_parity_before_browser_tests(root):
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    steps = {step.get("id"): step for step in jobs["foundry"]["steps"]}
    parity = steps["foundry-parity"]
    assert "foundry" in jobs["ci-gate"]["needs"]
    assert "steps.foundry-build.outcome == 'success'" in parity["if"]
    assert 'diff -qr --no-dereference -- "$fresh" "$committed"' in parity["run"]
    assert 'diff -qr --no-dereference -- "$fresh" "$installed"' in parity["run"]
    assert "steps.foundry-parity.outcome == 'success'" in steps["playwright-runtime"]["if"]
    assert "BALOOT_OPERATOR_E2E_FOUNDRY_DIR" not in steps["foundry-playwright"]["env"]


def test_foundry_retains_localization_repair_without_masking_drift(root):
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    steps = jobs["foundry"]["steps"]
    install = next(step for step in steps if step.get("id") == "foundry-install")
    check = next(step for step in steps if step.get("id") == "localization-usage")
    upload = steps[steps.index(check) + 1]

    assert steps.index(install) < steps.index(check)
    assert install["run"].startswith("npm ci ")
    assert check["working-directory"] == "."
    assert "steps.foundry-install.outcome == 'success'" in check["if"]
    assert 'test "$(git rev-parse HEAD)" = "$GITHUB_SHA"' in check["run"]
    assert "scripts/generate_localization_usage_manifest.py --check --repair-dir" in check["run"]
    assert 'if [[ "$status" == 3 ]]; then' in check["run"]
    assert 'exit "$status"' == check["run"].splitlines()[-1]
    assert not check.get("continue-on-error")
    assert upload["if"] == "${{ !cancelled() && steps.localization-usage.outputs.repair-staged == 'true' }}"
    assert upload["uses"].startswith("actions/upload-artifact@")
    assert upload["with"]["name"] == "localization-usage-candidate-${{ github.sha }}-${{ github.run_attempt }}"
    assert upload["with"]["if-no-files-found"] == "error"
    assert "foundry" in jobs["ci-gate"]["needs"]


def test_foundry_reuses_the_locked_browser_and_system_packages(root):
    job = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]["foundry"]
    assert job["timeout-minutes"] == 10
    steps = job["steps"]
    identity = next(step for step in steps if step.get("id") == "playwright-runtime")
    restore = next(step for step in steps if step.get("id") == "playwright-cache")
    install = next(step for step in steps if step.get("id") == "playwright-install")
    save = steps[steps.index(install) + 1]
    assert "require('./package-lock.json').packages['node_modules/playwright'].version" in identity["run"]
    assert "$RUNNER_ARCH-${ImageVersion:?}-playwright-chromium-v2-$version" in identity["run"]
    assert restore["with"] == save["with"] == {
        "key": "${{ steps.playwright-runtime.outputs.key }}",
        "path": (
            "${{ runner.temp }}/playwright-browsers\n"
            "${{ runner.temp }}/playwright-debs/*.deb\n"
            "${{ runner.temp }}/playwright-debs/inventory.json\n"
        ),
    }
    assert restore["uses"].startswith("actions/cache/restore@")
    assert save["uses"].startswith("actions/cache/save@")
    assert save["if"] == (
        "github.event_name == 'push' && github.ref == 'refs/heads/main' && "
        "steps.playwright-cache.outputs.cache-hit != 'true'"
    )
    offline, cold = install["run"].split("\nelse\n", 1)
    assert install["env"]["CACHE_HIT"] == "${{ steps.playwright-cache.outputs.cache-hit }}"
    assert 'inventory="$GITHUB_WORKSPACE/ci/playwright_archive_inventory.py"' in offline
    assert offline.index('python -I "$inventory" verify "$RUNNER_TEMP/playwright-debs"') < offline.index("apt-get ")
    assert 'packages=("$RUNNER_TEMP"/playwright-debs/*.deb)' in offline
    assert offline.count("apt-get ") == 1
    assert "sudo env DEBIAN_FRONTEND=noninteractive apt-get" in offline
    assert "--yes --no-download --no-remove --no-install-recommends" in offline
    assert '-o Dir::Cache::archives="$RUNNER_TEMP/playwright-debs" install "${packages[@]}"' in offline
    assert not any(option in offline for option in ("dpkg ", "--ignore-missing", "--fix-missing"))
    assert "playwright install" not in offline
    assert cold.index("playwright install --with-deps chromium") < cold.index(
        'python -I "$inventory" seal "$RUNNER_TEMP/playwright-debs"'
    ) < cold.index("\nfi\n")
    assert cold.index("\nfi\n") < cold.index(".chromium.launch()")


@pytest.mark.parametrize("case", ["absent", "truncated", "missing", "changed", "extra", "empty", "valid"])
def test_foundry_archive_inventory_requires_exact_names_and_bytes(root, tmp_path, case):
    script = root / "ci/playwright_archive_inventory.py"

    def run(action):
        return subprocess.run(
            [sys.executable, "-I", str(script), action, str(tmp_path)],
            capture_output=True, text=True, timeout=10,
        )

    standalone = tmp_path / "fonts-standalone_1_all.deb"
    if case not in {"absent", "empty"}:
        (tmp_path / "libasound2-data_1_all.deb").write_bytes(b"data archive")
        (tmp_path / "libasound2t64_1_amd64.deb").write_bytes(b"library archive")
        standalone.write_bytes(b"font archive")
    manifest = tmp_path / "inventory.json"
    if case != "absent":
        sealed = run("seal")
        assert sealed.returncode == 0, sealed.stderr
    if case == "truncated":
        manifest.write_bytes(b"{")
    elif case == "missing":
        standalone.unlink()
    elif case == "changed":
        standalone.write_bytes(b"FONT ARCHIVE")
    elif case == "extra":
        (tmp_path / "extra_1_all.deb").write_bytes(b"extra archive")
    elif case == "empty":
        assert manifest.read_bytes() == b"{}\n"

    verified = run("verify")
    if case in {"empty", "valid"}:
        assert verified.returncode == 0, verified.stderr
    else:
        assert verified.returncode == 1, verified.stderr
        assert "Playwright package cache inventory" in verified.stderr


@pytest.mark.parametrize("case", [
    "success", "failure", "not_started", "cancelled", "stale", "missing", "invalid", "no_checkout",
])
def test_media_render_records_and_requires_stage_diagnostics(root, tmp_path, case):
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    steps = jobs["media-render"]["steps"]
    finalize, upload = steps[-2:]
    assert finalize["if"] == upload["if"] == "always()"
    assert upload["with"]["if-no-files-found"] == "error"
    assert "${{ github.run_attempt }}" in upload["with"]["name"]
    assert finalize["env"] == {
        "SHARD": "${{ matrix.shard }}",
        "HOOK_OUTCOME": "${{ steps.hook-layout.outcome }}",
        "RENDER_OUTCOME": "${{ steps.render-shard.outcome }}",
        "TRANSITION_OUTCOME": "${{ steps.transition-layout.outcome }}",
    }
    assert {step.get("id") for step in steps} >= {"hook-layout", "render-shard", "transition-layout"}
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_CEILING_DIRECTORIES=str(tmp_path), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    head, tree = "a" * 40, None
    if case != "no_checkout":
        git = ["git", "-c", "user.name=CI fixture", "-c", "user.email=fixture@example.invalid",
               "-c", "commit.gpgsign=false"]
        for args in (["init", "-q"], ["commit", "--allow-empty", "-qm", "source"]):
            subprocess.run([*git, *args], cwd=checkout, env=env, check=True, timeout=10)
        head, tree = subprocess.check_output(
            [*git, "rev-parse", "HEAD", "HEAD^{tree}"], cwd=checkout, env=env, text=True, timeout=10,
        ).splitlines()
    output = tmp_path / "media-stage-logs"
    child = output / "shard"
    stage = "flagship.receipt.json"
    outcome = {"not_started": "skipped", "cancelled": "cancelled", "failure": "failure"}.get(case, "success")
    status = {"success": "passed", "failure": "failed", "cancelled": "cancelled", "skipped": "not_started"}[outcome]
    if case != "not_started":
        child.mkdir(parents=True)
        (output / "render-shard.log").touch()
        for stream in ("stdout", "stderr"):
            (child / f"flagship.{stream}.log").touch()
        value = {
            "schemaVersion": 1, "stage": "flagship", "sourceHead": head,
            "sourceTree": "0" * 40 if case == "stale" else tree,
            "status": "started" if case == "cancelled" else "launch_failed" if case == "failure" else "passed",
        }
        if case != "missing":
            (child / stage).write_text("{" if case == "invalid" else json.dumps(value), encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-I", "-c", finalize["run"]], cwd=checkout, capture_output=True, text=True, timeout=15,
        env={
            **env, "RUNNER_TEMP": str(tmp_path), "GITHUB_SHA": head, "GITHUB_RUN_ID": "123",
            "GITHUB_RUN_ATTEMPT": "2", "SHARD": "flagship", "HOOK_OUTCOME": "skipped",
            "RENDER_OUTCOME": outcome, "TRANSITION_OUTCOME": "",
        },
    )
    value = json.loads((output / "status.json").read_bytes())
    assert (value["sourceHead"], value["sourceTree"], value["runId"], value["runAttempt"]) == (head, tree, "123", "2")
    assert {stage: row["status"] for stage, row in value["stages"].items()} == {
        "hook-layout": "not_started", "render-shard": status, "transition-layout": "not_started",
    }
    if case in {"stale", "missing", "invalid", "no_checkout"}:
        assert result.returncode == 1
        assert value["validationErrors"]
        if case == "no_checkout":
            assert "render-shard: checkout commit or tree unavailable" in value["validationErrors"]
    else:
        assert result.returncode == 0, result.stderr
        assert not value["validationErrors"]
    if case in {"success", "failure", "cancelled"}:
        expected = "launch_failed" if case == "failure" else status
        assert value["childReceipts"] == {f"shard/{stage}": expected}


def test_remotion_image_parity_builds_and_checks_the_video_worker(root):
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    parity = jobs["remotion-image-parity"]
    assert parity["needs"] == "plan"
    assert parity["if"] == "needs.plan.outputs.video_worker == 'true'"
    assert jobs["plan"]["outputs"]["video_worker"] == "${{ steps.plan.outputs.video_worker }}"
    assert "remotion-image-parity" in jobs["media-render"]["needs"]
    checkout, restore, build, check_checkout, save = parity["steps"]
    assert checkout["with"]["persist-credentials"] is False
    assert restore["with"] == save["with"]
    assert all(path in restore["with"]["key"] for path in (
        "Dockerfile", "ci/Dockerfile.buildkit", ".dockerignore", "pyproject.toml",
        "requirements-docker.txt", "remotion/package*.json",
    ))
    assert "--target video-worker --load" in build["run"] and "--push" not in build["run"]
    assert build["env"]["MAIN_PUSH"] == "${{ github.event_name == 'push' && github.ref == 'refs/heads/main' }}"
    assert "elif [[ \"$MAIN_PUSH\" == 'true' ]]; then\n  cache_args+=(--cache-to " in build["run"]
    assert "sudo chown -R 10001" in check_checkout["run"]
    assert "docker run --rm --network none --read-only --workdir /checkout" in check_checkout["run"]
    assert "target=/checkout,readonly" in check_checkout["run"]
    assert "target=/receipts,readonly" in check_checkout["run"]
    assert 'test "$(id -u)" -eq 10001' in check_checkout["run"]
    assert 'PYTHONPATH="$PWD:$PWD/src" python3 -B -P - "$worker_inputs"' in check_checkout["run"]
    assert "--env PYTHONPATH=/checkout:/checkout/src" in check_checkout["run"]
    assert 'exec python -B -P - "$@"' in check_checkout["run"]
    assert "notice.main(source_head=head, source_tree=tree)" in check_checkout["run"]
    assert 'run_producer("wrong", source_tree, source_tree)' in check_checkout["run"]
    assert 'receipt["pythonConstraintsSha256"]' in check_checkout["run"]
    checkout_run = check_checkout["run"]
    assert "checkout_renderer = notice.STYLE.parents[1]" in checkout_run
    assert 'assert not (checkout_renderer / "node_modules").exists()' in checkout_run
    assert (
        'for asset in ("scripts/ffmpeg-runtime.json", "src/style.css", "src/playback-timing.mjs"):\n'
        "    assert (WORKER_RENDERER_ROOT / asset).read_bytes()"
        " == (checkout_renderer / asset).read_bytes(), asset"
    ) in checkout_run
    assert "import './scripts/ffmpeg-profile.mjs'; import './src/playback-timing.mjs';" in checkout_run
    assert "cwd=WORKER_RENDERER_ROOT, check=True" in checkout_run
    assert "safe.directory" not in checkout_run
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    assert re.fullmatch(r"FROM python:3\.13-slim@sha256:[0-9a-f]{64} AS python-base", dockerfile.splitlines()[0])
    assert jobs["python-wheelhouse"]["strategy"]["matrix"]["python"] == jobs["python-fast-run"]["strategy"]["matrix"]["python"]
    assert '"3.13"' in jobs["python-wheelhouse"]["strategy"]["matrix"]["python"]
    assert "sha256sum package-lock.json > .lock-sha256" in dockerfile
    assert "COPY --from=remotion-runtime /remotion/.lock-sha256 /opt/baloot-remotion/.lock-sha256" in dockerfile
    worker = dockerfile.split("FROM production-runtime AS video-worker\n", 1)[1].split("\nFROM ", 1)[0]
    assert "from scripts.remotion_image_parity import record_python_inventory; record_python_inventory()" in worker


def test_render_image_inputs_are_pinned(root):
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    stages = set()
    for instruction in (line for line in dockerfile.splitlines() if line.startswith("FROM ")):
        source, *alias = instruction.split()[1:]
        assert source in stages or re.fullmatch(r".+@sha256:[0-9a-f]{64}", source), source
        if alias:
            stages.add(alias[-1])
    buildkit = (root / "ci/Dockerfile.buildkit").read_text(encoding="utf-8").strip()
    assert re.fullmatch(r"FROM moby/buildkit:[^@\s]+@sha256:[0-9a-f]{64}", buildkit)
    assert "PIP_CONSTRAINT=/opt/baloot-build/requirements-docker.txt" in dockerfile
    pins = (root / "requirements-docker.txt").read_text(encoding="utf-8").splitlines()
    requirements = [line for line in pins if line and not line.startswith("#")]
    assert requirements and all(re.fullmatch(r"[\w.-]+==[\w.+!-]+", line) for line in requirements)
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    pinned_project_dependencies = {
        requirement.casefold()
        for requirement in project["dependencies"]
        if re.fullmatch(r"[\w.-]+==[\w.+!-]+", requirement)
    }
    assert pinned_project_dependencies <= {requirement.casefold() for requirement in requirements}


def test_docker_constraint_job_resolves_the_shared_target(root):
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    check = jobs["docker-constraints"]
    assert check["needs"] == ["plan", "commit-screen"]
    assert check["if"] == (
        "${{ !cancelled() && needs.plan.result == 'success' && needs.plan.outputs.docker_constraints == 'true' }}"
    )
    assert jobs["plan"]["outputs"]["docker_constraints"] == "${{ steps.plan.outputs.docker_constraints }}"
    assert check["steps"][-1]["run"] == "docker build --progress=plain --target docker-constraints ."
    assert "docker-constraints" not in jobs["media-inputs"]["needs"]


def test_oidc_postgres_proof_uses_hosted_database_before_the_shard(root):
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    shard = jobs["python-fast-run"]
    steps = {step.get("name"): step for step in shard["steps"]}
    proof = steps["Verify OIDC migration on PostgreSQL"]
    assert shard["services"]["postgres"]["image"].endswith("'postgres:17-alpine' || '' }}")
    assert "job.services.postgres.ports[5432]" in proof["env"]["BALOOT_TEST_OIDC_POSTGRES_DSN"]
    assert re.fullmatch(r"[0-9a-f]{40}", proof["env"]["BALOOT_TEST_OIDC_LEGACY_REF"])
    assert re.fullmatch(r"[0-9a-f]{40}", proof["env"]["BALOOT_TEST_OIDC_PRE_REGISTRY_REF"])
    assert re.fullmatch(r"[0-9a-f]{40}", proof["env"]["BALOOT_TEST_OIDC_PRE_CORRECTION_REF"])
    assert "python -m scripts.run_required_pytest" in proof["run"]
    assert "tests/oidc_postgres_integration.py::test_oidc_issuer_transition_on_postgres" in proof["run"]
    replay = "tests/oidc_postgres_integration.py::test_oidc_migration_replay_is_atomic_and_preserves_data"
    selections = shlex.split(proof["run"])
    assert replay not in selections
    assert all(
        f"{replay}[{history}]" in selections
        for history in ("current-main", "pre-receipt", "original-receipts", "corrected-pre-receipt")
    )
    assert "tests/oidc_postgres_integration.py::test_sqlite_oidc_rollback_keeps_configuration_and_registry_in_separate_custody" in selections
    assert "tests/oidc_postgres_integration.py::test_sqlite_oidc_storage_survives_release_roundtrip" in proof["run"]
    assert "tests/oidc_postgres_integration.py::test_sqlite_oidc_recovers_across_super_journal_commit" in proof["run"]
    assert "!cancelled()" in proof["if"]
    assert shard["steps"].index(proof) < shard["steps"].index(steps["Run isolated Python shard"])
    assert "python-fast-run" in jobs["ci-gate"]["needs"]


def test_address_sanitizer_requires_both_verifier_nodes_against_its_build(root):
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    sanitizer = jobs["native-sanitizers"]
    assert "native-sanitizers" in jobs["ci-gate"]["needs"]
    build, verify = sanitizer["steps"][-2:]
    assert 'cmake --build "$SANITIZER_BUILD_DIR"' in build["run"]
    assert verify["if"] == "matrix.sanitizer == 'address'"
    assert "continue-on-error" not in verify
    assert 'BALOOT_ASAN_BUILD_DIR="$SANITIZER_BUILD_DIR" python -m scripts.run_required_pytest' in verify["run"]
    nodes = [
        "test_generated_asan_ctest_invokes_sanitized_binary_without_preload",
        "test_configured_sanitized_binary_passes_without_preload",
    ]
    assert re.findall(r"tests/\S+\.py::\w+", verify["run"]) == [
        f"tests/asan_verifier_integration.py::{node}" for node in nodes
    ]
    ordinary = (root / "tests/test_v20_asan_verifier_portability.py").read_text(encoding="utf-8")
    ordinary_nodes = {
        item.name for item in ast.parse(ordinary).body
        if isinstance(item, ast.FunctionDef) and item.name.startswith("test_")
    }
    assert ordinary_nodes >= {
        "test_asan_runtime_is_linked_once_without_ld_preload",
        "test_bounded_sanitizer_runner_caps_repeated_output",
        "test_preflight_lane_timeout_is_bounded_and_configurable",
    }
    assert all(node not in ordinary_nodes for node in nodes)


def test_configured_asan_build_rejects_missing_artifacts(tmp_path, monkeypatch):
    monkeypatch.setenv("BALOOT_ASAN_BUILD_DIR", str(tmp_path))
    for filename in ("CTestTestfile.cmake", "baloot_native_tests"):
        with pytest.raises(pytest.fail.Exception, match="configured ASan build is missing"):
            asan_verifier_integration._asan_artifact(filename, "normal release verifier skip")
        path = tmp_path / filename
        path.touch()
        assert asan_verifier_integration._asan_artifact(filename, "normal release verifier skip") == path


def test_windows_job_requires_all_platform_nodes_and_the_capped_launcher(root, monkeypatch):
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    windows = jobs["python-windows"]
    assert windows["runs-on"] == "windows-latest"
    assert windows["if"] == "needs.plan.outputs.full == 'true'"
    assert "python-windows" in jobs["ci-gate"]["needs"] and "python-windows" in ci_scope.FULL
    assert "python-windows" in jobs["python-backend-run"]["needs"]
    configure, verify, capped = windows["steps"][-3:]
    assert configure["run"] == "Copy-Item -LiteralPath ci/windows-ci-local-cpu.json -Destination configs/runtime/local_cpu.json"
    assert json.loads((root / "ci/windows-ci-local-cpu.json").read_bytes()) == {"schemaVersion": 1, "cpuPercent": 25}
    assert verify["run"] == "python -m scripts.run_required_pytest --platform windows"
    assert "./scripts/run_local_capped.ps1" in capped["run"]
    assert "'scripts.run_required_pytest', '--platform', 'capped-windows'" in capped["run"]
    assert capped["if"] == f"!cancelled() && steps.{configure['id']}.outcome == 'success'"
    assert all("continue-on-error" not in step for step in (configure, verify, capped))
    selections = run_isolated_pytest.windows_selectors(root)
    assert selections["capped-windows"] == {
        "tests/test_local_cpu_launcher.py::test_current_capped_process_has_verified_inherited_limits",
    }
    nodes = set.union(*selections.values())
    assert len(nodes) >= 10
    paths = {node.split("::")[0] for node in nodes}
    platform_tests = set().union(*(run_isolated_pytest.lane_deselections(root, path, "posix") for path in paths))
    assert nodes == platform_tests
    for path in paths:
        monkeypatch.setattr(ci_scope, "changed_paths", lambda *_, path=path: {path})
        assert ci_scope.current_plan("pull_request")["full"]


def test_new_windows_parameter_cases_run_in_the_required_job_and_force_full_pr_ci(tmp_path, monkeypatch):
    file = "tests/test_fresh_platform.py"
    node = f"{file}::test_platform"
    (tmp_path / "tests").mkdir()
    (tmp_path / file).write_text(
        "import pytest\n@pytest.mark.requires_windows\n"
        "@pytest.mark.parametrize('value', [1, 2])\ndef test_platform(value): pass\n",
        encoding="utf-8",
    )
    (tmp_path / "tests/test_capped.py").write_text(
        "import pytest\n@pytest.mark.requires_capped_windows\ndef test_capped(): pass\n", encoding="utf-8",
    )
    assert run_isolated_pytest.lane_deselections(tmp_path, file, "posix") == {node}
    run_isolated_pytest.validate_test_routing(tmp_path)
    monkeypatch.setattr(ci_scope, "ROOT", tmp_path)
    monkeypatch.setattr(run_isolated_pytest, "ROOT", tmp_path)
    monkeypatch.setattr(ci_scope, "has_repository_reference", lambda *args: False)
    (tmp_path / ci_scope.HISTORY).parent.mkdir()
    (tmp_path / ci_scope.HISTORY).write_text(json.dumps({"shardSeconds": {file: 1}, "seconds": {}}), encoding="utf-8")
    (tmp_path / flaky_quarantine.POLICY).parent.mkdir()
    (tmp_path / flaky_quarantine.POLICY).write_text('{"schemaVersion":1,"tests":[]}', encoding="utf-8")
    assert ci_scope.scoped_plan({file}) is None

    selected = [f"{node}[1]", f"{node}[2]"]
    commands = []
    monkeypatch.setattr(run_required_pytest, "ROOT", tmp_path)
    monkeypatch.setattr(run_required_pytest.sys, "argv", ["run_required_pytest", "--platform", "windows"])

    def run(command, *, env, check):
        collecting = "--collect-only" in command
        commands.append(collecting)
        assert command[-(1 if collecting else 2):] == ([node] if collecting else selected)
        Path(env["BALOOT_CI_NODE_RECEIPT"]).write_text(json.dumps({
            "exitstatus": 0, "deselected": [], "collectionIssues": [], "collected": selected,
            "reports": {} if collecting else {
                case: [{"phase": phase, "outcome": "passed", "xfail": False}
                       for phase in ("setup", "call", "teardown")] for case in selected
            },
        }), encoding="utf-8")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(run_required_pytest.subprocess, "run", run)
    assert run_required_pytest.main() == 0
    assert commands == [True, False]

    nested = tmp_path / "tests/nested/test_unassigned.py"
    nested.parent.mkdir()
    nested.write_text("def test_unassigned(): pass\n", encoding="utf-8")
    with pytest.raises(ValueError, match="pytest files have no required job"):
        run_isolated_pytest.validate_test_routing(tmp_path)


@pytest.mark.parametrize("outcome", ["passed", "skipped", "quarantined"])
def test_required_pytest_uses_exact_nodes_and_rejects_skips(monkeypatch, outcome):
    node = "tests/test_sample.py::test_example"
    monkeypatch.setattr(run_required_pytest.sys, "argv", ["run_required_pytest", node])
    monkeypatch.setattr(run_heavy_pytest, "quarantined_call", lambda _, event: event["outcome"] == "quarantined")

    def run(command, *, env, check):
        assert command[-1] == node and check is False
        assert command[command.index("-p") + 1] == "scripts.run_heavy_pytest"
        receipt = Path(env["BALOOT_CI_NODE_RECEIPT"])
        receipt.write_text(json.dumps({
            "exitstatus": 0, "deselected": [], "collectionIssues": [], "collected": [node],
            "reports": {node: [{"phase": phase, "outcome": outcome if phase == "call" else "passed", "xfail": False}
                               for phase in ("setup", "call", "teardown")]},
        }), encoding="utf-8")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(run_required_pytest.subprocess, "run", run)
    if outcome == "passed":
        assert run_required_pytest.main() == 0
    else:
        with pytest.raises(ValueError, match="without skipping"):
            run_required_pytest.main()


def test_viewer_seat_proof_dispatch_and_nightly_use_the_same_pinned_cohort(root):
    import hashlib

    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())
    option = workflow[True]["workflow_dispatch"]["inputs"]["viewer-seat-proof"]
    assert option["type"] == "boolean" and option["default"] is False
    jobs = workflow["jobs"]
    assert jobs["preflight"]["if"] == "${{ !inputs.viewer-seat-proof && " + NO_QA_JOURNEY + " }}"
    workflow_call = {"uses": "./.github/workflows/viewer-seat-proof.yml"}
    assert jobs["viewer-seat-proof"] == {
        **workflow_call,
        "if": "${{ github.event_name == 'workflow_dispatch' && inputs.viewer-seat-proof && " + NO_QA_JOURNEY + " }}",
    }
    assert {name for name, job in jobs.items() if "needs" not in job} == {
        "plan", "preflight", "commit-screen", "dependency-review", "viewer-seat-proof", "qa-journey",
    }
    nightly = yaml.safe_load((root / ".github/workflows/nightly-candidates.yml").read_bytes())
    assert nightly["jobs"]["viewer-seat-proof"] == workflow_call
    shared = yaml.safe_load((root / workflow_call["uses"]).read_bytes())
    assert shared[True] == {
        "workflow_call": None,
        "workflow_dispatch": {
            "inputs": {"public-fixture": {
                "description": "Reviewed public fixture",
                "type": "choice",
                "required": True,
                "options": ["research-r8-single-winner"],
            }},
        },
    }
    assert shared["permissions"] == {"contents": "read"}
    assert set(shared["jobs"]) == {"proof"}
    proof = shared["jobs"]["proof"]
    assert not {"if", "needs", "permissions", "continue-on-error"} & proof.keys()
    assert proof["runs-on"] == "ubuntu-24.04" and proof["timeout-minutes"] == 15
    assert proof["strategy"]["fail-fast"] is False
    assert set(proof["strategy"]["matrix"]) == {"include"}
    selector = proof["strategy"]["matrix"]["include"]
    matrix = re.fullmatch(
        r"\$\{\{ fromJSON\(inputs\.public-fixture == 'research-r8-single-winner' &&\s+'([^']+)'"
        r"\s+\|\|\s+'([^']+)'\) \}\}", selector, re.DOTALL,
    )
    assert matrix
    direct, cohort = map(json.loads, matrix.groups())
    assert direct == [{
        "clip": "r8-261218178-25",
        "fixture": REVIEW_R8_FIXTURE,
        "sha256": "77777c29c3455c998d0c980578f70cc1d3a2a391e017c6c637e3a69e3b286907",
    }]
    assert len(cohort) == 3
    assert {row["clip"] for row in cohort} == {"16-05", "19-03", "18-03"}
    for row in cohort:
        assert row["fixture"] == f"examples/research-scenario-v4-single-winner-202611{row['clip']}.json"
    for row in direct + cohort:
        assert hashlib.sha256((root / row["fixture"]).read_bytes()).hexdigest() == row["sha256"]
    guard, checkout = proof["steps"][:2]
    assert guard["shell"] == "bash"
    assert guard["env"] == {"PUBLIC_FIXTURE": "${{ inputs.public-fixture }}"}
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"] == {"persist-credentials": False}
    for step in proof["steps"]:
        if "uses" in step:
            assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", step["uses"])
        assert "continue-on-error" not in step
    run, upload = proof["steps"][-2:]
    assert "python -P scripts/viewer_seat_proof.py" in run["run"]
    assert run["env"]["FIXTURE"] == "${{ matrix.fixture }}"
    assert '--fixture "$FIXTURE"' in run["run"]
    assert run["env"]["FIXTURE_SHA256"] == "${{ matrix.sha256 }}"
    assert '--fixture-sha256 "$FIXTURE_SHA256"' in run["run"]
    assert upload["if"] == "${{ !cancelled() && steps.proof.outcome != 'skipped' }}"
    assert upload["with"] == {
        "name": "viewer-seat-${{ matrix.clip }}",
        "path": "viewer-seat-${{ matrix.clip }}.json",
        "if-no-files-found": "error",
        "retention-days": 30,
    }


@pytest.mark.parametrize(
    ("workflow", "choice", "event", "ref", "protected", "expected"),
    [
        ("viewer-seat-proof", "research-r8-single-winner", "workflow_dispatch", "main", "true", 0),
        ("viewer-seat-proof", "research-r8-single-winner", "workflow_dispatch", "MAIN", "true", 1),
        ("viewer-seat-proof", "research-r8-single-winner", "workflow_dispatch", "main", "false", 1),
        ("viewer-seat-proof", "", "workflow_dispatch", "main", "true", 1),
        ("viewer-seat-proof", "unapproved", "workflow_dispatch", "main", "true", 1),
        ("viewer-seat-proof", "research-r8-single-winner", "push", "main", "true", 1),
        ("ci", "", "workflow_dispatch", "candidate", "false", 0),
        ("nightly-candidates", "", "schedule", "main", "true", 0),
    ],
)
def test_direct_viewer_seat_fixture_requires_exact_protected_main(
    root, workflow, choice, event, ref, protected, expected,
):
    shared = yaml.safe_load((root / ".github/workflows/viewer-seat-proof.yml").read_bytes())
    guard = shared["jobs"]["proof"]["steps"][0]["run"]
    repository = "example/project"
    source_ref = f"refs/heads/{ref}"
    result = subprocess.run(
        ["bash", "-c", guard],
        env={
            **os.environ,
            "PUBLIC_FIXTURE": choice,
            "GITHUB_REPOSITORY": repository,
            "GITHUB_WORKFLOW_REF": f"{repository}/.github/workflows/{workflow}.yml@{source_ref}",
            "GITHUB_EVENT_NAME": event,
            "GITHUB_REF": source_ref,
            "GITHUB_REF_PROTECTED": protected,
        },
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == expected
    if expected:
        assert "dispatch this workflow on protected main" in result.stderr


def test_nightly_candidates_serializes_runs_and_retains_failure_evidence(root):
    workflow = yaml.safe_load((root / ".github/workflows/nightly-candidates.yml").read_bytes())
    assert workflow[True] == {"schedule": [{"cron": "17 0 * * *"}], "workflow_dispatch": None}
    assert workflow["concurrency"] == {"group": "nightly-candidates", "queue": "max"}
    assert workflow["permissions"] == {"contents": "read"}
    job = workflow["jobs"]["nightly-candidates"]
    seal = workflow["jobs"]["seal-pool"]
    assert job["strategy"]["matrix"] == {"shard": [0, 1, 2, 3]}
    assert seal["needs"] == "nightly-candidates"
    assert seal["runs-on"] == "ubuntu-24.04"
    assert seal["steps"][-1]["with"]["retention-days"] == 3
    assert "sha256sum --check --strict SHA256SUMS.txt" in seal["steps"][-2]["run"]
    assert "secrets." not in json.dumps(workflow["jobs"])
    assert job["runs-on"] == "ubuntu-24.04" and job["timeout-minutes"] == 25
    assert "permissions" not in job
    for step in job["steps"]:
        if "uses" in step:
            assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", step["uses"])
    assert job["steps"][1]["with"]["persist-credentials"] is False
    qualify, finalize, upload = job["steps"][-3:]
    assert sum(step["timeout-minutes"] for step in job["steps"][:-3] + [finalize, upload]) < job["timeout-minutes"]
    assert qualify["id"] == "qualify"
    assert '--source "$GITHUB_SHA"' in qualify["run"]
    assert 'timeout --kill-after=10s' in qualify["run"]
    assert "BALOOT_NIGHTLY_JOB_DEADLINE" in job["steps"][0]["run"]
    assert "BALOOT_NIGHTLY_JOB_DEADLINE" in qualify["run"]
    assert 'candidate-index.json' in finalize["run"]
    assert finalize["if"] == upload["if"] == "${{ !cancelled() }}"
    assert upload["with"]["path"] == "${{ runner.temp }}/nightly-candidates/"
    assert upload["with"]["if-no-files-found"] == "error"


def test_full_ci_installs_pinned_ffmpeg_once_per_consumer(root):
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    consumers = {
        "media-inputs", "media-render", "media-release-smoke",
        "python-fast-run", "python-backend-run", "python-heavy", "python-affected",
    }
    media_steps = jobs["media-render"]["steps"]
    download = next(step for step in media_steps if step.get("name") == "Download verified FFmpeg packages")
    install = next(step for step in media_steps if step.get("name") == "Install pinned FFmpeg")
    for name, job in jobs.items():
        steps = job.get("steps", [])
        expected = int(name in consumers)
        assert sum(step is download for step in steps) == expected, name
        assert sum(step is install for step in steps) == expected, name
        if expected:
            assert steps.index(download) < steps.index(install), name
            assert all("apt-get update" not in step.get("run", "") for step in steps), name
    assert "sha256sum --check --strict" in install["run"]
    assert "dpkg --skip-same-version --install" in install["run"]
    assert "ffmpeg-packages" in jobs["media-inputs"]["needs"]
    assert jobs["media-render"]["timeout-minutes"] == 25


def test_foundry_audit_base_stylesheet_is_staged_before_playwright(root):
    steps = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]["foundry"]["steps"]
    stage = next(step for step in steps if step.get("id") == "foundry-audit-base-css")
    playwright = next(step for step in steps if step.get("id") == "foundry-playwright")
    ready = "!cancelled() && steps.playwright-install.outcome == 'success'"
    assert stage["if"] == "${{ " + ready + " && github.event_name == 'pull_request' }}"
    assert " ".join(playwright["if"].split()) == (
        "${{ " + ready + " && "
        "(github.event_name != 'pull_request' || steps.foundry-audit-base-css.outcome == 'success') }}"
    )
    assert steps.index(stage) < steps.index(playwright)


def test_main_ci_retains_synthetic_visual_evidence(root):
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    main_push = "github.event_name == 'push' && github.ref == 'refs/heads/main'"
    foundry_steps = jobs["foundry"]["steps"]
    playwright = next(step for step in foundry_steps if step.get("id") == "foundry-playwright")
    output_dir = playwright["env"]["BALOOT_OPERATOR_E2E_OUTPUT_DIR"]
    output_ref = output_dir.removeprefix("${{ ").removesuffix(" }}")
    foundry = next(step for step in foundry_steps if step.get("name") == "Upload Foundry test receipts")
    assert foundry["if"] == "${{ !cancelled() }}"
    assert foundry["with"]["path"].splitlines()[-1] == (
        "${{ " + main_push + " && job.status == 'success' && "
        f"format('{{0}}/**/*.png', {output_ref}) || '' " + "}}"
    )
    media_steps = jobs["media-render"]["steps"]
    hook = next(step for step in media_steps if step.get("name") == "Check synthetic hook layouts")
    assert hook["if"] == "matrix.shard == 'decision'"
    assert hook["env"]["HOOK_FRAMES_DIR"] == "${{ runner.temp }}/notice-on-hook-frames"
    assert hook["run"].rstrip().endswith(' "$HOOK_FRAMES_DIR"')
    assert 'exec >"$RUNNER_TEMP/media-stage-logs/hook-layout.log" 2>&1' in hook["run"]
    shard = next(step for step in media_steps if step.get("name") == "Upload shard media")
    assert shard["with"]["path"].splitlines() == [
        "${{ runner.temp }}/media-shard.tar",
        "${{ matrix.shard == 'decision' && " + main_push + " && "
        "format('{0}/notice-on-hook-frames/*.png', runner.temp) || '' }}",
    ]


def full_gate_results(event):
    plan = {key: json.dumps(value) for key, value in ci_scope.current_plan().items()}
    results = {job: {"result": "success"} for job in ci_scope.FULL | ci_scope.SCOPED.keys()
               | {"plan", "preflight", "commit-screen", "dependency-review", "python-affected", "python-version-smoke"}}
    results["plan"]["outputs"] = plan
    results["dependency-review"]["result"] = ("success" if event == "pull_request" else "skipped")
    results["python-affected"]["result"] = "skipped"
    results["python-version-smoke"]["result"] = results["dependency-review"]["result"]
    results["commit-screen"]["result"] = "skipped" if event in ("workflow_dispatch", "schedule") else "success"
    return results


@pytest.mark.parametrize("event", ["pull_request", "push", "workflow_dispatch", "merge_group", "schedule"])
def test_gate_rejects_unproven_full_producers(event):
    results = full_gate_results(event)
    plan = results["plan"]["outputs"]
    ci_scope.validate_results(event, results)
    with pytest.raises(ValueError, match="its outputs are unavailable"):
        ci_scope.validate_results(event, {**results, "plan": {"result": "success"}})
    with pytest.raises(ValueError, match="CI producers differ from the plan"):
        ci_scope.validate_results(event, {**results, "extra-job": {"result": "success"}})
    for job in results:
        old = results[job]["result"]
        for bad in {"failure", "cancelled", "skipped", "success", ""} - {old}:
            results[job]["result"] = bad
            with pytest.raises(ValueError):
                ci_scope.validate_results(event, results)
        results[job]["result"] = old
    blocked_backend = {**results, "foundry": {"result": "failure"},
                       "python-backend-run": {"result": "skipped"}, "python-coverage": {"result": "skipped"}}
    with pytest.raises(ValueError, match="CI producers differ from the plan"):
        ci_scope.validate_results(event, blocked_backend)
    for key in ("full", *ci_scope.SCOPED.values()):
        plan[key] = "false"
        with pytest.raises(ValueError):
            ci_scope.validate_results(event, results)
        plan[key] = "true"
    plan["docker_constraints"] = "false"
    results["docker-constraints"]["result"] = "skipped"
    if event == "pull_request":
        ci_scope.validate_results(event, results)
    else:
        with pytest.raises(ValueError, match="full CI plan must select all full producers"):
            ci_scope.validate_results(event, results)
    plan["docker_constraints"] = "true"
    results["docker-constraints"]["result"] = "success"
    results.pop("python-heavy")
    with pytest.raises(ValueError):
        ci_scope.validate_results(event, results)


@pytest.mark.parametrize("coverage_result", ["success", "failure", "skipped", None])
def test_nightly_rollup_retains_exact_source_and_available_producer_results(tmp_path, monkeypatch, coverage_result):
    head, tree = "a" * 40, "b" * 40
    results = full_gate_results("schedule")
    if coverage_result is None:
        del results["python-coverage"]
    else:
        results["python-coverage"]["result"] = coverage_result
    for key, value in {
        "GITHUB_EVENT_NAME": "schedule",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_SHA": head,
        "GITHUB_RUN_ID": "123",
        "GITHUB_RUN_ATTEMPT": "1",
        "RUNNER_TEMP": str(tmp_path),
        "CI_RESULTS": json.dumps(results),
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(ci_scope.sys, "argv", ["ci_scope.py", "gate"])
    monkeypatch.setattr(ci_scope, "git", lambda _, ref: {"HEAD": head, "HEAD^{tree}": tree}[ref].encode("ascii"))
    if coverage_result == "success":
        ci_scope.main()
    else:
        with pytest.raises(ValueError, match="CI producers differ from the plan"):
            ci_scope.main()
    receipt = json.loads((tmp_path / "nightly-full-result.json").read_bytes())
    assert receipt == {
        "event": "schedule", "ref": "refs/heads/main", "runId": "123", "runAttempt": "1",
        "eventHead": head, "head": head, "tree": tree, "profile": "full",
        "result": "success" if coverage_result == "success" else "failure",
        "producers": {name: job["result"] for name, job in results.items()},
    }


@pytest.mark.parametrize(("paths", "producers"), [
    ({f"docs/{__name__}.md"}, set()),
    ({ci_scope.FOUNDRY + "main.tsx"}, {"foundry", "remotion-image-parity", "python-affected", *ci_scope.TEST_SETUP}),
    ({"sdk/go/client.go"}, {"sdks", "python-affected", *ci_scope.TEST_SETUP}),
    ({"sdk/go/go.mod"}, {"sdks", "python-affected", *ci_scope.TEST_SETUP}),
    ({"sdk/go/go.sum"}, {"sdks", "python-affected", *ci_scope.TEST_SETUP}),
    ({"sdk/typescript/tsconfig.json"}, {"sdks", "python-affected", *ci_scope.TEST_SETUP}),
    ({f"docs/{__name__}.md", ci_scope.FOUNDRY + "main.tsx", "sdk/typescript/src/client.ts"},
     {"foundry", "sdks", "remotion-image-parity", "python-affected", *ci_scope.TEST_SETUP}),
])
def test_gate_requires_exact_scoped_producers(root, paths, producers):
    selection = ci_scope.scoped_plan(paths)
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    required = producers | {"plan", "preflight", "commit-screen", "dependency-review"}
    if "python-affected" in producers:
        required.add("python-version-smoke")
    results = {job: {"result": "success" if job in required else "skipped"} for job in jobs["ci-gate"]["needs"]}
    results["plan"]["outputs"] = {key: json.dumps(value) for key, value in selection.items()}
    ci_scope.validate_results("pull_request", results)
    assert sum(len(jobs[job].get("strategy", {}).get("matrix", {}).get("python", [None]))
               for job in required | {"ci-gate"}) <= 20
    for job, details in results.items():
        status = details["result"]
        for bad in {"cancelled", "failure", "skipped", "success"} - {status}:
            details["result"] = bad
            with pytest.raises(ValueError):
                ci_scope.validate_results("pull_request", results)
        details["result"] = status
    for event in ("push", "merge_group"):
        with pytest.raises(ValueError, match="full CI plan is required"):
            ci_scope.validate_results(event, results)


@pytest.mark.parametrize("path", [
    "ci/TIMINGS.md",
    "sdk/typescript/package.json", ci_scope.FOUNDRY + "../package-lock.json",
    "tests/conftest.py", "tests/test_ci_hosted_contract.py", "tests/test_core.py",
    "tests/test_research_ortools_unified_executor.py", "tests/test_unmeasured.py",
    "docs/architecture/authority-map.json", "src/baloot_platform/core/rules.py",
    "scripts/remotion_image_parity.py", "tests/test_remotion_image_parity.py", "tests/test_v8_identity_sakka.py",
    "src/baloot_platform/video/remotion/package.json", "src/baloot_platform/video/remotion/package-lock.json",
    "LICENSE", "THIRD-PARTY-NOTICES", "native/CMakeLists.txt", "configs/runtime/docker_v1.yaml",
    "schemas/version.schema.json", "generated/openapi.json", "proto/baloot.proto", "migrations/001_initial.sql",
    "assets/fonts/manifest.json", "release/saudi-baloot-official-source-verification-20260831-v2.json",
])
def test_unknown_shared_and_ci_paths_force_the_full_profile(monkeypatch, path):
    monkeypatch.setattr(ci_scope, "changed_paths", lambda *_: {"README.md", path})
    assert ci_scope.current_plan("pull_request") == ci_scope.current_plan() | {"docker_constraints": False}


@pytest.mark.parametrize("path", [
    "Dockerfile", ".dockerignore", "Dockerfile.dockerignore", "pyproject.toml", "requirements-docker.txt",
    ".github/workflows/ci.yml", "scripts/ci_scope.py",
])
def test_docker_constraint_inputs_select_the_resolver(monkeypatch, path):
    monkeypatch.setattr(ci_scope, "changed_paths", lambda *_: {path})
    assert ci_scope.current_plan("pull_request") == ci_scope.current_plan()


def test_plan_falls_back_for_documentation_anchor(root, monkeypatch):
    profile = yaml.safe_load((root / "configs/adjudication/research_events_v1.yaml").read_bytes())
    path = profile["events"]["out_of_turn"]["documentation"].split("#")[0]
    monkeypatch.setattr(ci_scope, "changed_paths", lambda *_: {path})
    assert ci_scope.current_plan("pull_request") == ci_scope.current_plan() | {"docker_constraints": False}


def test_plan_falls_back_for_cross_test_path(root, monkeypatch):
    acceptance = (root / "tests/test_research_ortools_authority_acceptance.py").read_bytes()
    match = re.search(rb'"(tests/[^"]+\.py)::test_preference_miss_does_not_reject', acceptance)
    assert match
    monkeypatch.setattr(ci_scope, "changed_paths", lambda *_: {match[1].decode()})
    assert ci_scope.current_plan("pull_request") == ci_scope.current_plan() | {"docker_constraints": False}


@pytest.mark.parametrize(("path", "consumer", "reference"), [
    ("docs/example.md", "tests/nested/guide.json", '["docs/example.md#anchor"]'),
    ("docs/example.md", "tests/test_reader.py", 'root / "docs" / "example.md"'),
    ("tests/test_mcp_builtin.py", "src/owner.py", '"tests/test_mcp_builtin.py::test_mcp_stdio_process"'),
])
def test_repository_reference_forces_full(path, consumer, reference, tmp_path, monkeypatch):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, timeout=10)
    target = tmp_path / consumer
    target.parent.mkdir(parents=True)
    target.write_text(reference, encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "--", consumer], check=True, timeout=10)
    monkeypatch.setattr(ci_scope, "ROOT", tmp_path)
    monkeypatch.setattr(ci_scope, "changed_paths", lambda *_: {path})
    assert ci_scope.current_plan("pull_request") == ci_scope.current_plan() | {"docker_constraints": False}


def test_reference_scan_error_forces_full(monkeypatch):
    def fail(*args):
        raise subprocess.CalledProcessError(128, args)

    monkeypatch.setattr(ci_scope, "git", fail)
    monkeypatch.setattr(ci_scope, "changed_paths", lambda *_: {"docs/unavailable.md"})
    assert ci_scope.current_plan("pull_request") == ci_scope.current_plan()


def test_plan_runs_selected_tests_on_all_python_versions(root):
    selection = ci_scope.scoped_plan({ci_scope.FOUNDRY + "main.tsx"})
    assert selection and not selection["full"] and selection["tests"]
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    affected = jobs["python-affected"]
    strategy = affected.get("strategy", {})
    assert strategy.get("matrix", {}).get("python") == list(ci_scope.VERSIONS)
    assert strategy["fail-fast"] is False
    assert affected["if"] == "needs.plan.outputs.tests != '[]'"
    assert affected["steps"][2]["with"]["python-version"] == "${{ matrix.python }}"
    assert any(step.get("env", {}).get("AFFECTED_TESTS") == "${{ needs.plan.outputs.tests }}"
               for step in affected["steps"])
    assert "python-affected" in jobs["ci-gate"]["needs"]


@pytest.mark.parametrize("phase", ["setup", "call", "teardown"])
def test_file_receipts_reject_unexpected_skip_xfail_and_xpass(phase):
    from scripts import run_isolated_pytest as isolated

    node = "tests/test_sample.py::test_case"
    phases = ["setup", "teardown"] if phase == "setup" else ["setup", "call", "teardown"]
    events = [{"phase": when, "outcome": "passed", "xfail": False} for when in phases]
    event = next(row for row in events if row["phase"] == phase)
    receipt = {"exitstatus": 0, "deselected": [], "collectionIssues": [], "collected": [node],
               "reports": {node: events}}
    event.update(outcome="skipped", skipReason="unexpected dependency failure")
    with pytest.raises(ValueError, match=f"unexpected pytest skip in {phase}"):
        isolated.validate_execution(receipt)
    event["xfail"] = True
    for outcome in ("skipped", "passed"):
        event["outcome"] = outcome
        if phase == "setup" and outcome == "passed":
            events.insert(1, {"phase": "call", "outcome": "passed", "xfail": False})
        with pytest.raises(ValueError, match="unexpected pytest xfail/xpass"):
            isolated.validate_execution(receipt)
    receipt["collectionIssues"] = [{"nodeid": "tests/test_sample.py", "outcome": "skipped"}]
    with pytest.raises(ValueError, match="skipped/failed collection"):
        isolated.validate_execution(receipt)


@pytest.mark.parametrize("stray", ["expected-pytest-skips.txt", "expected-archive-windows-pytest-skips.txt",
                                  "known-failures.json", "other-quarantine.yaml"])
def test_preflight_refuses_an_additional_ci_failure_list(root, tmp_path, stray):
    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())
    step = next(item for item in workflow["jobs"]["preflight"]["steps"]
                if item.get("name") == "Enforce a single CI failure list")
    assert step["run"] == (
        "python -c 'from scripts.run_isolated_pytest import ROOT, reject_failure_lists; reject_failure_lists(ROOT)'"
    )
    policy = tmp_path / flaky_quarantine.POLICY
    policy.parent.mkdir()
    policy.write_text('{"schemaVersion":1,"tests":[]}', encoding="utf-8")
    run_isolated_pytest.reject_failure_lists(tmp_path)
    (policy.parent / stray).touch()
    with pytest.raises(ValueError, match="CI has only one failure list"):
        run_isolated_pytest.reject_failure_lists(tmp_path)


PROTECTED_HOSTED_PREFIX = (
    "balootx-hosted-${{ github.event_name == 'merge_group' && 'merge-' || "
    "github.event_name == 'push' && github.ref == 'refs/heads/main' && 'main-' || '' }}"
)
PLANNED_HOSTED_PREFIX = "${{ needs.plan.outputs.hosted-group-prefix }}"
PLANNED_HOSTED_SLOT = "${{ fromJSON(needs.plan.outputs.hosted-job-slots)"
CI_GATING_GROUPS = {"plan": "plan", "preflight": "gate", "ci-gate": "gate"}
FIXED_HOSTED_GROUPS = {
    **CI_GATING_GROUPS, "dependency-review": 3, "qa-journey": 3, "dev-runtime": 4,
}


def planned_hosted_slot(job_id, job):
    group = job["concurrency"]["group"]
    if job_id in FIXED_HOSTED_GROUPS:
        assert group == f"{PROTECTED_HOSTED_PREFIX}{FIXED_HOSTED_GROUPS[job_id]}", job_id
        return "fixed"

    needs = job["needs"]
    assert needs == "plan" or isinstance(needs, list) and "plan" in needs, job_id
    prefix = PLANNED_HOSTED_PREFIX + PLANNED_HOSTED_SLOT
    if "matrix" not in job.get("strategy", {}):
        assert group == prefix + f".single['{job_id}'] }}}}", (job_id, group)
        return "single"
    family = "media" if job_id == "media-render" else "producer"
    assert group == prefix + f".{family}[strategy.job-index] }}}}", (job_id, group)
    return family


def test_hosted_workflows_give_main_and_merge_groups_four_separate_heavy_slots(root):
    workflow_dir = root / ".github/workflows"
    workflows = sorted([*workflow_dir.glob("*.yml"), *workflow_dir.glob("*.yaml")])
    assert workflows
    local_workflows = {f"./.github/workflows/{path.name}" for path in workflows}
    legacy_matrix_slot = "balootx-hosted-${{ fromJSON('[1,2,3,4,1,2,3,4]')[strategy.job-index] || 4 }}"
    mapping = ci_scope.hosted_job_slots(None)
    single_jobs = set()
    used_slots = set()

    for workflow in workflows:
        if workflow.name in {"commit-screen.yml", "main-fast.yml"}:
            continue
        jobs = yaml.safe_load(workflow.read_bytes())["jobs"]
        if workflow.name == "ci.yml":
            assert jobs["plan"]["outputs"]["hosted-group-prefix"] == PROTECTED_HOSTED_PREFIX
        for job_id, job in jobs.items():
            if "uses" in job:
                assert job["uses"] in local_workflows
                assert "concurrency" not in job, (workflow.name, job_id)
                continue
            rule = job["concurrency"]
            assert rule["queue"] == "max" and not rule.get("cancel-in-progress"), (workflow.name, job_id)

            if workflow.name == "ci.yml":
                family = planned_hosted_slot(job_id, job)
                if family == "single":
                    single_jobs.add(job_id)
                    used_slots.add(mapping[family][job_id])
            elif rule["group"] == legacy_matrix_slot:
                assert "matrix" in job["strategy"], (workflow.name, job_id)
            else:
                assert rule["group"] in {f"balootx-hosted-{n}" for n in range(1, 5)}, (workflow.name, job_id)

    assert single_jobs == set(mapping["single"])
    assert used_slots == set(range(1, 5))
    for family in ("producer", "media"):
        assert mapping[family][:8] == [1, 2, 3, 4] * 2 and set(mapping[family][8:]) == {4}


def test_ci_gating_jobs_have_disjoint_hosted_groups(root):
    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())
    jobs = workflow["jobs"]
    gates = {job_id: jobs[job_id]["concurrency"]["group"].casefold() for job_id in CI_GATING_GROUPS}
    heavy_expressions = {
        job["concurrency"]["group"].casefold()
        for job_id, job in jobs.items()
        if job_id not in FIXED_HOSTED_GROUPS and "uses" not in job
    }
    for job_id, group in gates.items():
        assert group not in heavy_expressions, f"{job_id} uses a heavy job's concurrency expression"

    for event in workflow[True]:  # PyYAML loads `on` as True.
        family = {"push": "main-", "merge_group": "merge-"}.get(event, "")
        prefix = f"balootx-hosted-{family}"
        groups = {job_id: group.replace(PROTECTED_HOSTED_PREFIX, prefix) for job_id, group in gates.items()}
        for job_id, group in groups.items():
            assert "${{" not in group, f"{job_id} has an unrecognized concurrency expression: {group}"

        settings = (
            (str(count) for count in range(1, ci_scope.MAX_PR_HOSTED_SLOTS + 1))
            if event == "pull_request" else (None,)
        )
        for setting in settings:
            slots = ci_scope.hosted_job_slots(setting)
            heavy_groups = {f"{prefix}{slot}" for slot in [
                *slots["single"].values(), *slots["producer"], *slots["media"],
            ]}
            collisions = {job_id: group for job_id, group in groups.items() if group in heavy_groups}
            assert not collisions, f"{event}, PR slot count {setting}: gating jobs share heavy groups {collisions}"


@pytest.mark.parametrize("count", [1, 5, 10])
def test_pr_heavy_jobs_use_exactly_the_configured_slots(root, tmp_path, monkeypatch, count):
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    plan = jobs["plan"]
    step = next(step for step in plan["steps"] if step.get("id") == "plan")
    assert plan["outputs"]["hosted-job-slots"] == "${{ steps.plan.outputs.hosted-job-slots }}"
    setting = step["env"]["PR_HOSTED_SLOT_COUNT"]
    assert isinstance(setting, str)
    ci_scope.hosted_job_slots(setting)
    outputs = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    monkeypatch.setenv("PR_HOSTED_SLOT_COUNT", str(count))
    monkeypatch.setattr(ci_scope.sys, "argv", ["ci_scope.py", "plan"])
    monkeypatch.setattr(ci_scope, "current_plan", lambda *_: {})

    ci_scope.main()
    key, value = outputs.read_text(encoding="utf-8").strip().split("=", 1)
    assert key == "hosted-job-slots"
    mapping = json.loads(value)
    available = set(range(1, count + 1))
    used_slots = set()
    for job_id, job in jobs.items():
        if "uses" in job:
            continue
        family = planned_hosted_slot(job_id, job)
        if family == "fixed":
            continue
        if family == "single":
            slots = [mapping[family][job_id]]
        else:
            matrix = job["strategy"]["matrix"]
            if "include" in matrix:
                size = len(matrix["include"])
            else:
                size = 1
                for axis in matrix.values():
                    if isinstance(axis, str):
                        pr_values = re.fullmatch(r"\$\{\{ fromJSON\(github.event_name == 'pull_request' "
                                                 r"&& '([^']+)' \|\| '[^']+'\) \}\}", axis)
                        assert pr_values, (job_id, axis)
                        axis = json.loads(pr_values[1])
                    size *= len(axis)
            slots = mapping[family][:size]
            assert len(slots) == size, job_id
        assert set(slots) <= available, (job_id, slots, count)
        used_slots.update(slots)
    assert used_slots == available

    heavy_jobs = ("foundry", "sdks", "native-build", "remotion-image-parity")
    heavy_slots = {mapping["single"][job] for job in heavy_jobs}
    assert len(heavy_slots) == min(count, len(heavy_jobs))


@pytest.mark.parametrize("setting", ["0", "11", "1.5", ""])
def test_pr_plan_rejects_invalid_hosted_slot_count(tmp_path, monkeypatch, setting):
    outputs = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    monkeypatch.setenv("PR_HOSTED_SLOT_COUNT", setting)
    monkeypatch.setattr(ci_scope.sys, "argv", ["ci_scope.py", "plan"])
    monkeypatch.setattr(ci_scope, "current_plan", lambda *_: {})

    with pytest.raises(ValueError, match="PR_HOSTED_SLOT_COUNT must be an integer from 1 to 10"):
        ci_scope.main()
    assert not outputs.exists()


def test_code_coverage_report_reuses_one_required_shard_artifact(root):
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    fast = jobs["python-fast-run"]
    run = next(step for step in fast["steps"] if step.get("name") == "Run isolated Python shard")
    assert run["env"]["REPORT_CODE_COVERAGE"] == (
        "${{ github.job == 'python-fast-run' && matrix.python == '3.13' && matrix.shard == 2 }}"
    )
    assert "coverage_args+=(--report-code-coverage)" in run["run"]
    commands = run["run"].splitlines()
    assert any(line.strip().startswith("python-fast-run)") and '"${coverage_args[@]}"' in line for line in commands)
    assert all('"${coverage_args[@]}"' not in line for line in commands
               if line.strip().startswith(("python-backend-run)", "python-heavy)")))
    upload = next(step for step in fast["steps"] if step.get("name") == "Upload Python shard receipts and logs")
    assert upload["with"]["path"] == "${{ runner.temp }}/python-receipts/"
    assert "python-fast-run" in jobs["ci-gate"]["needs"]
    assert "python-fast-run" in jobs["python-coverage"]["needs"]


def test_python_job_deadline_and_ortools_wheelhouse_follow_the_matrix(root, monkeypatch):
    from scripts import run_isolated_pytest as isolated

    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    deadline = jobs["python-fast-run"]["steps"][0]
    assert '$(date +%s) + BALOOT_PYTEST_JOB_MINUTES * 60 - 60' in deadline["run"]
    assert '>> "$GITHUB_ENV"' in deadline["run"]
    for name in ("python-fast-run", "python-backend-run", "python-heavy", "python-affected"):
        job = jobs[name]
        assert job["steps"][0] is deadline
        assert job["env"]["BALOOT_PYTEST_JOB_MINUTES"] == job["timeout-minutes"]
    monkeypatch.setattr(isolated.time, "time", lambda: 1000)
    for cutoff, remaining in ((2320, 1320), (1050, 50), (980, 0)):
        monkeypatch.setenv("BALOOT_PYTEST_DEADLINE", str(cutoff))
        assert isolated.job_seconds_remaining(900) == remaining
    wheelhouse, heavy = jobs["python-wheelhouse"], jobs["python-heavy"]
    assert "python-wheelhouse" in heavy["needs"]
    assert heavy["strategy"]["matrix"]["python"] == wheelhouse["strategy"]["matrix"]["python"]
    install, verify = [next(step for step in wheelhouse["steps"] if step.get("name") == name)
                       for name in ("Build wheels and install the run-local Python runtime",
                                    "Verify OR-Tools in the installed runtime")]
    assert "if" not in install and "if" not in verify
    assert wheelhouse["steps"].index(verify) == wheelhouse["steps"].index(install) + 1
    assert '"$RUNNER_TEMP/ci-venv/bin/python" -I -c' in verify["run"]
    assert "from ortools.sat.python import cp_model; cp_model.CpModel()" in verify["run"]
    assert any(step.get("with", {}).get("name") == "python-runtime-${{ matrix.python }}" for step in heavy["steps"])


def test_grpc_generators_use_one_pinned_compiler(root, monkeypatch):
    from importlib.metadata import PackageNotFoundError
    import sys

    from scripts import generate_grpc, generate_operations_grpc

    pinned, = (
        line for line in (root / "requirements-docker.txt").read_text(encoding="utf-8").splitlines()
        if line.startswith("grpcio-tools==")
    )
    assert generate_operations_grpc.protoc_command is generate_grpc.protoc_command
    monkeypatch.setattr(generate_grpc, "version", lambda _: pinned.removeprefix("grpcio-tools=="))
    assert generate_grpc.protoc_command() == [sys.executable, "-m", "grpc_tools.protoc"]

    monkeypatch.setattr(generate_grpc, "version", lambda _: "0.0.0")
    with pytest.raises(RuntimeError, match="grpc-dev extra"):
        generate_operations_grpc.main()

    def missing(name):
        raise PackageNotFoundError(name)

    monkeypatch.setattr(generate_grpc, "version", missing)
    with pytest.raises(RuntimeError, match="grpc-dev extra"):
        generate_grpc.main()


def test_only_exact_pr_merge_diff_can_select_scoped_work(tmp_path, monkeypatch):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], timeout=10)

    git("init", "-q", "-b", "base")
    git("config", "user.name", "CI scope fixture")
    git("config", "user.email", "ci-fixture@users.noreply.github.com")
    git("commit", "--allow-empty", "-qm", "base")
    base = git("rev-parse", "HEAD").decode().strip()
    git("switch", "-qc", "pr")
    (tmp_path / "README.md").write_text("Documentation\n", encoding="utf-8")
    git("add", "README.md")
    git("commit", "-qm", "docs")
    head = git("rev-parse", "HEAD").decode().strip()
    git("switch", "-q", "base")
    git("merge", "-q", "--no-ff", "pr", "-m", "PR merge")
    monkeypatch.setattr(ci_scope, "git", git)

    assert ci_scope.changed_paths(base, head) == {"README.md"}
    assert ci_scope.current_plan("pull_request", base, head)["full"] is False
    full = ci_scope.current_plan()
    assert ci_scope.current_plan("pull_request", head, base) == full
    assert ci_scope.current_plan("push", base, head) == full
    assert ci_scope.current_plan("workflow_dispatch", base, head) == full
    assert ci_scope.current_plan("merge_group", base, head) == full
    monkeypatch.setattr(ci_scope, "git", lambda *_: git("diff", "absent-ref"))
    assert ci_scope.current_plan("pull_request", base, head) == full


def test_merge_group_plan_binds_checkout_and_event_context(tmp_path, monkeypatch):
    ref = "refs/heads/gh-readonly-queue/main/pr-104-example"
    base_sha, head_sha = "a" * 40, "b" * 40
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"merge_group": {
        "head_ref": ref, "head_sha": head_sha, "base_ref": "refs/heads/main", "base_sha": base_sha,
    }}), encoding="utf-8")
    outputs = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_EVENT_NAME", "merge_group")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_REF", ref)
    monkeypatch.setenv("GITHUB_SHA", head_sha)
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    monkeypatch.setattr(ci_scope.sys, "argv", ["ci_scope.py", "plan"])

    def checkout(*args):
        assert args == ("rev-parse", "HEAD")
        return head_sha.encode("ascii") + b"\n"

    monkeypatch.setattr(ci_scope, "git", checkout)
    ci_scope.main()
    pairs = dict(line.split("=", 1) for line in outputs.read_text(encoding="utf-8").splitlines())
    assert {key: json.loads(value) for key, value in pairs.items()} == {
        **ci_scope.current_plan(), "hosted-job-slots": ci_scope.hosted_job_slots(None),
    }
    outputs.unlink()
    for key, wrong in (("GITHUB_REF", "refs/heads/main"), ("GITHUB_SHA", base_sha)):
        with monkeypatch.context() as patch, pytest.raises(ValueError, match="does not match the merge group head"):
            patch.setenv(key, wrong)
            ci_scope.main()
    monkeypatch.setattr(ci_scope, "git", lambda *_: base_sha.encode("ascii"))
    with pytest.raises(ValueError, match="does not match the merge group head"):
        ci_scope.main()
    assert not outputs.exists()


def test_scheduled_plan_requires_protected_main_and_the_event_checkout(tmp_path, monkeypatch):
    head = "a" * 40
    outputs = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv("GITHUB_REF_PROTECTED", "true")
    monkeypatch.setenv("GITHUB_SHA", head)
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    monkeypatch.setattr(ci_scope.sys, "argv", ["ci_scope.py", "plan"])
    monkeypatch.setattr(ci_scope, "git", lambda *_: head.encode("ascii"))
    ci_scope.main()
    pairs = dict(line.split("=", 1) for line in outputs.read_text(encoding="utf-8").splitlines())
    assert {key: json.loads(value) for key, value in pairs.items()} == {
        **ci_scope.current_plan(), "hosted-job-slots": ci_scope.hosted_job_slots(None),
    }
    outputs.unlink()
    for key, value, error in (
        ("GITHUB_REF", "refs/heads/topic", "requires protected main"),
        ("GITHUB_REF_PROTECTED", "false", "requires protected main"),
        ("GITHUB_SHA", "b" * 40, "does not match the event head"),
    ):
        with monkeypatch.context() as patch, pytest.raises(ValueError, match=error):
            patch.setenv(key, value)
            ci_scope.main()
    assert not outputs.exists()


@pytest.mark.parametrize("delta", [
    b"", b":100644 000000 1111111 0000000 D\0README.md\0",
    b":100644 120000 1111111 2222222 T\0README.md\0",
    b":100644 100644 1111111 2222222 M\0docs/with a space.md\0",
    b":100644 100644 1111111 2222222 M\0README.md",
])
def test_ambiguous_or_empty_git_diff_runs_full(monkeypatch, delta):
    base, head = "a" * 40, "b" * 40
    parents = f"{'c' * 40} {base} {head}\n".encode()
    monkeypatch.setattr(ci_scope, "git", lambda command, *_: parents if command == "rev-list" else delta)
    assert ci_scope.current_plan("pull_request", base, head) == ci_scope.current_plan()


def test_one_run_never_holds_more_than_twenty_hosted_jobs(root):
    # Shared Actions capacity: the largest set of mutually independent jobs, weighted by matrix width.
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    needs = {name: set([job["needs"]] if isinstance(job.get("needs"), str) else job.get("needs", ())) for name, job in jobs.items()}
    def ancestors(name):
        found = set(needs[name])
        for parent in needs[name]:
            found |= ancestors(parent)
        return found
    before = {name: ancestors(name) for name in jobs}
    def width(job, is_pr):
        strategy = job.get("strategy") or {}
        size = 1
        matrix = strategy.get("matrix") or {}
        for key, values in matrix.items():
            if isinstance(values, list):
                size *= len(values)
            elif key == "python":
                size *= 1 if is_pr else len(ci_scope.VERSIONS)
        return min(size, strategy.get("max-parallel", size))
    def peak(index, chosen, names, is_pr):
        if index == len(names):
            return 0
        name = names[index]
        best = peak(index + 1, chosen, names, is_pr)
        if all(name not in before[other] and other not in before[name] for other in chosen):
            best = max(best, width(jobs[name], is_pr) + peak(index + 1, chosen | {name}, names, is_pr))
        return best
    full = jobs.keys() - {"python-affected", "viewer-seat-proof", "qa-journey"}
    assert peak(0, frozenset(), sorted(full), True) <= 20
    assert peak(0, frozenset(), sorted(full - {"dependency-review", "python-version-smoke"}), False) <= 20


def test_dependabot_groups_weekly_version_minor_and_patch_updates(root):
    updates = yaml.safe_load((root / ".github/dependabot.yml").read_bytes())["updates"]
    assert {row["package-ecosystem"] for row in updates} == {"github-actions", "pip", "npm", "gomod", "docker"}
    for update in updates:
        assert update["schedule"]["interval"] == "weekly"
        group, = update["groups"].values()
        assert group == {"patterns": ["*"], "update-types": ["minor", "patch"]}
