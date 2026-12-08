from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from urllib.parse import unquote, urlsplit
from zipfile import ZipFile

import yaml
import pytest
from packaging.version import Version

from baloot_platform.version import __version__
from ci import context_budget


FOUNDRY_NPM = "service/foundry_dashboard"
REMOTION_NPM = "video/remotion"


@pytest.mark.parametrize(("filename", "headings"), [
    ("AGENTS.md", {
        "Project facts", "Links", "Product, vision and current goal", "Commands",
        "Project limits", "Coding rules", "Critical paths", "Data safety", "Privacy and public pushes",
    }),
    ("DELIVERY.md", {"CI", "Merge", "Development and staging", "Rollback", "Deviations"}),
    ("DESIGN.md", {"Rendered clips", "Foundry dashboard"}),
])
def test_definition_files_have_required_sections_and_resolvable_links(root, filename, headings):
    document = (root / filename).read_text(encoding="utf-8")
    assert headings <= set(re.findall(r"^## (.+)$", document, re.MULTILINE)), filename
    if filename == "AGENTS.md":
        assert "the code wins" in document
        assert "](DELIVERY.md)" in document and "](DESIGN.md)" in document
        command = re.search(r"`python -m pytest -q (tests/[\w./-]+\.py)`", document)
        assert command and (root / command[1]).is_file(), "Check the focused test command in AGENTS.md"
    elif filename == "DELIVERY.md":
        assert re.fullmatch(r"Follows engineering standard r[1-9]\d*\.", document.splitlines()[0])

    for destination in re.findall(r"\]\(([^)]+)\)", document):
        link = urlsplit(destination)
        if link.scheme or link.netloc:
            continue
        target = (root / (unquote(link.path) or filename)).resolve()
        assert target.is_relative_to(root.resolve()) and target.exists(), f"{filename}: {destination}"
        if not link.fragment:
            continue
        lines = target.read_text(encoding="utf-8").splitlines()
        anchor = unquote(link.fragment)
        line_link = re.fullmatch(r"L([1-9]\d*)(?:-L([1-9]\d*))?", anchor)
        if line_link:
            assert 1 <= int(line_link[1]) <= int(line_link[2] or line_link[1]) <= len(lines), destination
        else:
            anchors = {
                re.sub(r"[^\w -]", "", line.lstrip("# ").lower()).replace(" ", "-")
                for line in lines if re.match(r"^#{1,6} ", line)
            }
            assert anchor in anchors, f"{filename}: {destination}"


def test_agent_context_budget_matches_utf8_bytes(root):
    for path in context_budget.CONTEXT_FILES:
        assert (root / path).is_file() and not (root / path).is_symlink(), path
    assert (root / "CLAUDE.md").read_bytes() == b"@AGENTS.md\n"
    actual = context_budget.utf8_sizes(lambda path: (root / path).read_bytes())
    assert json.loads((root / context_budget.BUDGET).read_bytes()) == actual, (
        f"Update {context_budget.BUDGET} to {actual}"
    )


@pytest.mark.parametrize(("before", "after", "labels", "rejected"), [
    ("aaa", "aa", [], False),
    ("aaa", "aaa", [], False),
    ("a", "é", [], True),
    ("a", "é", ["context-increase-other"], True),
    ("a", "é", ["context-increase"], False),
])
def test_pr_context_budget_uses_git_blobs_and_exact_label(before, after, labels, rejected):
    base, checkout, head = "a" * 40, "b" * 40, "c" * 40
    event = {
        "number": 17,
        "base": {"sha": base}, "head": {"sha": head},
        "labels": [{"name": "context-increase"}],
    }
    live = {
        **event, "state": "open",
        "labels": [{"name": label} for label in labels],
    }

    def read_git(*args):
        return {
            ("rev-list", "--parents", "-n", "1", "HEAD"): f"{checkout} {base} {head}\n".encode(),
            ("show", f"{base}:AGENTS.md"): before.encode("utf-8"),
            ("show", f"{checkout}:AGENTS.md"): after.encode("utf-8"),
            ("show", f"{base}:CLAUDE.md"): b"@AGENTS.md\n",
            ("show", f"{checkout}:CLAUDE.md"): b"@AGENTS.md\n",
        }[args]

    if rejected:
        with pytest.raises(ValueError, match="grew from 12 to 13 UTF-8 bytes"):
            context_budget.check_pr_growth(event, live, read_git)
    else:
        context_budget.check_pr_growth(event, live, read_git)

    live["head"] = {"sha": "d" * 40}
    with pytest.raises(ValueError, match="Live PR labels are unavailable or do not match"):
        context_budget.check_pr_growth(event, live, read_git)

    event["base"] = {"sha": "d" * 40}
    with pytest.raises(ValueError, match="does not match the PR event base"):
        context_budget.check_pr_growth(event, live, read_git)


