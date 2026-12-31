"""Hosted workflow policy and its fail-closed producer contract."""
import ast
from hashlib import sha256
from importlib.machinery import BYTECODE_SUFFIXES, EXTENSION_SUFFIXES
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tarfile
import tomllib
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest
import yaml
from ci import render_rehearsal, tier3
from scripts import ci_scope
from scripts import run_required_pytest
from scripts import verify_qa_journey
import asan_verifier_integration


NO_QA_JOURNEY = "(!inputs.qa-journey || inputs.qa-journey == 'none')"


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
        "/.github/", "/ci/", "/scripts/__init__.py", "/scripts/*/", "/scripts/ci_known_failures.py",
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
        "scripts/ci_known_failures/__init__.py",
        "scripts/__pycache__/ci_known_failures.cpython-312.pyc",
        "scripts/run_heavy_pytest.abi3.so",
        "scripts/run_isolated_pytest.cp313-win_amd64.pyd",
        "scripts/ci_known_failures.pyc",
        "src/scripts/ci_known_failures/__init__.py",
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
        if name == "viewer-seat-proof":
            continue  # Reusable workflow jobs have their own contract tests.
        assert job["runs-on"] == ("windows-latest" if name == "python-windows" else "ubuntu-24.04"), name
        assert job["timeout-minutes"] > 0
        for step in job["steps"]:
            if "uses" in step:
                assert re.fullmatch(r"[0-9a-f]{40}", step["uses"].rsplit("@", 1)[-1])
                if step["uses"].startswith("actions/setup-python@"):
                    assert "cache" not in step.get("with", {})
                    assert "cache-dependency-path" not in step.get("with", {})
                if step["uses"].startswith("actions/setup-node@"):
                    assert step.get("with", {}).get("package-manager-cache") is False
                    assert "cache" not in step.get("with", {})
                    assert "cache-dependency-path" not in step.get("with", {})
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
    assert set(plan_env) == {"PR_BASE", "PR_HEAD", "PR_LABELS", "PR_HOSTED_SLOT_COUNT"}
    assert plan_env["PR_BASE"] == "${{ github.event.pull_request.base.sha }}"
    assert plan_env["PR_HEAD"] == "${{ github.event.pull_request.head.sha }}"
    assert plan_env["PR_LABELS"] == "${{ join(github.event.pull_request.labels.*.name, ',') }}"
    assert jobs["dependency-review"]["if"] == "github.event_name == 'pull_request'"
    smoke = jobs["python-version-smoke"]
    assert smoke["needs"] == "plan"
    assert smoke["if"] == (
        "github.event_name == 'pull_request' && "
        "(needs.plan.outputs.full == 'true' || needs.plan.outputs.dependencies == 'true')"
    )
    assert smoke["steps"][1]["with"]["python-version"] == "3.12"
    assert "python -m pytest" in smoke["steps"][-1]["run"]
    assert jobs["python-affected"]["needs"] == "plan"
    assert jobs["python-affected"]["strategy"]["matrix"]["python"] == ["3.13"]
    assert jobs["python-affected"]["if"] == "needs.plan.outputs.tests != '[]'"
    assert jobs["native-build"]["if"] == "needs.plan.outputs.full == 'true' || needs.plan.outputs.native == 'true'"
    assert jobs["native-sanitizers"]["if"] == "needs.plan.outputs.full == 'true' || needs.plan.outputs.sanitizers == 'true'"
    assert jobs["remotion-image-parity"]["if"] == "needs.plan.outputs.full == 'true' || needs.plan.outputs.video_worker == 'true'"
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
        "plan", "preflight", "dependency-review", "python-version-smoke", "python-affected",
    }
    assert set(jobs["ci-gate"]["needs"]) == expected_producers
    # Dev publication starts after ci-gate passes.
    assert set(jobs) == expected_producers | {
        "ci-gate", "viewer-seat-proof", "qa-journey", "dev-runtime",
    }
    assert jobs["ci-gate"]["if"] == "${{ !cancelled() && !inputs.viewer-seat-proof && " + NO_QA_JOURNEY + " }}"
    assert jobs["ci-gate"]["permissions"] == {"contents": "read"}
    for name in (
        "plan", "ci-gate", "python-coverage", "python-fast-run", "python-backend-run", "python-heavy",
        "media-inputs", "media-render", "media-release-smoke",
    ):
        commands = "\n".join(step.get("run", "") for step in jobs[name]["steps"])
        flags = re.findall(r"\bpython3? ([^;\n]*?)scripts/[\w.]+\.py\b", commands)
        assert flags and all("-P" in options.split() for options in flags), name


