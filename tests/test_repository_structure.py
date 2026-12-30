from __future__ import annotations

import ast
from functools import cache
from hashlib import sha256
from importlib.util import resolve_name
import json
import os
import re
import shlex
import shutil
import subprocess
import symtable
import sys
import tomllib
from pathlib import Path
from zipfile import ZipFile

import yaml
import pytest
from packaging.version import Version

from baloot_platform.version import __version__
from scripts import render_kickoff


FOUNDRY_NPM = "service/foundry_dashboard"
REMOTION_NPM = "video/remotion"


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


def _tracked_files(root):
    return set(subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
    ).stdout.rstrip("\0").split("\0"))


def test_runtime_and_build_directories_are_not_tracked(root: Path) -> None:
    tracked = _tracked_files(root)
    forbidden = (
        ".release-runtime/",
        ".pytest_cache/",
        ".ruff_cache/",
        "build/",
        "dist/",
    )

    assert not [path for path in tracked if path.startswith(forbidden)]


def _checkout_imports(root, tracked, entries):
    modules = {
        path.removeprefix("src/").removesuffix(".py").removesuffix("/__init__").replace("/", "."): path
        for path in tracked if path.endswith(".py")
    }
    local_roots = {"baloot_platform", "scripts"}
    packages = {name for name, path in modules.items() if path.endswith("/__init__.py")}
    for name in modules:
        parent = name.rpartition(".")[0]
        while parent:
            packages.add(parent)
            parent = parent.rpartition(".")[0]

    @cache
    def package_exports(package):
        path = modules.get(package)
        if path is None:
            return {}
        source = (root / path).read_text(encoding="utf-8")
        symbols = symtable.symtable(source, path, "exec").get_symbols()
        exports = {
            symbol.get_name(): None
            for symbol in symbols if symbol.is_assigned() or symbol.is_imported()
        }
        # Lazy packages declare the destination modules in literal export tables.
        for statement in ast.parse(source, filename=path).body:
            if not isinstance(statement, ast.Assign) or len(statement.targets) != 1:
                continue
            export_table = getattr(statement.targets[0], "id", None)
            if export_table == "_EXPORT_GROUPS":
                for module, names in ast.literal_eval(statement.value).items():
                    module = module if module.partition(".")[0] in local_roots else f"{package}.{module}"
                    exports.update(dict.fromkeys(names, module))
            elif export_table == "_EXPORTS":
                for name, (module, _) in ast.literal_eval(statement.value).items():
                    exports[name] = resolve_name(module, package)
        return exports

    pending = set(entries)
    visited = set()

    def follow(name, importer):
        if name.partition(".")[0] not in local_roots:
            return
        assert name in modules or name in packages, f"{importer}: unresolved local import {name}"
        while name:
            if name in modules:
                pending.add(modules[name])
            name = name.rpartition(".")[0]

    while pending:
        path = pending.pop()
        if path in visited:
            continue
        visited.add(path)
        module = path.removeprefix("src/").removesuffix(".py").replace("/", ".")
        package = module.removesuffix(".__init__") if path.endswith("/__init__.py") else module.rpartition(".")[0]
        for node in ast.walk(ast.parse((root / path).read_bytes(), filename=path)):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    follow(alias.name, path)
            elif isinstance(node, ast.ImportFrom):
                name = node.module or ""
                if node.level:
                    name = resolve_name("." * node.level + name, package)
                follow(name, path)
                if name not in packages or name.partition(".")[0] not in local_roots:
                    continue
                for alias in node.names:
                    member = f"{name}.{alias.name}"
                    if member in modules or member in packages:
                        follow(member, path)
                    elif alias.name == "*":
                        for target in package_exports(name).values():
                            if target is not None:
                                follow(target, path)
                    else:
                        exports = package_exports(name)
                        assert alias.name in exports, f"{path}: unresolved local import {member}"
                        target = exports[alias.name]
                        if target is not None:
                            follow(target, path)
            elif isinstance(node, ast.Call) and node.args:
                function = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
                argument = node.args[0]
                if function in {"__import__", "import_module"} and isinstance(argument, ast.Constant):
                    if isinstance(argument.value, str):
                        follow(resolve_name(argument.value, package), path)
    return visited


def _projection_source_files(root):
    if (root / ".git").exists():
        return _tracked_files(root)
    manifest = root / "release/source-manifest.json"
    if manifest.is_file():
        return set(json.loads(manifest.read_bytes())["files"])
    # The verifier image can also be built from source without an archive manifest.
    sources = set()
    for directory in ("scripts", "src", "assets", "native"):
        for current, subdirs, files in os.walk(root / directory):
            subdirs[:] = [name for name in subdirs if name not in {"node_modules", "__pycache__"}]
            prefix = Path(current).relative_to(root)
            sources.update((prefix / name).as_posix() for name in files)
    return sources


