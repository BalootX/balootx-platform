from __future__ import annotations

import ast
from importlib.util import resolve_name
import json
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path, PurePosixPath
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


def _receipt_citation_values(nodes):
    # Match research receipt fields and the tables that populate them.
    fields = {"documentation", "tests", "influence_proof", "owning_test"}
    for node in nodes:
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value in fields:
                    yield value
        elif isinstance(node, ast.keyword) and node.arg in fields:
            yield node.value
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Subscript):
                    if isinstance(target.slice, ast.Constant) and target.slice.value in fields:
                        yield node.value
                elif isinstance(target, ast.Name):
                    if target.id in {"_DOCS", "_TEST_OWNERS", "documentation"}:
                        yield node.value
                    elif target.id == "tests" and isinstance(node.value, ast.DictComp):
                        yield node.value
        elif isinstance(node, ast.Call) and (
            isinstance(node.func, ast.Name)
            and node.func.id == "ScenarioPredicateLoweringRegistrationV2"
            and len(node.args) == 5
        ):
            yield node.args[4]  # owning_test in the lowering registration


def _file_input_expressions(nodes):
    bindings = {}
    pending = set()
    for node in nodes:
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            targets = node.targets if isinstance(node, ast.Assign) else (node.target,)
            for target in targets:
                if isinstance(target, ast.Name) and node.value is not None:
                    bindings.setdefault(target.id, set()).add(node.value)
        elif isinstance(node, ast.Call):
            function = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if function in {"Path", "open", "joinpath", "import_module", "__import__"}:
                pending.update(node.args)
                pending.update(keyword.value for keyword in node.keywords)
            if isinstance(node.func, ast.Attribute) and function in {
                "open", "read_bytes", "read_text",
            }:
                pending.add(node.func.value)
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            pending.add(node)

    # Follow all assignments to a name so that aliases and conditional values
    # retain any citation they could pass to a file operation.
    inputs = set()
    while pending:
        node = pending.pop()
        if node in inputs:
            continue
        inputs.add(node)
        pending.update(ast.iter_child_nodes(node))
        if isinstance(node, ast.Name):
            pending.update(bindings.get(node.id, ()))
    return inputs