def test_preflight_checks_committed_package_resources(root):
    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())
    jobs = workflow["jobs"]
    commands = "\n".join(step.get("run", "") for step in jobs["preflight"]["steps"])
    assert "tests/test_package_resources.py::test_generated_package_resources_match_authoritative_files" in commands
    assert "sync_package_resources.py" not in commands
    assert "preflight" in jobs["ci-gate"]["needs"]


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
    assert "tests/test_localization_usage_manifest.py" in next(
        step["run"] for step in steps if step.get("name") == "Run localization usage manifest tests with the Node runtime"
    )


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
    assert parity["if"] == "needs.plan.outputs.full == 'true' || needs.plan.outputs.video_worker == 'true'"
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
    assert check["needs"] == "plan"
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
    assert re.fullmatch(r"[0-9a-f]{40}", proof["env"]["BALOOT_TEST_OIDC_REGISTRY_PREDECESSOR_REF"])
    assert re.fullmatch(r"[0-9a-f]{40}", proof["env"]["BALOOT_TEST_OIDC_TRANSPORT_PREDECESSOR_REF"])
    assert "python -m scripts.run_required_pytest" in proof["run"]
    assert "tests/oidc_postgres_integration.py::test_oidc_v1_callback_matches_registry_predecessor" in proof["run"]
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
    build = next(step for step in sanitizer["steps"] if 'cmake --build "$SANITIZER_BUILD_DIR"' in step.get("run", ""))
    verify = sanitizer["steps"][-1]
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
    skips = (root / "ci/expected-pytest-skips.txt").read_text(encoding="utf-8")
    assert all(node not in ordinary_nodes and node not in skips for node in nodes)


def test_native_build_skips_configure_and_compile_on_an_exact_cache_hit(root):
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    steps = jobs["native-build"]["steps"]
    restore = next(step for step in steps if step.get("id") == "cache")
    configure = next(step for step in steps if step.get("name") == "Configure and build native release")
    ctest = next(step for step in steps if step.get("name") == "Run native release tests")

    assert restore["uses"].startswith("actions/cache/restore@")
    assert restore["with"] == {
        "path": "build/native-release",
        "key": (
            "${{ runner.os }}-${{ runner.arch }}-native-release-"
            "${{ steps.toolchain.outputs.identity }}-${{ hashFiles('native/**') }}"
        ),
    }
    assert configure["if"] == "steps.cache.outputs.cache-hit != 'true'"
    assert configure["run"].splitlines() == [
        "cmake -S native -B build/native-release -G Ninja -DCMAKE_BUILD_TYPE=Release",
        "cmake --build build/native-release",
    ]
    assert steps.index(configure) < steps.index(ctest)
    assert ctest["run"] == "ctest --test-dir build/native-release --output-on-failure"
    assert "if" not in ctest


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
    assert "python -m scripts.run_required_pytest @nodes" in verify["run"]
    assert "./scripts/run_local_capped.ps1" in capped["run"]
    assert "'scripts.run_required_pytest', $env:CAPPED_PYTEST_NODE" in capped["run"]
    assert capped["if"] == f"!cancelled() && steps.{configure['id']}.outcome == 'success'"
    assert all("continue-on-error" not in step for step in (configure, verify, capped))
    nodes = verify["env"]["WINDOWS_PYTEST_NODES"].splitlines() + [capped["env"]["CAPPED_PYTEST_NODE"]]
    assert len(nodes) == len(set(nodes)) == 12
    assert nodes[-1] == "tests/test_local_cpu_launcher.py::test_current_capped_process_has_verified_inherited_limits"
    paths = {node.split("::")[0] for node in nodes}
    platform_tests = {
        f"{path}::{test.name}"
        for path in paths for test in ast.parse((root / path).read_bytes()).body
        if isinstance(test, ast.FunctionDef)
        and any(ast.unparse(mark).startswith("pytest.mark.skipif(os.name != 'nt',") for mark in test.decorator_list)
    }
    assert {node.split("[")[0] for node in nodes} == platform_tests
    for path in paths:
        monkeypatch.setattr(ci_scope, "changed_paths", lambda *_, path=path: {path})
        assert ci_scope.current_plan("pull_request")["full"]