def test_nightly_pickup_retains_the_renderer_picker_and_gate_imports(root):
    tracked = _projection_source_files(root)
    entries = {
        "scripts/build_nightly_shadow_day.py",
        "scripts/nightly_candidates.py",
        "scripts/pick_nightly_candidates.py",
        "scripts/render_kickoff.py",
        "scripts/render_research_notice.py",
        "scripts/viewer_seat_proof.py",
        "src/baloot_platform/research/slot_sequencer.py",
    }
    imports = _checkout_imports(root, tracked, entries)
    # The Remotion working tree, public assets, and the native configure tree
    # participate independently of the Python import graph.
    inputs = imports | {
        path for path in tracked
        if path.startswith(("assets/", "native/", "src/baloot_platform/video/remotion/"))
    }
    inputs.update({"scripts/render-kickoff.json", "scripts/render-kickoff.schema.json"})
    exclusions = render_kickoff.load_policy()["nightlyExcludedPaths"]
    blocked = sorted(path for path in inputs if render_kickoff.source_path_is_excluded(path, exclusions))
    assert not blocked, f"nightlyExcludedPaths removes producing inputs: {blocked}"


@pytest.mark.parametrize("layout", ["archive", "verifier-image"])
def test_nightly_source_inventory_works_without_git(tmp_path, monkeypatch, layout):
    source = tmp_path / "src/baloot_platform/video/remotion/tsconfig.json"
    source.parent.mkdir(parents=True)
    source.write_text("{}", encoding="utf-8")
    generated = source.parent / "node_modules/dependency/index.js"
    generated.parent.mkdir(parents=True)
    generated.write_text("", encoding="utf-8")
    relative = source.relative_to(tmp_path).as_posix()
    if layout == "archive":
        manifest = tmp_path / "release/source-manifest.json"
        manifest.parent.mkdir()
        manifest.write_text(json.dumps({"files": {relative: {}}}), encoding="utf-8")

    def unexpected_git(*args, **kwargs):
        pytest.fail("source-only verification must work without Git metadata")

    monkeypatch.setattr(subprocess, "run", unexpected_git)
    assert _projection_source_files(tmp_path) == {relative}


@pytest.mark.parametrize("layout", ["archive", "verifier-image"])
@pytest.mark.parametrize("statement", [
    "from baloot_platform.video.encoded_audio_diagnostics import diagnostics",
    "from baloot_platform.video import encoded_audio_diagnostics",
])
def test_nightly_source_inventory_rejects_missing_local_module(tmp_path, layout, statement):
    paths = {
        "scripts/nightly_candidates.py": statement,
        "src/baloot_platform/__init__.py": "",
        "src/baloot_platform/video/__init__.py": "",
    }
    for relative, text in paths.items():
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    if layout == "archive":
        manifest = tmp_path / "release/source-manifest.json"
        manifest.parent.mkdir()
        manifest.write_text(json.dumps({"files": dict.fromkeys(paths, {})}), encoding="utf-8")
    with pytest.raises(AssertionError, match=r"unresolved local import baloot_platform\.video\.encoded_audio_diagnostics"):
        _checkout_imports(tmp_path, _projection_source_files(tmp_path), {"scripts/nightly_candidates.py"})


def test_nightly_render_uses_verified_tsconfig(root):
    renderer = root / "src/baloot_platform/video/remotion/scripts/render-decision-clip.mjs"
    source = renderer.read_text(encoding="utf-8")
    assert "webpackOverride: runtimeRoot ? verifiedTypeScriptOverride(rendererRoot) : undefined," in source


def test_windows_archive_keeps_portable_nightly_inventory_checks(root):
    skips = (root / "ci/expected-archive-windows-pytest-skips.txt").read_text(encoding="utf-8")
    assert "test_nightly_projection_rejects_portable_inventory_drift" not in skips
    for case in ("missing", "extra"):
        assert f"test_nightly_projection_rejects_inventory_drift[{case}]" not in skips