def _python_checkout_references(path, source, modules):
    module = path.removeprefix("src/").removesuffix(".py").replace("/", ".")
    package = module.removesuffix(".__init__") if path.endswith("/__init__.py") else module.rpartition(".")[0]
    imports = set()
    references = set()
    nodes = tuple(ast.walk(ast.parse(source, filename=path)))
    citations = {child for value in _receipt_citation_values(nodes) for child in ast.walk(value)}
    citation_only = citations - _file_input_expressions(nodes) if citations else set()
    for node in nodes:
        if isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported = node.module or ""
            if node.level:
                imported = resolve_name("." * node.level + imported, package)
            imports.add(imported)
            imports.update(f"{imported}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node not in citation_only and re.fullmatch(r"[\w./-]+", node.value):
                references.add(node.value)
        elif isinstance(node, ast.Call) and node.args:
            target = node.args[0]
            if not isinstance(target, ast.Constant) or not isinstance(target.value, str):
                continue
            function = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if function in {"__import__", "import_module"}:
                imports.add(resolve_name(target.value, package))
            elif function in {"Path", "open", "joinpath"}:
                references.add(target.value)
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            # Follow resource paths composed as root / "configs" / "name.yaml".
            parts = []
            current = node
            if isinstance(node.right, ast.JoinedStr):
                parts.append("".join(
                    part.value if isinstance(part, ast.Constant) else "*"
                    for part in node.right.values
                ))
                current = node.left
            while (
                isinstance(current, ast.BinOp) and isinstance(current.op, ast.Div)
                and isinstance(current.right, ast.Constant) and isinstance(current.right.value, str)
            ):
                parts.append(current.right.value)
                current = current.left
            if parts and (len(parts) > 1 or "*" not in parts[0]):
                references.add("/".join(reversed(parts)))

    imported_files = set()
    for name in imports:
        while name:
            if name in modules:
                imported_files.add(modules[name])
            name = name.rpartition(".")[0]
    return references, imported_files


def _renderer_checkout_paths(source, working_directory):
    # Resolve checkout-relative path expressions used in bundler or copy inputs.
    roots = dict.fromkeys(re.findall(
        r"\b(?:const|let)\s+(\w+)\s*=\s*process\.cwd\(\)", source
    ), working_directory)
    directory_operand = r"\b(?:publicDir\s*:\s*|(?:cp|cpSync|copyDir|copySync)\(\s*)"
    directory_arguments = set(re.findall(
        rf"{directory_operand}(\w+)", source
    ))
    for literal in re.findall(rf"{directory_operand}['\"]([\w./-]+)['\"]", source):
        yield posixpath.normpath(posixpath.join(working_directory, literal))
    expressions = re.finditer(
        r"(?:(?:const|let)\s+(\w+)\s*=\s*(?:process\.env\.\w+\s*\?\?\s*)?)?"
        r"\bpath\.(?:join|resolve)\(\s*(\w+)((?:\s*,\s*['\"][\w./-]+['\"])+)\s*\)",
        source,
    )
    for binding, base, arguments in (match.groups() for match in expressions):
        if base not in roots:
            continue
        parts = re.findall(r"['\"]([\w./-]+)['\"]", arguments)
        path = posixpath.normpath(posixpath.join(roots[base], *parts))
        if binding:
            roots[binding] = path
        if not binding or binding in directory_arguments:
            yield path


def _nightly_checkout_inputs(root, tracked):
    """Walk repository inputs from workflow commands, build roots and source references."""
    modules = {
        path.removeprefix("src/").removesuffix(".py").removesuffix("/__init__").replace("/", "."): path
        for path in tracked if path.endswith(".py")
    }
    directories = {
        parent.as_posix() for file in tracked for parent in PurePosixPath(file).parents
        if parent != PurePosixPath(".")
    }
    checkout_paths = tracked | directories
    renderer_workdirs = set()
    pending = {".github/workflows/nightly-candidates.yml"}
    inputs = {path for path in tracked if posixpath.basename(path) == ".gitattributes"}
    while pending:
        path = pending.pop()
        if path in inputs:
            continue
        inputs.add(path)
        if path in directories:
            pending.update(file for file in tracked if file.startswith(f"{path}/"))
            continue
        parent, name = posixpath.split(path)
        suffix = Path(name).suffix
        # Follow source references and asset manifests. Other data files are leaves.
        if not (
            path.startswith((".github/workflows/", "assets/"))
            and suffix in {".yml", ".yaml", ".json"}
            or name in {"CMakeLists.txt", "pyproject.toml"}
            or path == "configs/bundle.yaml"
            or suffix in {".py", ".cmake", ".cpp", ".h", ".mjs", ".js", ".ts", ".tsx", ".css"}
            or path.startswith("configs/video/") and suffix == ".yaml"
        ):
            continue
        source = (root / path).read_text(encoding="utf-8")
        references = set(re.findall(r"[\w./-]+", source))
        bases = ("", parent)
        if path.startswith(".github/workflows/"):
            jobs = yaml.safe_load(source)["jobs"]
            for job in jobs.values():
                if job.get("uses", "").startswith("./"):
                    pending.add(job["uses"].removeprefix("./"))
                for step in job.get("steps", ()):
                    run = step.get("run", "")
                    for directory in re.findall(r"\bcmake -S ([\w./-]+)", run):
                        pending.add(posixpath.join(directory, "CMakeLists.txt"))
                    if run.startswith("npm ci"):
                        directory = step["working-directory"]
                        renderer_workdirs.add(directory)
                        pending.add(directory)
                    if re.search(r"\bpython -m pip install \.(?:\s|$)", run):
                        pending.add("pyproject.toml")
                        pending.update(tracked & {"setup.py", "setup.cfg", "MANIFEST.in"})
        elif name == "CMakeLists.txt":
            # Configure visits the native project, including sources of targets the job does not build.
            pending.add(parent)
        elif path == "pyproject.toml":
            project = tomllib.loads(source)
            setuptools = project["tool"]["setuptools"]
            license_files = setuptools.get("license-files", [])
            license_spec = project["project"].get("license")
            if isinstance(license_spec, dict) and "file" in license_spec:
                license_files = [*license_files, license_spec["file"]]
            for pattern in license_files:
                pending.update(
                    tracked.intersection(file.relative_to(root).as_posix() for file in root.glob(pattern))
                )
            # A recursive package-data glob consumes the whole input tree.
            package_roots = setuptools["packages"]["find"]["where"]
            for package, patterns in setuptools.get("package-data", {}).items():
                for pattern in patterns:
                    directory, separator, _ = pattern.partition("/**/")
                    if separator:
                        for package_root in package_roots:
                            tree = posixpath.join(package_root, package.replace(".", "/"), directory)
                            if tree in directories:
                                pending.add(tree)
            continue
        elif path == "configs/bundle.yaml":
            components = yaml.safe_load(source)["components"]
            references = {components["analysis"], components["belief"]}
            bases = (parent,)
        elif suffix == ".py":
            references, imports = _python_checkout_references(path, source, modules)
            pending.update(imports)
            bases += ("src/baloot_platform",)
        elif suffix in {".mjs", ".js", ".ts", ".tsx"}:
            for working_directory in renderer_workdirs:
                if path.startswith(f"{working_directory}/"):
                    pending.update(checkout_paths.intersection(_renderer_checkout_paths(source, working_directory)))

        for reference in references:
            for base in bases:
                candidate = posixpath.normpath(posixpath.join(base, reference.lstrip("/")))
                if candidate in tracked:
                    pending.add(candidate)
                elif "*" in candidate and not candidate.startswith("../"):
                    pending.update(
                        checkout_paths.intersection(
                            file.relative_to(root).as_posix() for file in root.glob(candidate)
                        )
                    )
                if name == "CMakeLists.txt":
                    subproject = f"{candidate}/CMakeLists.txt"
                    if subproject in tracked:
                        pending.add(subproject)

    return inputs


def _uncovered_nightly_inputs(inputs, paths):
    return sorted(path for path in inputs if not render_kickoff.nightly_pool_path_matches(path, paths))


def test_nightly_pickup_policy_covers_workflow_checkout_inputs(root):
    inputs = _nightly_checkout_inputs(root, _tracked_files(root))
    assert "assets" in inputs, "Trace the checkout directory passed to Remotion's publicDir"
    paths = render_kickoff.load_policy()["nightlyPoolPaths"]
    uncovered = _uncovered_nightly_inputs(inputs, paths)
    assert not uncovered, f"nightlyPoolPaths misses checkout inputs: {', '.join(uncovered)}"


def test_nightly_pickup_walk_keeps_renderer_input_trees(tmp_path):
    files = {
        ".github/workflows/nightly-candidates.yml": """
jobs:
  render:
    steps:
      - working-directory: renderer
        run: npm ci
""",
        "renderer/render.mjs": """
const cwd = process.cwd();
const checkout = path.resolve(cwd, "..");
const media = process.env.PUBLIC_ROOT ?? path.join(checkout, "inputs", "media");
await bundle({publicDir: media});
await fs.cp(path.join(checkout, "overlays"), output, {recursive: true});
""",
        "inputs/media/audio/track.txt": "synthetic audio metadata",
        "overlays/overlay.txt": "synthetic overlay metadata",
    }
    for path, content in files.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    inputs = _nightly_checkout_inputs(tmp_path, set(files))
    assert {"inputs/media", "inputs/media/audio/track.txt", "overlays", "overlays/overlay.txt"} <= inputs


def test_nightly_pickup_walk_distinguishes_test_citations_from_file_inputs(tmp_path):
    files = {
        ".github/workflows/nightly-candidates.yml": """
jobs:
  proof:
    steps:
      - run: python scripts/proof.py
""",
        "scripts/proof.py": """
from pathlib import Path

evidence = {"tests": ["tests/test_cited.py"]}
runtime_receipt = {"tests": ["tests/test_runtime.py"]}
filename = runtime_receipt["tests"][0]
Path(filename).read_text()
Path("tests/test_direct.py").read_text()
(Path.cwd() / "tests" / "test_joined.py").read_text()
""",
        "tests/test_cited.py": 'PROFILE = "configs/cited.yaml"\n',
        "tests/test_direct.py": 'PROFILE = "configs/direct.yaml"\n',
        "tests/test_joined.py": 'PROFILE = "configs/joined.yaml"\n',
        "tests/test_runtime.py": 'PROFILE = "configs/runtime.yaml"\n',
        "configs/cited.yaml": "enabled: true\n",
        "configs/direct.yaml": "enabled: true\n",
        "configs/joined.yaml": "enabled: true\n",
        "configs/runtime.yaml": "enabled: true\n",
    }
    for path, content in files.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    inputs = _nightly_checkout_inputs(tmp_path, set(files))
    assert {
        "tests/test_direct.py", "tests/test_joined.py", "configs/direct.yaml", "configs/joined.yaml",
    } <= inputs
    assert inputs.isdisjoint({"tests/test_cited.py", "configs/cited.yaml"})
    assert "configs/runtime.yaml" in inputs
    paths = sorted(set(files) - {"tests/test_runtime.py"})
    assert _uncovered_nightly_inputs(inputs, paths) == ["tests/test_runtime.py"]
    assert not _uncovered_nightly_inputs(inputs, [*paths, "tests/test_runtime.py"])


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