@pytest.mark.parametrize("outcome", ["passed", "skipped"])
def test_required_pytest_uses_exact_nodes_and_rejects_skips(monkeypatch, outcome):
    node = "tests/test_sample.py::test_example"
    monkeypatch.setattr(run_required_pytest.sys, "argv", ["run_required_pytest", node])

    def run(command, *, env, check):
        assert command[-1] == node and check is False
        assert command[command.index("-p") + 1] == "scripts.run_heavy_pytest"
        receipt = Path(env["BALOOT_CI_NODE_RECEIPT"])
        receipt.write_text(json.dumps({
            "exitstatus": 0, "deselected": [], "collectionIssues": [], "collected": [node],
            "reports": {node: [{"phase": phase, "outcome": outcome, "xfail": False}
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
        "plan", "preflight", "dependency-review", "viewer-seat-proof", "qa-journey",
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
        "fixture": "examples/research-r8/research-scenario-v4-single-winner-r8-261218178-25.json",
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
    assert "python -B -P scripts/viewer_seat_proof.py" in run["run"]
    assert run["env"]["FIXTURE"] == "${{ matrix.fixture }}"
    assert '--fixture "$FIXTURE"' in run["run"]
    assert run["env"]["FIXTURE_SHA256"] == "${{ matrix.sha256 }}"
    assert '--fixture-sha256 "$FIXTURE_SHA256"' in run["run"]
    assert upload["if"] == "${{ !cancelled() && steps.proof.outcome != 'skipped' }}"
    assert upload["with"] == {
        "name": "viewer-seat-${{ matrix.clip }}",
        "path": "${{ runner.temp }}/viewer-seat-${{ matrix.clip }}.json",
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


def test_nightly_candidates_builds_runtime_once_for_all_generation_shards(root):
    workflow = yaml.safe_load((root / ".github/workflows/nightly-candidates.yml").read_bytes())
    producer = workflow["jobs"]["nightly-runtime"]
    shards = workflow["jobs"]["nightly-candidates"]

    assert producer["runs-on"] == shards["runs-on"] == "ubuntu-24.04"
    assert producer["timeout-minutes"] == 12
    assert shards["needs"] == "nightly-runtime"
    producer_runs = "\n".join(step.get("run", "") for step in producer["steps"])
    assert "npm ci --omit=dev" in producer_runs
    assert "python -m pip install --target \"$runtime/python\" ." in producer_runs
    assert 'cmake -S native -B "$RUNNER_TEMP/native-release"' in producer_runs
    assert "dpkg-deb -x" in producer_runs
    producer_upload = producer["steps"][-1]
    assert producer_upload["with"]["name"] == "nightly-runtime-assets"

    shard_runs = "\n".join(step.get("run", "") for step in shards["steps"])
    projection = next(step for step in shards["steps"] if "project-nightly" in step.get("run", ""))
    assert projection["id"] == "project-source"
    assert 'git --no-replace-objects show "$GITHUB_SHA:scripts/render_kickoff.py"' in projection["run"]
    assert 'project-nightly "$GITHUB_SHA" "$GITHUB_WORKSPACE" "$GITHUB_OUTPUT"' in projection["run"]
    download = next(step for step in shards["steps"] if step.get("uses", "").startswith("actions/download-artifact@"))
    assert download["with"] == {
        "name": "nightly-runtime-assets",
        "path": "${{ runner.temp }}/nightly-runtime",
        "digest-mismatch": "error",
    }
    assert "npm ci" not in shard_runs
    assert "pip install" not in shard_runs
    assert "cmake -S" not in shard_runs
    assert "dpkg --" not in shard_runs
    assert "--native-library \"$RUNNER_TEMP/nightly-runtime/native/libbaloot_native.so\"" in shard_runs
    assert 'PATH="$RUNNER_TEMP/nightly-runtime/ffmpeg/usr/bin:$PATH"' in shard_runs
    assert 'PYTHONPATH="$SOURCE_ROOT/src:$SOURCE_ROOT:$RUNNER_TEMP/nightly-runtime/python"' in shard_runs


@pytest.fixture
def rehearsal_workflow(root):
    return yaml.safe_load((root / ".github/workflows/renderer-rehearsal.yml").read_bytes())


def test_renderer_rehearsal_attests_before_rendering_and_retains_separate_artifacts(rehearsal_workflow):
    workflow = rehearsal_workflow
    inputs = workflow[True]["workflow_dispatch"]["inputs"]
    assert set(workflow[True]) == {"workflow_dispatch"}
    assert set(inputs) == {"cohort", "source-sha", "layout-table-sha256"}
    assert inputs["cohort"]["options"] == ["LEGACY", "SUCCESSOR"]
    assert workflow["env"]["SUCCESSOR_PR"] == "390"
    assert workflow["permissions"] == {"contents": "read"}
    assert int(workflow["env"]["RETENTION_DAYS"]) >= 30

    build, sign, render = (workflow["jobs"][name] for name in ("build", "sign", "render"))
    assert all(job["runs-on"] == "ubuntu-24.04" for job in (build, sign, render))
    assert build["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert sign["permissions"] == {"id-token": "write", "attestations": "write"}
    assert render["permissions"] == {"contents": "read"}
    assert all(job["concurrency"] == build["concurrency"] for job in (sign, render))
    assert sign["needs"] == "build" and render["needs"] == "sign"
    assert build["steps"][0]["with"]["ref"] == "${{ github.sha }}"
    assert build["steps"][1]["id"] == "source"
    assert build["steps"][2]["with"]["ref"] == render["steps"][1]["with"]["ref"] == "${{ inputs.source-sha }}"

    for job, previous in ((sign, "build"), (render, "sign")):
        transfer = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/download-artifact@"))
        assert transfer["with"]["artifact-ids"] == "${{ needs." + previous + ".outputs.artifact-id }}"
        assert transfer["with"]["digest-mismatch"] == "error"
        assert transfer["with"]["merge-multiple"] is True
    assert all("checkout" not in step.get("uses", "") and "docker" not in step.get("run", "")
               for step in sign["steps"])
    assert sign["steps"][1]["env"]["SUBJECTS_SHA256"] == "${{ needs.build.outputs.subjects-sha256 }}"
    assert sign["steps"][2]["with"]["subject-checksums"] == "${{ runner.temp }}/renderer-image/subjects.sha256"
    ownership = next(step["run"] for step in render["steps"] if "sudo chown" in step.get("run", ""))
    assert 'sudo chown -R --no-dereference "$(id -u):$(id -g)" "$output"' in ownership
    run = next(step["run"] for step in render["steps"] if "docker run" in step.get("run", ""))
    assert all(flag in run for flag in ("--pull=never", "--network none", "--read-only"))
    assert sign["steps"][-1]["with"]["name"] == "renderer-image-${{ github.run_attempt }}"
    assert render["steps"][-1]["with"]["name"] == "renderer-rehearsal-NEVER_POST-${{ github.run_attempt }}"
    assert all(job["steps"][-1]["with"]["retention-days"] == "${{ env.RETENTION_DAYS }}" for job in (sign, render))


@pytest.mark.parametrize(("cohort", "fault", "error"), [
    ("LEGACY", None, None),
    ("LEGACY", "not_main_ancestor", "false"),
    ("SUCCESSOR", None, None),
    ("SUCCESSOR", "approved_head_moved", "false"),
    ("SUCCESSOR", "fork", "false"),
    ("SUCCESSOR", "branch_input", "Supply full source commit"),
    ("refs/heads/unrelated", None, "Select LEGACY or SUCCESSOR"),
])
def test_renderer_rehearsal_admits_only_main_history_or_the_reviewed_pr(
    root, rehearsal_workflow, tmp_path, cohort, fault, error,
):
    repository = "example/project"
    main = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True, timeout=10).strip()
    sha, tree, other_head = "a" * 40, "c" * 40, "e" * 40
    prefix = f"repos/{repository}"
    responses = {
        f"{prefix}/compare/{sha}...{main}?per_page=1": {
            "status": "diverged" if fault == "not_main_ancestor" else "ahead",
            "merge_base_commit": {"sha": sha},
        },
        f"{prefix}/pulls/390": {
            "state": "open",
            "head": {
                "sha": other_head if fault == "approved_head_moved" else sha,
                "repo": {"full_name": "fork/project" if fault == "fork" else repository},
            },
            "base": {"repo": {"full_name": repository}, "ref": "main"},
        },
        f"{prefix}/git/commits/{sha}": {"sha": sha, "tree": {"sha": tree}},
    }
    response_path = tmp_path / "responses.json"
    response_path.write_text(json.dumps(responses), encoding="utf-8")
    fake_gh = tmp_path / "gh"
    fake_gh.write_text("""#!/bin/bash
set -eu
test "$1" = api
jq -e --arg path "${!#}" '.[$path]' "$RESPONSES"
""", encoding="ascii")
    fake_gh.chmod(0o700)
    output = tmp_path / "output"
    admit = rehearsal_workflow["jobs"]["build"]["steps"][1]["run"]
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", admit], cwd=root,
        env={**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
             "RESPONSES": str(response_path), "GITHUB_OUTPUT": str(output),
             "GITHUB_REF": "refs/heads/main", "GITHUB_REF_PROTECTED": "true", "GITHUB_REPOSITORY": repository,
             "GITHUB_SHA": main, "COHORT": cohort, "SUCCESSOR_PR": "390", "LAYOUT_SHA256": "d" * 64,
             "SOURCE_SHA": "refs/heads/unrelated" if fault == "branch_input" else sha},
        capture_output=True, text=True, timeout=10,
    )
    if error:
        assert result.returncode != 0
        assert error in result.stdout + result.stderr
        assert not output.exists()
    else:
        assert result.returncode == 0, result.stderr
        assert output.read_text(encoding="ascii") == f"tree={tree}\n"


@pytest.mark.parametrize("fault", [None, "transfer", "crossed_source", "wrong_config_revision"])
def test_renderer_rehearsal_signer_verifies_the_transferred_source(rehearsal_workflow, tmp_path, fault):
    sha, tree, table = "a" * 40, "b" * 40, "c" * 64
    config = json.dumps({"config": {"Labels": {
        "org.opencontainers.image.revision": "d" * 40 if fault == "wrong_config_revision" else sha,
    }}}).encode("utf-8")
    config_hash = sha256(config).hexdigest()
    manifest = json.dumps({"config": {"digest": f"sha256:{config_hash}"}}).encode("utf-8")
    manifest_hash = sha256(manifest).hexdigest()
    index = json.dumps({"manifests": [{
        "mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": f"sha256:{manifest_hash}",
    }]}).encode("utf-8")
    with tarfile.open(tmp_path / "renderer.oci.tar", "w") as archive:
        for name, data in (("index.json", index), (f"blobs/sha256/{manifest_hash}", manifest),
                           (f"blobs/sha256/{config_hash}", config)):
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, BytesIO(data))
    (tmp_path / "renderer-manifest.json").write_bytes(manifest)
    (tmp_path / "renderer-source.json").write_text(json.dumps({
        "schemaVersion": 1, "cohort": "SUCCESSOR", "sourceCommit": sha, "sourceTree": tree,
        "sourcePullRequest": 390, "layoutTableSha256": "e" * 64 if fault == "crossed_source" else table,
        "imageDigest": f"sha256:{manifest_hash}", "imageId": f"sha256:{config_hash}",
    }), encoding="utf-8")
    subjects = "".join(f"{sha256((tmp_path / name).read_bytes()).hexdigest()}  {name}\n"
                       for name in ("renderer.oci.tar", "renderer-manifest.json", "renderer-source.json"))
    (tmp_path / "subjects.sha256").write_text(subjects, encoding="ascii")
    if fault == "transfer":
        (tmp_path / "renderer.oci.tar").write_bytes(b"changed archive")
    verify = rehearsal_workflow["jobs"]["sign"]["steps"][1]["run"]
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", verify], cwd=tmp_path,
        env={**os.environ, "RUNNER_TEMP": str(tmp_path), "COHORT": "SUCCESSOR", "SOURCE_SHA": sha,
             "SOURCE_TREE": tree, "SUCCESSOR_PR": "390", "LAYOUT_SHA256": table,
             "SUBJECTS_SHA256": sha256(subjects.encode("ascii")).hexdigest()},
        capture_output=True, text=True, timeout=10,
    )
    assert (result.returncode == 0) == (fault is None), result.stdout + result.stderr


@pytest.mark.parametrize("fault", [
    None, "wrong_renderer", "posting_allowed", "no_candidates", "missing_case",
    "extra_case", "duplicate_case", "missing_layout_receipt", "wrong_fixture_id",
    "changed_video", "changed_evidence", "extra_file", "symlink",
])
def test_renderer_rehearsal_seal_binds_all_members(root, tmp_path, fault):
    table = b"synthetic layout table"
    renderer = {"sourceCommit": "a" * 40, "layoutTableSha256": sha256(table).hexdigest()}
    cases = []
    for name in render_rehearsal.FIXTURES:
        fixture = (root / "examples/research-r8" / name).read_bytes()
        directory = tmp_path / Path(name).stem
        directory.mkdir()
        case = {"id": json.loads(fixture)["scenarioId"], "directory": directory.name}
        files = {"fixture.json": fixture, "candidate-layout-table.json": table}
        receipts = {}
        for file in (*render_rehearsal.CASE_FILES.values(), *render_rehearsal.LAYOUT_FILES):
            data = files.get(file, file.encode("ascii"))
            (directory / file).write_bytes(data)
            receipts[file] = {"file": file, "sha256": sha256(data).hexdigest()}
        case.update({field: receipts[file] for field, file in render_rehearsal.CASE_FILES.items()})
        case["fullLayout"] = [receipts[file] for file in render_rehearsal.LAYOUT_FILES]
        cases.append(case)

    if fault == "missing_case":
        cases.pop()
    elif fault == "extra_case":
        cases.append({"directory": "unapproved"})
    elif fault == "duplicate_case":
        cases[0] = cases[1]
    elif fault == "wrong_fixture_id":
        cases[0]["id"] = cases[1]["id"]
    elif fault == "missing_layout_receipt":
        cases[0]["fullLayout"].pop()
    elif fault == "changed_video":
        (directory / "candidate.mp4").write_bytes(b"changed video")
    elif fault == "changed_evidence":
        (directory / "candidate-layout.json").write_bytes(b"changed evidence")
    elif fault == "extra_file":
        (directory / "unlisted.json").write_bytes(b"unlisted")
    elif fault == "symlink":
        (directory / "candidate.mp4").unlink()
        (directory / "candidate.mp4").symlink_to(directory / "bundle.json")

    index = {
        "schemaVersion": 1, "status": "NEVER_POST", "synthetic": True,
        "postingAuthorized": fault == "posting_allowed",
        "renderer": {} if fault == "wrong_renderer" else renderer, "runId": 123, "runAttempt": 2,
    }
    if fault != "no_candidates":
        index["candidates"] = cases
    (tmp_path / "rehearsal-index.json").write_text(json.dumps(index), encoding="utf-8")
    sums = tmp_path / "SHA256SUMS.txt"
    if fault:
        with pytest.raises(ValueError, match="(?i)rehearsal"):
            render_rehearsal.seal(renderer, tmp_path, 123, 2)
        assert not sums.exists()
    else:
        render_rehearsal.seal(renderer, tmp_path, 123, 2)
        members = sorted(file.relative_to(tmp_path).as_posix()
                         for file in tmp_path.rglob("*") if file.is_file() and file != sums)
        assert len(members) == 21
        assert sums.read_text(encoding="ascii").splitlines() == [
            f"{sha256((tmp_path / name).read_bytes()).hexdigest()}  {name}" for name in members
        ]


def test_full_ci_installs_pinned_ffmpeg_once_per_consumer(root):
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    consumers = {
        "media-inputs", "media-render", "media-release-smoke",
        "python-fast-run", "python-backend-run", "python-heavy",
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
    assert "${{ " + output_ref + " }}/**/publishing-cutoff-timing.json" in foundry["with"]["path"].splitlines()
    assert "${{ " + output_ref + " }}/**/publishing-cutoff-handshake/**/*.json" in foundry["with"]["path"].splitlines()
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
               | {"plan", "preflight", "dependency-review", "python-affected", "python-version-smoke"}}
    results["plan"]["outputs"] = plan
    results["dependency-review"]["result"] = ("success" if event == "pull_request" else "skipped")
    results["python-affected"]["result"] = "skipped"
    results["python-version-smoke"]["result"] = results["dependency-review"]["result"]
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
        if event == "pull_request" and key == "docker_constraints":
            continue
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
    ({ci_scope.FOUNDRY + "main.tsx"}, {"foundry", "remotion-image-parity", "python-affected"}),
    ({"sdk/go/client.go"}, {"sdks"}),
    ({"sdk/go/go.mod"}, {"sdks"}),
    ({"sdk/go/go.sum"}, {"sdks"}),
    ({"sdk/typescript/tsconfig.json"}, {"sdks"}),
])
def test_gate_requires_exact_scoped_producers(root, paths, producers):
    selection = ci_scope.scoped_plan(paths)
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    required = producers | {"plan", "preflight", "dependency-review"}
    if selection["full"] or selection["dependencies"]:
        required.add("python-version-smoke")
    results = {job: {"result": "success" if job in required else "skipped"} for job in jobs["ci-gate"]["needs"]}
    results["plan"]["outputs"] = {key: json.dumps(value) for key, value in selection.items()}
    ci_scope.validate_results("pull_request", results)
    assert len(required | {"ci-gate"}) <= 20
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


def test_runtime_dependent_video_selection_falls_back_to_full_ci():
    assert ci_scope.scoped_plan({"src/baloot_platform/video/remotion/src/index.ts"}) is None


@pytest.mark.parametrize("path", [
    "ci/TIMINGS.md",
    ci_scope.FOUNDRY + "../package-lock.json",
    "tests/conftest.py", "tests/test_ci_hosted_contract.py", "tests/test_unmeasured.py",
    "docs/architecture/authority-map.json", "scripts/remotion_image_parity.py", "tests/test_remotion_image_parity.py",
    "LICENSE", "THIRD-PARTY-NOTICES", "configs/runtime/docker_v1.yaml",
    "schemas/version.schema.json", "generated/openapi.json", "proto/baloot.proto",
    "assets/fonts/manifest.json", "release/saudi-baloot-official-source-verification-20260831-v2.json",
])
def test_unknown_shared_and_ci_paths_force_the_full_profile(monkeypatch, path):
    monkeypatch.setattr(ci_scope, "changed_paths", lambda *_: {path})
    assert ci_scope.current_plan("pull_request") == ci_scope.current_plan() | {"docker_constraints": False}


@pytest.mark.parametrize("path", [
    "Dockerfile", ".dockerignore", "Dockerfile.dockerignore", "pyproject.toml", "requirements-docker.txt",
    ".github/workflows/ci.yml", "scripts/ci_scope.py",
])
def test_docker_constraint_inputs_select_the_resolver(monkeypatch, path):
    monkeypatch.setattr(ci_scope, "changed_paths", lambda *_: {path})
    plan = ci_scope.current_plan("pull_request")
    if path in {"pyproject.toml", "requirements-docker.txt"}:
        assert plan["full"] and plan["docker_constraints"]
    else:
        assert plan == ci_scope.current_plan()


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


@pytest.mark.parametrize(("path", "expected"), [
    ("src/baloot_platform/service/foundry_dashboard/package-lock.json", {"foundry"}),
])
def test_dependency_manifests_use_scoped_smoke_and_owner_checks(monkeypatch, path, expected):
    monkeypatch.setattr(ci_scope, "changed_paths", lambda *_: {path})
    plan = ci_scope.current_plan("pull_request")
    assert not plan["full"]
    assert {key for key, value in plan.items() if value is True} >= expected
    assert set(plan["tests"]) >= ci_scope.FOUNDRY_TESTS


@pytest.mark.parametrize("path", ["pyproject.toml", "requirements-docker.txt"])
def test_python_dependency_manifests_restore_the_full_profile(monkeypatch, path):
    monkeypatch.setattr(ci_scope, "changed_paths", lambda *_: {path})
    plan = ci_scope.current_plan("pull_request")
    assert plan["full"]
    assert plan["docker_constraints"]


def test_full_ci_label_restores_the_complete_profile(monkeypatch):
    monkeypatch.setattr(ci_scope, "changed_paths", lambda *_: {f"docs/{__name__}.md"})
    assert not ci_scope.current_plan("pull_request")["full"]
    assert ci_scope.current_plan("pull_request", labels="kind:ci,full-ci") == ci_scope.current_plan()


def test_design_documentation_selects_the_full_profile(monkeypatch):
    monkeypatch.setattr(ci_scope, "changed_paths", lambda *_: {"DESIGN.md"})
    assert ci_scope.current_plan("pull_request")["full"]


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


def test_plan_runs_selected_tests_on_configured_python_version(root):
    selection = ci_scope.scoped_plan({ci_scope.FOUNDRY + "main.tsx"})
    assert selection and not selection["full"] and selection["tests"]
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    affected = jobs["python-affected"]
    strategy = affected.get("strategy", {})
    assert strategy.get("matrix", {}).get("python") == ["3.13"]
    assert strategy["fail-fast"] is False
    assert affected["if"] == "needs.plan.outputs.tests != '[]'"
    assert affected["steps"][2]["with"]["python-version"] == "${{ matrix.python }}"
    assert any(step.get("env", {}).get("AFFECTED_TESTS") == "${{ needs.plan.outputs.tests }}"
               for step in affected["steps"])
    assert "python-affected" in jobs["ci-gate"]["needs"]


def test_scoped_python_sources_select_non_safety_non_runtime_tests(root):
    for source in sorted((root / "src/baloot_platform").rglob("*.py")):
        path = source.relative_to(root).as_posix()
        plan = ci_scope.scoped_plan({path})
        if plan is not None:
            tests = set(plan["tests"])
            assert bool(tests - ci_scope.SAFETY_TESTS), path
            assert tests.isdisjoint(ci_scope.RUNTIME_DEPENDENT_TESTS), path


def _evaluate_workflow_if(job, jobs, outputs, event, results):
    raw = str(jobs[job].get("if", "success()"))
    dependencies = jobs[job].get("needs", [])
    if isinstance(dependencies, str):
        dependencies = [dependencies]
    if not re.search(r"\b(?:always|success|failure|cancelled)\s*\(", raw) and any(
        results[name] != "success" for name in dependencies
    ):
        return False
    expression = raw.strip()
    if expression.startswith("${{") and expression.endswith("}}"):
        expression = expression[3:-2].strip()
    expression = re.sub(
        r"needs\.([A-Za-z0-9_-]+)\.outputs\.([A-Za-z0-9_-]+)",
        lambda match: repr(outputs[match.group(2)]), expression,
    )
    expression = re.sub(
        r"needs\.([A-Za-z0-9_-]+)\.result",
        lambda match: repr(results[match.group(1)]), expression,
    )
    expression = expression.replace("github.event_name", repr(event))
    expression = expression.replace("github.ref", repr("refs/heads/main" if event == "push" else "refs/pull/1/merge"))
    expression = expression.replace("inputs.viewer-seat-proof", "False")
    expression = expression.replace("inputs.qa-journey", repr("none"))
    expression = expression.replace("!cancelled()", "True")
    expression = expression.replace("cancelled()", "False")
    expression = expression.replace("success()", "True")
    expression = expression.replace("&&", " and ").replace("||", " or ")
    expression = re.sub(r"!(?!=)", " not ", expression)
    return bool(eval(expression, {"__builtins__": {}}, {}))


@pytest.mark.parametrize(("label", "paths"), [
    ("docs", {"docs/guide.md"}),
    ("python", {"src/baloot_platform/analysis/models.py"}),
    ("foundry", {ci_scope.FOUNDRY + "main.tsx"}),
    ("design", {"DESIGN.md"}),
    ("Docker constraints", {"Dockerfile"}),
    ("schema", {"schemas/version.schema.json"}),
    ("media bundle", {"src/baloot_platform/video/render_bundle.py"}),
    ("media DAG", {"src/baloot_platform/video/render_bundle.py", "src/baloot_platform/video/remotion_renderer.py"}),
    ("remotion", {"src/baloot_platform/video/remotion/src/index.ts"}),
    ("native", {"native/solver.cpp"}),
    ("postgres auth", {"src/baloot_platform/service/authorization.py"}),
])
def test_ci_workflow_dag_matches_scope_validation_for_every_pr_class(root, label, paths, monkeypatch):
    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())
    jobs = workflow["jobs"]
    monkeypatch.setattr(ci_scope, "changed_paths", lambda *_: paths)
    selection = ci_scope.current_plan("pull_request")
    results = {job: {"result": "success"} for job in jobs["ci-gate"]["needs"]}
    results["plan"] = {"result": "success", "outputs": {
        key: json.dumps(value) for key, value in selection.items()
    }}
    full = selection["full"]
    results["dependency-review"]["result"] = "success"
    results["python-version-smoke"]["result"] = "success" if full or selection["dependencies"] else "skipped"
    results["python-affected"]["result"] = "success" if selection["tests"] else "skipped"
    for job, key in ci_scope.SCOPED.items():
        results[job]["result"] = "success" if full or selection[key] else "skipped"
    for job, key in ci_scope.PATH_SCOPED.items() | ci_scope.MEDIA_SCOPED.items():
        results[job]["result"] = "success" if full or selection[key] else "skipped"
    for job in ci_scope.FULL - set(ci_scope.PATH_SCOPED) - set(ci_scope.MEDIA_SCOPED):
        results[job]["result"] = "success" if full else "skipped"
    if not selection["docker_constraints"]:
        results["docker-constraints"]["result"] = "skipped"
    ci_scope.validate_results("pull_request", results)
    statuses = {name: details["result"] for name, details in results.items()}
    outputs = {
        key: (json.dumps(value) if key == "tests" else str(value).lower() if isinstance(value, bool) else value)
        for key, value in selection.items()
    }
    for job in jobs["ci-gate"]["needs"]:
        assert _evaluate_workflow_if(job, jobs, outputs, "pull_request", statuses) == (
            statuses[job] == "success"
        ), (label, job, jobs[job].get("if"), statuses)
    for job, details in results.items():
        if job == "plan":
            continue
        predicate = str(jobs[job].get("if", ""))
        if details["result"] == "success":
            assert "needs.plan" in predicate or job in {"preflight", "dependency-review"}, (label, job)
    assert "needs.identity-postgres.result == 'success'" in jobs["postgres-configuration"]["if"]
    assert "needs.python-wheelhouse.result == 'success'" in jobs["media-inputs"]["if"]
    assert "needs.ffmpeg-packages.result == 'success'" in jobs["media-inputs"]["if"]
    assert "media-inputs" in jobs["media-render"]["needs"]
    assert "remotion-image-parity" in jobs["media-render"]["needs"]