def test_nightly_workflow_retains_executed_paths_and_projects_producers(root):
    exclusions = render_kickoff.load_policy()["nightlyExcludedPaths"]
    pending = {".github/workflows/nightly-candidates.yml"}
    workflows = set()
    while pending:
        workflow = pending.pop()
        if workflow in workflows:
            continue
        workflows.add(workflow)
        jobs = yaml.safe_load((root / workflow).read_bytes())["jobs"]
        for name, job in jobs.items():
            if "uses" in job:
                pending.add(job["uses"].removeprefix("./"))
                continue
            steps = job["steps"]
            projection = next(
                index for index, step in enumerate(steps)
                if " project-nightly " in step.get("run", "")
            )
            checkout, = [
                index for index, step in enumerate(steps)
                if step.get("uses", "").startswith("actions/checkout@")
            ]
            assert checkout < projection
            projector = steps[projection]["run"]
            assert 'git --no-replace-objects show "$GITHUB_SHA:scripts/render_kickoff.py"' in projector
            assert 'project-nightly "$GITHUB_SHA" "$GITHUB_WORKSPACE" "$GITHUB_OUTPUT"' in projector
            source_outputs = steps[projection]["id"]
            for index, step in enumerate(steps):
                run = step.get("run", "")
                working_directory = step.get("working-directory", ".").removeprefix("./")
                paths = re.findall(r"(?<![\w./-])(?:\./)?(?:native/)?tests/[\w./-]+", run)
                modules = re.findall(r"(?<![\w-])-m\s+((?:tests|native\.tests)\.[\w.]+)", run)
                paths.extend(module.replace(".", "/") + ".py" for module in modules)
                if re.search(r"\b(?:pytest|unittest|tox)\b", run):
                    assert paths, f"Declare test targets literally in {workflow}:{name}"
                if paths or any(command in run for command in ("install-nightly-dependencies", "npm ci", "cmake ", "scripts/")):
                    assert index >= projection, f"Project the checkout before {workflow}:{name} consumes it"
                if "scripts/nightly_candidates.py" in run:
                    assert '--source "$GITHUB_SHA"' in run
                if "scripts/viewer_seat_proof.py" in run:
                    assert '--projected-source "$GITHUB_SHA"' in run
                if any(command in run for command in (
                    "install-nightly-dependencies", "cmake ", "scripts/nightly_candidates.py", "scripts/viewer_seat_proof.py",
                )):
                    assert 'cd "$SOURCE_ROOT"' in run
                    assert step["env"]["SOURCE_ROOT"] == f"${{{{ steps.{source_outputs}.outputs.source }}}}"
                if "scripts/nightly_candidates.py" in run or "scripts/viewer_seat_proof.py" in run:
                    assert '--source-projection "$SOURCE_MANIFEST" "$SOURCE_MANIFEST_SHA256"' in run
                    assert step["env"]["SOURCE_MANIFEST"] == f"${{{{ steps.{source_outputs}.outputs.manifest }}}}"
                    assert step["env"]["SOURCE_MANIFEST_SHA256"] == f"${{{{ steps.{source_outputs}.outputs.sha256 }}}}"
                assert not [
                    path for path in (working_directory, *(path.removeprefix("./") for path in paths))
                    if render_kickoff.source_path_is_excluded(path, exclusions)
                ], (workflow, name)


@pytest.mark.parametrize(("path", "excluded"), [
    ("DESIGN.md", True),
    ("src/baloot_platform/service/foundry_dashboard/e2e/foundry_ortools_operator.spec.ts", True),
    ("tests/test_research_scenario_v4.py", True),
    ("src/baloot_platform/service/foundry_dashboard/.gitattributes", False),
    (".gitattributes", False),
    ("src/.gitattributes", False),
    ("tests/.gitattributes", False),
    ("native/tests/native_tests.cpp", False),
    ("assets/audio/voice_packs/ar_sa_baloot_v2_smooth/manifest.json", False),
    ("docs/nightly_defaults.json", False),
    ("tests/fixtures/nightly-input.json", False),
    ("scripts/render-kickoff.json", False),
    ("new-producer-input.json", False),
])
def test_nightly_projection_exclusions_are_explicit(path, excluded):
    paths = render_kickoff.load_policy()["nightlyExcludedPaths"]
    assert render_kickoff.source_path_is_excluded(path, paths) is excluded


def _make_nightly_source_fixture(checkout, files):
    for relative, contents in files.items():
        target = checkout / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(contents, encoding="utf-8")
    scripts = checkout / "scripts"
    scripts.mkdir()
    for path in (render_kickoff.POLICY, render_kickoff.POLICY_SCHEMA):
        (scripts / path.name).write_bytes(path.read_bytes())

    def git(*args):
        return render_kickoff.git(checkout, *args, timeout=10)

    git("init", "--quiet", "--template=")
    git("add", "--", ".")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Synthetic checkout")
    return git


