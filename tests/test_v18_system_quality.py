from __future__ import annotations

import ast
import json
import re
import tomllib
from pathlib import Path

from packaging.version import Version
import yaml

from baloot_platform.config import build_bundle
from baloot_platform.version import PROFILE_VERSION_PATTERN, __version__
from scripts.generate_platform_evidence import configuration_evidence


def _parse_version_py(path: Path) -> str:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Name)
                    and target.id == "__version__"
                    and isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, str)
                ):
                    return node.value.value
    raise AssertionError(f"missing __version__ literal in {path}")


def _parse_cmake_version(path: Path) -> str:
    match = re.search(
        r"^\s*project\(\s*baloot_native\s+VERSION\s+([^\s)]+)",
        path.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    assert match is not None, f"missing project(baloot_native VERSION ...) in {path}"
    return match.group(1)


def test_current_release_scripts_exist(root: Path):
    for name in (
        "package_release.py",
        "verify_release.py",
        "verify_archive.py",
        "render_release.py",
    ):
        assert (root / "scripts" / name).is_file()


def test_v18_active_release_metadata_has_no_v17_version_drift(root: Path):
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    openapi = json.loads((root / "api/openapi.json").read_text(encoding="utf-8"))
    bundle = yaml.safe_load((root / "configs/bundle.yaml").read_text(encoding="utf-8"))
    ts_pkg = json.loads((root / "sdk/typescript/package.json").read_text(encoding="utf-8"))

    parsed = {
        "src/baloot_platform/version.py": _parse_version_py(
            root / "src/baloot_platform/version.py"
        ),
        "pyproject.toml": str(pyproject["project"]["version"]),
        "api/openapi.json": str(openapi["info"]["version"]),
        "configs/bundle.yaml": str(bundle["profile"]["version"]),
        "sdk/typescript/package.json": str(ts_pkg["version"]),
        "native/CMakeLists.txt": _parse_cmake_version(root / "native/CMakeLists.txt"),
    }

    assert {
        parsed["src/baloot_platform/version.py"],
        parsed["pyproject.toml"],
        parsed["api/openapi.json"],
    } == {__version__}

    authoritative = Version(__version__)
    for label, raw_version in parsed.items():
        assert re.fullmatch(PROFILE_VERSION_PATTERN, raw_version), (label, raw_version)
        version = Version(raw_version)
        assert (version.major, version.minor) == (
            authoritative.major,
            authoritative.minor,
        ), (label, raw_version, __version__)
        assert Version("21.1.0") <= version <= authoritative, (label, raw_version)


def test_configuration_evidence_tracks_the_packaged_bundle_version(root: Path):
    evidence = configuration_evidence()

    assert evidence["status"] == "passed"
    assert evidence["resolvedBundle"]["version"] == build_bundle(root).to_dict()[
        "profile"
    ]["version"]


def test_hitl_privacy_contract_and_no_automatic_mutation(root: Path):
    service = (root / "src/baloot_platform/hitl/service.py").read_text(encoding="utf-8")
    renderer = (root / "src/baloot_platform/video/hitl_review_v18.py").read_text(encoding="utf-8")
    assert "automaticProductionPromotion=False" in service
    assert "automaticProductionApply=False" in service
    assert '"productionRecommendationBeforeSubmission": False' in renderer
    assert '"hiddenHandsIncluded": False' in renderer
    assert "private_information_reference" in service