def test_full_ci_label_and_main_push_use_full_dag(root, monkeypatch):
    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())
    monkeypatch.setattr(ci_scope, "changed_paths", lambda *_: {"docs/guide.md"})
    full = ci_scope.current_plan("pull_request", labels="full-ci")
    push = ci_scope.current_plan("push")
    assert full["full"] and push["full"]
    assert set(workflow["jobs"]["ci-gate"]["needs"]) == (
        ci_scope.FULL | ci_scope.SCOPED.keys() | ci_scope.PATH_SCOPED.keys() | ci_scope.MEDIA_SCOPED.keys()
        | {"plan", "preflight", "dependency-review", "python-version-smoke", "python-affected"}
    )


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
        isolated.validate_execution(receipt, {node: (phase, "requires Windows")})
    allowed = {node: (phase, event["skipReason"])}
    if phase == "teardown":
        with pytest.raises(ValueError, match="unexpected pytest skip in teardown"):
            isolated.validate_execution(receipt, allowed)
    else:
        isolated.validate_execution(receipt, allowed)
    event["xfail"] = True
    for outcome in ("skipped", "passed"):
        event["outcome"] = outcome
        if phase == "setup" and outcome == "passed":
            events.insert(1, {"phase": "call", "outcome": "passed", "xfail": False})
        with pytest.raises(ValueError, match="unexpected pytest xfail/xpass"):
            isolated.validate_execution(receipt, allowed)
    receipt["collectionIssues"] = [{"nodeid": "tests/test_sample.py", "outcome": "skipped"}]
    with pytest.raises(ValueError, match="skipped/failed collection"):
        isolated.validate_execution(receipt, allowed)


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