@pytest.mark.skipif(os.name == "nt", reason="the nightly export requires full POSIX file modes")
def test_nightly_export_uses_raw_blobs_for_attributed_files(tmp_path):
    checkout = tmp_path / "checkout"
    relative = "run.ps1"
    text = "Write-Output 'synthetic fixture'\n"
    git = _make_nightly_source_fixture(checkout, {
        ".gitattributes": "*.ps1 text eol=crlf\n",
        relative: text,
    })
    head = git("rev-parse", "HEAD")
    tree_blob = git("rev-parse", f"HEAD:{relative}")
    projected = tmp_path / "source"
    manifest = tmp_path / "manifest.json"
    render_kickoff.project_nightly_checkout(head, manifest, checkout, projected)
    assert (projected / relative).read_bytes() == text.encode("utf-8")
    assert json.loads(manifest.read_bytes())["files"][relative] == ["100644", tree_blob]


@pytest.mark.skipif(os.name == "nt", reason="the nightly export requires full POSIX file modes")
def test_nightly_export_matches_the_current_git_tree(root, tmp_path):
    head, tree = render_kickoff.git(root, "rev-parse", "HEAD", "HEAD^{tree}", timeout=10).splitlines()
    manifest = tmp_path / "manifest.json"
    projected = tmp_path / "source"
    digest = render_kickoff.project_nightly_checkout(head, manifest, root, projected)
    assert render_kickoff.verify_projected_source(projected, head, manifest, digest) == tree