def test_agent_context_budget_is_required_and_reruns_on_label_edits(root):
    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())
    assert {"labeled", "unlabeled"} <= set(workflow[True]["pull_request"]["types"])
    jobs = workflow["jobs"]
    assert {"plan", "preflight"} <= set(jobs["ci-gate"]["needs"])
    steps = jobs["ci-gate"]["steps"]
    assert steps[0]["with"]["fetch-depth"] >= 2
    assert steps[1]["name"] == "Check PR context budget and format from the verified base"
    assert steps[1]["if"] == "github.event_name == 'pull_request'"
    assert any("tests/test_repository_structure.py" in step.get("run", "")
               for step in jobs["preflight"]["steps"])


@pytest.mark.parametrize(("base_state", "growth"), [
    ("installed", True), ("uninstalled", True), ("uninstalled", False),
    ("partial", False), ("tampered", False),
])
def test_pr_gate_uses_base_code_and_live_metadata(root, tmp_path, base_state, growth):
    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())
    step = next(step for step in workflow["jobs"]["ci-gate"]["steps"]
                if step.get("name") == "Check PR context budget and format from the verified base")
    checkout = tmp_path / "checkout"
    checkout.mkdir()

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=checkout, text=True, timeout=10).strip()

    git("init", "-q", "-b", "main", "--template=")
    git("config", "user.name", "CI context fixture")
    git("config", "user.email", "ci-fixture@users.noreply.github.com")
    (checkout / "ci").mkdir()
    base_files = ["critical_review.py"]
    if base_state != "uninstalled":
        base_files.extend(("context_budget.py", "agent-context-budget.json"))
    snapshot_path = Path("ci/vendor/pr_metadata")
    if base_state in {"installed", "tampered"}:
        base_files.append("pr_format_check.py")
        shutil.copytree(root / snapshot_path, checkout / snapshot_path)
    if base_state == "tampered":
        (checkout / snapshot_path / "standard_checks.py").write_text(
            'raise SystemExit("Selected PR code")\n', encoding="utf-8",
        )
    for filename in base_files:
        shutil.copyfile(root / "ci" / filename, checkout / "ci" / filename)
    (checkout / "AGENTS.md").write_text("a", encoding="utf-8")
    (checkout / "CLAUDE.md").write_text("@AGENTS.md\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "Base context")
    base = git("rev-parse", "HEAD")

    git("switch", "-qc", "pr")
    if growth:
        (checkout / "AGENTS.md").write_text("é", encoding="utf-8")
    for filename in ("context_budget.py", "critical_review.py", "pr_format_check.py"):
        (checkout / "ci" / filename).write_text('raise SystemExit("Selected PR code")\n', encoding="utf-8")
    if base_state in {"installed", "tampered"}:
        (checkout / snapshot_path / "pr_format_check.py").write_text(
            'raise SystemExit("Selected PR code")\n', encoding="utf-8",
        )
    git("add", ".")
    git("commit", "-qm", "Proposed context")
    head = git("rev-parse", "HEAD")
    git("switch", "-q", "main")
    git("merge", "-q", "--no-ff", "pr", "-m", "PR merge")

    live = {
        "number": 17, "state": "open", "base": {"sha": base}, "head": {"sha": head},
        "labels": [{"name": "context-increase"}],
        "title": "Update context guide", "user": {"login": "fixture"},
        "body": "Closes #17\n\nWhat: Update the guide.\nWhy: Add context.\nTest: Preflight.\nChangelog: none",
    }
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": live}), encoding="utf-8")
    snapshot = tmp_path / "live.json"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(
        '#!/bin/sh\n[ "$1" = api ] && [ "$2" = repos/example/project/pulls/17 ] || exit 2\n'
        'cat "$TEST_LIVE_PR"\n',
        encoding="utf-8",
    )
    gh.chmod(0o755)
    env = {
        **os.environ, "PATH": os.pathsep.join((str(bin_dir), str(Path(sys.executable).parent), os.environ["PATH"])),
        "RUNNER_TEMP": str(tmp_path), "GITHUB_EVENT_PATH": str(event), "GITHUB_REPOSITORY": "example/project",
        "GITHUB_SHA": git("rev-parse", "HEAD"), "PR_BASE": base, "PR_HEAD": head, "PR_NUMBER": "17",
        "TEST_LIVE_PR": str(snapshot), "PYTHONPATH": str(checkout),
    }

    def run_step():
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", step["run"]],
            cwd=checkout, env=env, text=True, capture_output=True, timeout=15,
        )
        assert "Selected PR code" not in result.stdout + result.stderr
        return result

    snapshot.write_text(json.dumps(live), encoding="utf-8")
    first = run_step()
    if base_state == "partial":
        assert first.returncode == 1
        assert "incomplete PR admission check installation" in first.stdout
        return
    if base_state == "tampered":
        assert first.returncode == 1
        assert "standard_checks.py: FAILED" in first.stdout
        return
    if base_state == "uninstalled" and growth:
        assert first.returncode == 1
        assert "must be installed on the base before changing the measured files" in first.stdout
        return
    assert first.returncode == 0, first.stdout + first.stderr
    if base_state == "installed":
        live["labels"] = []
        snapshot.write_text(json.dumps(live), encoding="utf-8")
        removed = run_step()
        assert removed.returncode == 1
        assert "Agent context grew from 12 to 13 UTF-8 bytes" in removed.stderr
        live["labels"] = [{"name": "context-increase"}]
        live["body"] = "The live body is missing the required fields."
        snapshot.write_text(json.dumps(live), encoding="utf-8")
        edited = run_step()
        assert edited.returncode == 1
        assert "What:" in edited.stderr
        live["head"] = {"sha": "f" * 40}
        snapshot.write_text(json.dumps(live), encoding="utf-8")
        moved = run_step()
        assert moved.returncode == 1
        assert "Live PR labels are unavailable or do not match" in moved.stdout
    snapshot.unlink()
    assert run_step().returncode != 0