def test_foundry_bundle_replacements_allow_safe_deletions_and_keep_the_lean_scope():
    paths = {
        ci_scope.FOUNDRY + "main.tsx",
        "src/baloot_platform/service/foundry_dashboard/dist/assets/index-new.js",
        "src/baloot_platform/service/static/foundry/assets/index-new.js",
        "src/baloot_platform/service/static/foundry/assets/index-old.js",
        "generated/localization-usage-ortools-v4.json",
        "src/baloot_platform/resources/generated/localization-usage-ortools-v4.json",
    }
    plan = ci_scope.scoped_plan(paths)
    assert plan and not plan["full"]
    assert plan["foundry"]
    assert plan["video_worker"] is True
    assert set(plan["tests"]) >= ci_scope.FOUNDRY_TESTS | ci_scope.SAFETY_TESTS


def test_changed_paths_accepts_only_regular_foundry_deletions(tmp_path, monkeypatch):
    def read_git(*args):
        if args[0] == "rev-list":
            return f"{'c' * 40} {'a' * 40} {'b' * 40}\n".encode()
        return b":100644 000000 1111111 0000000 D\0src/baloot_platform/service/foundry_dashboard/dist/assets/index-old-abc123.js\0"

    monkeypatch.setattr(ci_scope, "git", read_git)
    assert ci_scope.changed_paths("a" * 40, "b" * 40) == {
        "src/baloot_platform/service/foundry_dashboard/dist/assets/index-old-abc123.js"
    }