@pytest.mark.skipif(os.name == "nt", reason="the nightly export requires full POSIX file modes")
def test_nightly_checkout_projection_preserves_runtime_reads(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    projected = tmp_path / "source"
    files = {
        "DESIGN.md": "design documentation",
        "docs/ENGINE_GUIDE_AR.md": "engine documentation",
        "docs/nightly_defaults.json": "{}",
        "tests/test_unit.py": "# repository test",
        "tests/.gitattributes": "*.txt text",
        "tests/fixtures/nightly-input.json": "{}",
        "src/baloot_platform/service/foundry_dashboard/e2e/example.spec.ts": "// dashboard test",
        "native/tests/example.cpp": "// configured by the native build",
        "src/baloot_platform/resources/assets/audio/example/README.md": "packaged documentation",
    }
    git = _make_nightly_source_fixture(checkout, files)
    source, tree = git("rev-parse", "HEAD", "HEAD^{tree}").splitlines()
    assert git("show", "HEAD:docs/ENGINE_GUIDE_AR.md") == files["docs/ENGINE_GUIDE_AR.md"]
    retained = "native/tests/example.cpp"
    git("update-index", "--assume-unchanged", retained)
    (checkout / retained).write_text("// worktree edit hidden from status", encoding="utf-8")
    assert not git("status", "--porcelain")
    manifest = tmp_path / "nightly-source.json"
    digest = render_kickoff.project_nightly_checkout(source, manifest, checkout, projected)
    assert render_kickoff.verify_projected_source(projected, source, manifest, digest) == tree
    with pytest.raises(ValueError, match="must be mounted read-only"):
        render_kickoff.verify_projected_source(projected, source, manifest, digest, read_only=True)
    assert (projected / retained).read_text(encoding="utf-8") == files[retained]
    with pytest.raises(ValueError, match="cannot verify render source with git show"):
        render_kickoff.git(projected, "show", "HEAD:docs/ENGINE_GUIDE_AR.md", timeout=10)
    assert not (projected / ".git").exists()

    # Exercise the actual read operations after applying the same projection
    # used by the producing workflow.
    monkeypatch.chdir(projected)
    exclusions = render_kickoff.load_policy()["nightlyExcludedPaths"]
    for stem, extension, readable in (("nightly", "_defaults.json", True), ("ENGINE", "_GUIDE_AR.md", False)):
        targets = (
            Path(os.path.join("docs", f"{stem}{extension}")),
            Path("docs") / f"{stem}{extension}",
            Path("docs", f"{stem}{extension}"),
        )
        for target in targets:
            if readable:
                assert target.read_text(encoding="utf-8") == "{}"
                assert not render_kickoff.source_path_is_excluded(target.as_posix(), exclusions)
            else:
                with pytest.raises(FileNotFoundError):
                    target.read_text(encoding="utf-8")
    for name in ("DESIGN.md", "tests/test_unit.py", "src/baloot_platform/service/foundry_dashboard/e2e/example.spec.ts"):
        assert not Path(name).exists()
    for name in (
        "tests/.gitattributes", "tests/fixtures/nightly-input.json",
        "native/tests/example.cpp", "src/baloot_platform/resources/assets/audio/example/README.md",
    ):
        assert Path(name).read_text(encoding="utf-8") == files[name]

    retained = Path("native/tests/example.cpp")
    retained.write_text(files[retained.as_posix()] + "\n// edited after projection\n", encoding="utf-8")
    with pytest.raises(ValueError, match="projected source changed"):
        render_kickoff.verify_projected_source(projected, source, manifest, digest)
    manifest.write_bytes(manifest.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="manifest digest mismatch"):
        render_kickoff.verify_projected_source(projected, source, manifest, digest)



@pytest.mark.parametrize(("case", "error"), [
    ("missing", "inventory is missing retained files"),
    ("extra", "inventory has an unexpected path"),
])
def test_nightly_projection_rejects_portable_inventory_drift(tmp_path, case, error):
    projected = tmp_path / "source"
    projected.mkdir()
    if case == "extra":
        (projected / "extra.py").write_text("# unexpected input\n", encoding="utf-8")
    head = "a" * 40
    payload = json.dumps({
        "sourceHead": head,
        "sourceTree": "b" * 40,
        "files": {"producer.py": ["100644", "c" * 40]},
    }).encode("utf-8")
    manifest = tmp_path / "manifest.json"
    manifest.write_bytes(payload)
    with pytest.raises(ValueError, match=error):
        render_kickoff.verify_projected_source(projected, head, manifest, sha256(payload).hexdigest())


@pytest.mark.parametrize("case", ["symlink", "mode"])
@pytest.mark.skipif(os.name == "nt", reason="the nightly export requires full POSIX file modes")
def test_nightly_projection_rejects_inventory_drift(tmp_path, case):
    checkout = tmp_path / "checkout"
    projected = tmp_path / "source"
    git = _make_nightly_source_fixture(checkout, {"producer.py": "original = True\n"})
    head = git("rev-parse", "HEAD")
    manifest = tmp_path / "manifest.json"
    digest = render_kickoff.project_nightly_checkout(head, manifest, checkout, projected)
    source_file = projected / "producer.py"
    if case == "symlink":
        (projected / "link.py").symlink_to(source_file)
    else:
        source_file.chmod(0o654)
    with pytest.raises(ValueError, match="projected source (inventory|mode)"):
        render_kickoff.verify_projected_source(projected, head, manifest, digest)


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


def test_python_ci_shards_keep_frontend_dependencies_out_of_python_jobs(root: Path) -> None:
    jobs = yaml.safe_load((root / ".github/workflows/ci.yml").read_bytes())["jobs"]
    steps = jobs["python-fast-run"]["steps"]
    installs = {step.get("working-directory") for step in steps
                if step.get("run", "").startswith("npm ci ")}
    assert not installs
    assert not any(step.get("uses", "").startswith("actions/setup-node@") for step in steps)
    assert not any("npm" in step.get("run", "") for step in steps)
    affected_steps = jobs["python-affected"]["steps"]
    assert not any(step.get("uses", "").startswith("actions/setup-node@") for step in affected_steps)
    assert not any("npm" in step.get("run", "") for step in affected_steps)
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
    foundry_installs = {step.get("working-directory") for step in foundry
                        if step.get("run", "").startswith("npm ci ")}
    assert foundry_installs == {"src/baloot_platform/service/foundry_dashboard",
                               "src/baloot_platform/video/remotion"}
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
        expected_runtime_if = (
            None if matrix else
            "needs.plan.outputs.full == 'true' || needs.plan.outputs.media_render == 'true'"
        )
        assert steps[index].get("if") == (None if matrix else expected_runtime_if)
        assert steps[index + 1]["if"] == "needs.plan.outputs.full == 'true' || needs.plan.outputs.media_render == 'true'"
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
    subprocess.run(
        [sys.executable, "-I", "-m", "venv", "--without-pip", str(runtime)],
        check=True,
        timeout=60,
    )
    python = runtime / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    env = {**os.environ, "PYTHONPATH": str(source), "PIP_CONFIG_FILE": os.devnull,
           "PIP_DISABLE_PIP_VERSION_CHECK": "1"}
    missing = subprocess.run([python, *verify_args], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10)
    assert missing.returncode and "PackageNotFoundError" in missing.stderr
    assert install_args[:3] == ["-I", "-m", "pip"]
    installed = subprocess.run(
        [sys.executable, "-m", "pip", "--python", str(python), *install_args[3:], wheel],
        cwd=tmp_path,
        env={**env, "PYTHONPATH": ""},
        capture_output=True,
        text=True,
        timeout=30,
    )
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