def test_configuration_revision_tables_are_owned_by_the_store(root):
    package = root / "src" / "baloot_platform"
    store = package / "configuration" / "store.py"
    issuer_migration = package / "security" / "oidc_migration.py"
    offenders = []
    for source in package.rglob("*.py"):
        if source == store:
            continue
        text = source.read_text(encoding="utf-8").casefold()
        if source == issuer_migration:
            text = text.replace("lock table configuration.profile_revisions,", "")
            text = text.replace("row_security_active('configuration.profile_revisions')", "")
        if any(table in text for table in (
            "configuration_profile_revisions", "configuration.profile_revisions",
            "configuration_events", "configuration.events",
        )):
            offenders.append(source.relative_to(package).as_posix())
    assert not offenders, f"Read configuration revisions and audit through the store: {offenders}"


def test_npm_notices_match_lockfiles(root: Path) -> None:
    subprocess.run(
        [sys.executable, "scripts/generate_supply_chain.py", "--notices", "--check"],
        cwd=root,
        check=True,
        timeout=10,
    )


def test_npm_notices_check_rejects_a_hand_edited_row(root: Path, tmp_path: Path) -> None:
    generator = Path("scripts/generate_supply_chain.py")
    package = Path("src/baloot_platform")
    lockfiles = [package / name / "package-lock.json" for name in (FOUNDRY_NPM, REMOTION_NPM)]
    for relative in (generator, *lockfiles):
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / relative, target)

    notices = Path("THIRD-PARTY-NOTICES")
    heading = "\nNPM LOCKFILE LICENCE METADATA\n"
    header = "Columns: component | version | declared licence | source\n"
    before, generated = (root / notices).read_text(encoding="utf-8").split(heading, 1)
    preamble, rows = generated.split(header, 1)
    first, remaining = rows.split("\n", 1)
    edited = f"{before}{heading}{preamble}{header}{first} (hand edited)\n{remaining}".encode("utf-8")
    target = tmp_path / notices
    target.write_bytes(edited)

    result = subprocess.run(
        [sys.executable, str(generator), "--notices", "--check"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert result.returncode == 1
    assert "THIRD-PARTY-NOTICES differs from the npm locks." in result.stderr
    assert target.read_bytes() == edited


@pytest.mark.parametrize(
    ("package_dir", "dependency", "first_patched"),
    [
        (FOUNDRY_NPM, "js-yaml", "4.3.2"),  # GHSA-2883-xcg3-v3hh
        (FOUNDRY_NPM, "@vitest/mocker", "4.1.12"),  # GHSA-qxg6-89mg-rqv8
        (FOUNDRY_NPM, "playwright", "1.55.1"),  # GHSA-7mvr-c777-76hp
        (FOUNDRY_NPM, "source-map-js", "1.2.2"),  # GHSA-68fv-2mgg-jv7q
        (FOUNDRY_NPM, "vite", "8.2.4"),  # GHSA-587h-7wmj-h5pm
        (FOUNDRY_NPM, "vitest", "4.1.11"),  # GHSA-82fw-gwwq-j7x9
        (REMOTION_NPM, "fast-uri", "3.1.9"),  # GHSA-w74x-v6f9-j3xg
        (REMOTION_NPM, "postcss-selector-parser", "7.1.6"),  # GHSA-rj75-hqrm-r3gf
        (REMOTION_NPM, "source-map-js", "1.2.2"),  # GHSA-68fv-2mgg-jv7q
        (REMOTION_NPM, "zod", "4.6.6"),  # GHSA-mrhx-c7xc-m3w5
    ],
)
def test_npm_lockfiles_keep_security_fixes(root, package_dir, dependency, first_patched):
    lockfile = root / "src/baloot_platform" / package_dir / "package-lock.json"
    packages = json.loads(lockfile.read_bytes())["packages"]
    package_path = f"node_modules/{dependency}"
    versions = {
        Version(entry["version"])
        for path, entry in packages.items()
        if path == package_path or path.endswith(f"/{package_path}")
    }
    vulnerable = sorted(version for version in versions if version < Version(first_patched))
    assert not vulnerable, (
        f"{dependency} needs at least {first_patched}: {vulnerable}"
    )


def test_runtime_and_build_directories_are_not_tracked(root: Path) -> None:
    tracked = subprocess.run(
        ["git", "ls-files"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    forbidden = (
        ".release-runtime/",
        ".pytest_cache/",
        ".ruff_cache/",
        "build/",
        "dist/",
    )

    assert not [path for path in tracked if path.startswith(forbidden)]


def test_workspace_root_is_the_repository_root(root: Path) -> None:
    git_root = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    assert Path(git_root).resolve() == root.resolve()
    assert not (root / "deliveries").exists()


def test_localization_history_receipt_copies_are_marked_generated(root: Path) -> None:
    receipt = "54c66cf722210dbbc72ff2c552597c4f2c039419be7165f0be41c099ab23a582.json"
    generated = f"generated/localization-history/{receipt}"
    paths = (generated, f"src/baloot_platform/resources/{generated}")
    attributes = subprocess.check_output(
        ["git", "check-attr", "linguist-generated", "--", *paths],
        cwd=root,
        text=True,
        timeout=10,
    ).splitlines()
    assert attributes == [f"{path}: linguist-generated: set" for path in paths]


def test_active_engine_video_surfaces_use_responsibility_names(root: Path) -> None:
    required = (
        "src/baloot_platform/benchmark/strength.py",
        "src/baloot_platform/video/remotion_renderer.py",
        "src/baloot_platform/video/render_bundle.py",
        "src/baloot_platform/video/scene.py",
        "src/baloot_platform/video/scene_adapter.py",
        "scripts/render_release.py",
        "scripts/check_release_readiness.py",
        "configs/video/premium.yaml",
    )

    assert all((root / relative).is_file() for relative in required)


def test_obsolete_pillow_renderer_chain_is_absent(root: Path) -> None:
    obsolete = (
        "src/baloot_platform/video/premium.py",
        "src/baloot_platform/video/premium_v8.py",
        "src/baloot_platform/video/premium_v9.py",
        "src/baloot_platform/video/premium_v10.py",
        "src/baloot_platform/video/premium_sakka_v12.py",
        "src/baloot_platform/video/premium_shared_v13.py",
        "src/baloot_platform/video/premium_natural_v14.py",
        "src/baloot_platform/video/premium_authentic_v15.py",
        "src/baloot_platform/video/flagship.py",
        "src/baloot_platform/video/match.py",
        "src/baloot_platform/video/bid.py",
    )

    assert not [relative for relative in obsolete if (root / relative).exists()]


def test_verifier_container_uses_current_responsibility_entrypoint(root: Path) -> None:
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    assert 'CMD ["python", "scripts/verifier_preflight.py"]' in dockerfile
    assert (root / "scripts/verifier_preflight.py").is_file()
    assert sorted(
        path.name for path in (root / "configs/video").glob("premium*.yaml")
    ) == ["premium.yaml"]
    assert sorted(
        path.name
        for path in (root / "src/baloot_platform/resources/configs/video").glob(
            "premium*.yaml"
        )
    ) == ["premium.yaml"]


def test_ci_shards_receive_builds_and_required_node_dependencies(root: Path) -> None:
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    steps = jobs["python-fast-run"]["steps"]
    installs = {step.get("working-directory") for step in steps
                if step.get("run", "").startswith("npm ci ")}
    assert installs == {"src/baloot_platform/service/foundry_dashboard",
                        "src/baloot_platform/video/remotion"}
    assert jobs["python-backend-run"]["steps"] == steps == jobs["python-heavy"]["steps"]
    for name in ("python-backend-run", "python-fast-run", "python-heavy"):
        assert {"plan", "python-wheelhouse", "native-build", "ffmpeg-packages"} <= set(jobs[name]["needs"])
    downloads = {step["with"]["name"] for step in steps if "download-artifact@" in step.get("uses", "")}
    assert downloads == {"python-runtime-${{ matrix.python }}", "native-release-library",
                         "ffmpeg-debs-6.1.1-3ubuntu5"}
    assert all(step.get("with", {}).get("digest-mismatch") == "error" for step in steps
               if "download-artifact@" in step.get("uses", ""))
    foundry = jobs["foundry"]["steps"]
    assert any(step.get("run", "").startswith("npm run test:research -- ") for step in foundry)
    e2e, = (step for step in foundry if step.get("run", "").startswith("npm run test:operator-e2e -- "))
    output_dir = e2e["env"]["BALOOT_OPERATOR_E2E_OUTPUT_DIR"]
    dashboard = e2e.get("working-directory", jobs["foundry"]["defaults"]["run"]["working-directory"])
    config = (root / dashboard / "e2e/playwright.config.cjs").read_text(encoding="utf-8")
    assert "\n  outputDir: resolve(root, process.env.BALOOT_OPERATOR_E2E_OUTPUT_DIR ||" in config
    assert "\n    trace: 'retain-on-failure'," in config
    receipts, = (step for step in foundry if step.get("with", {}).get("name") == "foundry-test-receipts")
    assert f"{output_dir}/**/audit-*.png" in receipts["with"]["path"].splitlines()
    diagnostics, = (step for step in foundry
                    if step.get("with", {}).get("name") == "foundry-playwright-failure-diagnostics")
    assert diagnostics["with"]["path"] == output_dir
    assert diagnostics["with"]["if-no-files-found"] == "ignore"
    assert diagnostics["with"]["retention-days"] == 7
    assert diagnostics["if"] == f"${{{{ !cancelled() && steps.{e2e['id']}.outcome == 'failure' }}}}"
    assert installs <= {step.get("working-directory") for step in foundry
                        if step.get("run", "").startswith("npm ci ")}
    assert jobs["media-render"]["strategy"]["matrix"]["shard"] == ["flagship", "decision", "companion", "parity"]
    assert jobs["media-release-smoke"]["needs"] == ["plan", "media-render"]
    assert any(step.get("name") == "Verify governed font hashes" for step in jobs["media-inputs"]["steps"])


def test_full_ci_reuses_only_the_run_local_installed_python_runtime(root: Path) -> None:
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    for name in ("foundry", "python-fast-run", "python-backend-run", "python-heavy",
                 "media-inputs", "media-render", "media-release-smoke"):
        steps = jobs[name]["steps"]
        index, = (i for i, step in enumerate(steps) if step.get("with", {}).get("name", "").startswith("python-runtime-"))
        matrix = name.startswith("python-")
        version = "${{ matrix.python }}" if matrix else "3.13"
        assert steps[index]["with"] == {
            "name": f"python-runtime-{version}",
            "path": "${{ runner.temp }}",
            "digest-mismatch": "error",
        }
        assert steps[index].get("if") == (None if matrix else "needs.plan.outputs.full == 'true'")
        assert steps[index + 1]["if"] == "needs.plan.outputs.full == 'true'"
        assert steps[index + 1]["name"] == "Activate installed Python runtime"
    upload = jobs["python-wheelhouse"]["steps"][-1]["with"]
    assert upload["name"] == "python-runtime-${{ matrix.python }}"
    assert upload["path"] == "${{ runner.temp }}/python-runtime.tar.gz"


def test_ci_runtime_installs_project_wheel_with_checkout_metadata_on_pythonpath(root: Path, tmp_path: Path) -> None:
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    build = next(step["run"] for step in jobs["python-wheelhouse"]["steps"]
                 if step.get("name") == "Build wheels and install the run-local Python runtime")
    install, verify, archive = build.splitlines()[-3:]
    assert "python-runtime.tar.gz" in archive
    _, *install_args, wheel_glob = shlex.split(install)
    _, *verify_args = shlex.split(verify)
    assert wheel_glob == "$RUNNER_TEMP/wheelhouse/*.whl"
    assert "--no-index" in install_args

    source = tmp_path / "src"
    egg = source / "baloot_platform.egg-info"
    egg.mkdir(parents=True)
    metadata = "Metadata-Version: 2.1\nName: baloot-platform\nVersion: 1.2.3\n"
    (egg / "PKG-INFO").write_text(metadata, encoding="utf-8")
    wheel = tmp_path / "baloot_platform-1.2.3-py3-none-any.whl"
    dist = "baloot_platform-1.2.3.dist-info"
    with ZipFile(wheel, "w") as archive:
        archive.writestr(f"{dist}/METADATA", metadata)
        archive.writestr(f"{dist}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        archive.writestr(f"{dist}/RECORD", "")

    runtime = tmp_path / "ci-venv"
    subprocess.run([sys.executable, "-I", "-m", "venv", str(runtime)], check=True, timeout=60)
    python = runtime / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    env = {**os.environ, "PYTHONPATH": str(source), "PIP_CONFIG_FILE": os.devnull,
           "PIP_DISABLE_PIP_VERSION_CHECK": "1"}
    missing = subprocess.run([python, *verify_args], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10)
    assert missing.returncode and "PackageNotFoundError" in missing.stderr
    installed = subprocess.run([python, *install_args, wheel], cwd=tmp_path, env=env,
                               capture_output=True, text=True, timeout=30)
    assert installed.returncode == 0, installed.stdout + installed.stderr
    verified = subprocess.run([python, *verify_args], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10)
    assert verified.returncode == 0, installed.stdout + verified.stderr
    assert verified.stdout.strip() == "1.2.3"


def test_workflows_use_node24_artifact_upload_action(root: Path) -> None:
    workflows = (root / ".github/workflows").glob("*.yml")
    sources = [path.read_text(encoding="utf-8") for path in workflows]
    uploads = [step["uses"] for source in sources
               for job in yaml.safe_load(source)["jobs"].values() for step in job.get("steps", ())
               if step.get("uses", "").startswith("actions/upload-artifact")]
    approved = {"actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9"}  # Node 24, v7.0.2
    assert uploads and set(uploads) <= approved


def test_upload_action_check_rejects_unapproved_sha_and_tags(tmp_path: Path) -> None:
    workflows = tmp_path / ".github/workflows"
    workflows.mkdir(parents=True)
    workflow = workflows / "probe.yml"
    for ref in ("0" * 40, "65c4c4a1ddee5b72f698fdd19549f0f0fb45cf08",
                "ea165f8d65b6e75b540449e92b4886f43607fa02", "v7"):
        workflow.write_text(f"jobs:\n  probe:\n    steps:\n      - uses: actions/upload-artifact@{ref}\n")
        with pytest.raises(AssertionError):
            test_workflows_use_node24_artifact_upload_action(tmp_path)


def test_workflows_pin_artifact_downloads(root: Path) -> None:
    downloads = [step["uses"] for path in (root / ".github/workflows").glob("*.yml")
                 for job in yaml.safe_load(path.read_text())["jobs"].values()
                 for step in job.get("steps", ()) if step.get("uses", "").startswith("actions/download-artifact@")]
    assert downloads and set(downloads) == {
        "actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333"  # Node 24, v8.0.2
    }


def test_package_and_openapi_share_the_authoritative_version(root: Path) -> None:
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    openapi = json.loads((root / "api/openapi.json").read_text(encoding="utf-8"))
    assert {
        pyproject["project"]["version"],
        openapi["info"]["version"],
    } == {__version__}