@pytest.mark.parametrize("path", [
    ci_scope.FOUNDRY + "main.tsx",
    ci_scope.FOUNDRY_E2E + "foundry_settings_recovery.spec.ts",
])
def test_foundry_source_and_e2e_deletions_fail_closed(monkeypatch, path):
    base, head = "a" * 40, "b" * 40
    parents = f"{'c' * 40} {base} {head}\n".encode()

    def read_git(command, *args):
        return parents if command == "rev-list" else f":100644 000000 1111111 0000000 D\0{path}\0".encode()

    monkeypatch.setattr(ci_scope, "git", read_git)
    with pytest.raises(ValueError, match="removal"):
        ci_scope.changed_paths(base, head)
    assert ci_scope.current_plan("pull_request", base, head) == ci_scope.current_plan()


def test_nightly_candidate_script_fails_closed_to_full_ci():
    assert ci_scope.scoped_plan({"scripts/pick_nightly_candidates.py"}) is None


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


def test_one_run_stays_within_event_hosted_job_caps(root):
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
    # PRs use the 20-job budget, while main and merge-group runs use the documented 24-job cap.
    assert peak(0, frozenset(), sorted(full), True) <= 20
    assert peak(0, frozenset(), sorted(full - {"dependency-review", "python-version-smoke"}), False) <= 24


def test_dependabot_groups_weekly_version_minor_and_patch_updates(root):
    updates = yaml.safe_load((root / ".github/dependabot.yml").read_bytes())["updates"]
    assert {row["package-ecosystem"] for row in updates} == {"github-actions", "pip", "npm", "gomod", "docker"}
    for update in updates:
        assert update["schedule"]["interval"] == "weekly"
        group, = update["groups"].values()
        assert group == {"patterns": ["*"], "update-types": ["minor", "patch"]}


def test_preflight_parses_the_shipped_cutoff_guard(root):
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    steps = jobs["preflight"]["steps"]
    parser = next(index for index, step in enumerate(steps) if step.get("name") == "Check publication guard JavaScript syntax")
    assert steps[parser - 1]["uses"].startswith("actions/setup-node@")
    assert steps[parser]["run"] == "node --check src/baloot_platform/publishing/cutoff_guard.js"
    rendered = next(step for step in steps if step.get("name") == "Check rendered publication guard JavaScript syntax")
    assert rendered["shell"] == "bash"
    assert "render_cutoff_init_script" in rendered["run"]
    assert "sys.stdout.write" in rendered["run"]
    assert rendered["run"].strip().endswith("| node --check")
    assert "if" not in rendered
    assert "if" not in steps[parser]
    assert "preflight" in jobs["ci-gate"]["needs"]

