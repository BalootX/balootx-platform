from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tarfile
import tomllib
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request
from zipfile import ZipFile

import yaml
import pytest
from packaging.version import Version

from baloot_platform.version import __version__
from scripts import generate_supply_chain as supply_chain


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


@pytest.fixture
def npm_notices_checkout(root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(supply_chain, "ROOT", tmp_path)
    for field in (
        "FOUNDRY_LOCK", "FRONTEND_NOTICE_MANIFEST", "FRONTEND_NOTICES", "SERVED_FRONTEND_NOTICES",
        "OPENAPI_PROVENANCE", "ATTRIBUTION_RULES", "ATTRIBUTION_REPORT",
    ):
        target = tmp_path / getattr(supply_chain, field).relative_to(root)
        target.parent.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(supply_chain, field, target)
    remotion_lock = tmp_path / "src/baloot_platform" / REMOTION_NPM / "package-lock.json"
    remotion_lock.parent.mkdir(parents=True)
    remotion_lock.write_text('{"packages":{"":{}}}', encoding="utf-8")
    monkeypatch.setattr(supply_chain, "NPM_PROJECTS", (remotion_lock, supply_chain.FOUNDRY_LOCK))

    packages = {"": {}}
    archives = {}
    for (name, version), files in {
        ("@hey-api/openapi-ts", "1.0.0"): {"LICENSE.md": b"Synthetic template licence.\n"},
        ("vite", "1.0.0"): {"LICENSE.md": b"# Vite core license\nSynthetic Vite licence.\n"},
        ("notice-only", "2.0.0"): {
            "LICENSE": b"Synthetic top-level licence.\n",
            "THIRD-PARTY-LICENSES.md.gz": gzip.compress(b"Synthetic compressed notice.\n", mtime=0),
        },
        ("vite/node_modules/notice-only", "1.0.0"): {"LICENSE": b"Synthetic nested licence.\n"},
        ("rolldown", "1.0.0"): {
            "LICENSE": b"Synthetic Rolldown licence.\n",
            "THIRD-PARTY-LICENSE": b"Synthetic esbuild attribution.\n",
            "legal/LICENCE.txt": b"Synthetic nested licence.\n",
            "COPYING.RUNTIME": b"Synthetic runtime terms.\n",
            "notice-bundled": b"Synthetic bundled notice.\n",
            "dist/index.js": b"Non-licence file.\n",
            "src/alien.ts": b"// Adapted from Synthetic Signals\n",
        },
    }.items():
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            for filename, payload in files.items():
                archive_root = "notice-only" if name == "vite/node_modules/notice-only" else "package"
                member = tarfile.TarInfo(f"{archive_root}/{filename}")
                member.size = len(payload)
                archive.addfile(member, io.BytesIO(payload))
        data = gzip.compress(buffer.getvalue(), mtime=0)
        url = f"https://registry.npmjs.org/{name}-{version}.tgz"
        archives[url] = data
        integrity = base64.b64encode(hashlib.sha512(data).digest()).decode("ascii")
        packages[f"node_modules/{name}"] = {
            "version": version,
            "license": "MIT",
            "resolved": url,
            "integrity": f"sha512-{integrity}",
        }
    supply_chain.FOUNDRY_LOCK.write_text(json.dumps({"packages": packages}), encoding="utf-8")
    supply_chain.OPENAPI_PROVENANCE.write_text(
        json.dumps({"package": "@hey-api/openapi-ts", "output": "src/api/generated"}), encoding="utf-8",
    )
    supply_chain.FRONTEND_NOTICE_MANIFEST.write_text('{"vite":"","rolldown":""}', encoding="utf-8")
    supply_chain.ATTRIBUTION_RULES.write_text(json.dumps({
        "schemaVersion": 1,
        "supplemental": {},
        "rules": {
            "rolldown": {
                "Adapted from Synthetic Signals": {
                    "locations": ["src/alien.ts:1"],
                    "disposition": "noticed",
                    "notice": "rolldown:THIRD-PARTY-LICENSE",
                    "anchors": ["Synthetic esbuild attribution."],
                    "reason": "Synthetic source attribution.",
                },
            },
        },
    }), encoding="utf-8")
    (tmp_path / "THIRD-PARTY-NOTICES").write_text(
        "THIRD-PARTY-NOTICES\n\nNPM LOCKFILE LICENCE METADATA\n\nFRONTEND THIRD-PARTY NOTICES\n",
        encoding="utf-8",
    )

    def open_archive(url: str, *, timeout: int) -> io.BytesIO:
        return io.BytesIO(archives[url])

    monkeypatch.setattr(supply_chain, "urlopen", open_archive)
    run_npm_notices(monkeypatch, "--refresh-frontend-notices")
    return tmp_path


def npm_notice_paths() -> tuple[Path, Path, Path]:
    package = Path("src/baloot_platform")
    return (
        Path("THIRD-PARTY-NOTICES"),
        package / FOUNDRY_NPM / "public/THIRD-PARTY-NOTICES.txt",
        package / "service/static/foundry/THIRD-PARTY-NOTICES.txt",
    )


def run_npm_notices(monkeypatch: pytest.MonkeyPatch, *args: str) -> None:
    with monkeypatch.context() as cli:
        cli.setattr(sys, "argv", ["generate_supply_chain.py", "--notices", *args])
        supply_chain.main()


def test_npm_notices_match_lockfiles(npm_notices_checkout: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_npm_notices(monkeypatch, "--check")
    for relative in npm_notice_paths():
        notice = (npm_notices_checkout / relative).read_bytes()
        assert b"Upstream THIRD-PARTY-LICENSE:\nSynthetic esbuild attribution.\n" in notice
        assert b"Upstream legal/LICENCE.txt:\nSynthetic nested licence.\n" in notice
        assert b"Upstream COPYING.RUNTIME:\nSynthetic runtime terms.\n" in notice
        assert b"Upstream notice-bundled:\nSynthetic bundled notice.\n" in notice
        assert b"Upstream LICENSE.md:\nSynthetic template licence.\n" in notice
        assert b"notice-only 2.0.0" in notice
        assert b"notice-only 1.0.0" in notice
        assert b"Upstream notice-only/LICENSE:\nSynthetic nested licence.\n" in notice
        assert b"Upstream THIRD-PARTY-LICENSES.md.gz (decompressed):\nSynthetic compressed notice.\n" in notice
        assert b"Non-licence file." not in notice


def test_npm_notices_record_the_verified_public_notice_digest(
    npm_notices_checkout: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = json.loads(supply_chain.ATTRIBUTION_REPORT.read_bytes())
    public = supply_chain.FRONTEND_NOTICES.read_bytes()
    assert report["noticeSha256"] == hashlib.sha256(public).hexdigest()
    report["noticeSha256"] = hashlib.sha256(public + b"Edited licence.\n").hexdigest()
    supply_chain.ATTRIBUTION_REPORT.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    with pytest.raises(SystemExit, match="Foundry attribution report differs"):
        run_npm_notices(monkeypatch, "--check")


@pytest.mark.parametrize(
    ("members", "message"),
    [
        pytest.param([("package/LICENSE", b"")], "Blank Foundry licence text", id="empty"),
        pytest.param([("package/LICENSE", b" \t\r\n")], "Blank Foundry licence text", id="blank"),
        pytest.param(
            [("package/LICENSE", b"MIT\n"), ("package/LICENSE", b"MIT\n")],
            "Duplicate Foundry archive member path",
            id="duplicate",
        ),
        pytest.param(
            [("package/LICENSE", b"MIT\n"), ("package/LICENSE", b"Other terms\n")],
            "Duplicate Foundry archive member path",
            id="conflicting",
        ),
        pytest.param(
            [("package/LICENSE", b"MIT\n"), ("package/./LICENSE", b"Other terms\n")],
            "Duplicate Foundry archive member path",
            id="path-alias",
        ),
        pytest.param(
            [("package/LICENSE", b"MIT\n"), ("package/license", b"Other terms\n")],
            "Duplicate Foundry archive member path",
            id="member-case",
        ),
        pytest.param(
            [("package/LICENSE-caf\u00e9", b"MIT\n"), ("package/LICENSE-cafe\u0301", b"Other terms\n")],
            "Duplicate Foundry archive member path",
            id="member-unicode",
        ),
        pytest.param(
            [("package/LICENSE-\u2460", b"MIT\n"), ("package/LICENSE-1", b"Other terms\n")],
            "Duplicate Foundry archive member path",
            id="member-compatibility",
        ),
        pytest.param(
            [("package/LICENSE", b"MIT\n"), ("package/LICENSE/child", b"Other terms\n")],
            "Conflicting Foundry archive member path",
            id="non-directory-parent",
        ),
        pytest.param(
            [("package/LICENSE", b"MIT\n"), ("package/license/child", b"Other terms\n")],
            "Conflicting Foundry archive member path",
            id="non-directory-parent-case",
        ),
        pytest.param(
            [("package/LICENSE", b"MIT\n"), ("LICENSE", b"Other terms\n")],
            "Conflicting Foundry licence path",
            id="same-rendered-path",
        ),
        pytest.param(
            [("package/LICENSE", b"MIT\n"), ("license", b"Other terms\n")],
            "Conflicting Foundry licence path",
            id="label-case",
        ),
        pytest.param(
            [("package/LICENSE-caf\u00e9", b"MIT\n"), ("LICENSE-cafe\u0301", b"Other terms\n")],
            "Conflicting Foundry licence path",
            id="label-unicode",
        ),
        pytest.param(
            [("package/LICENSE-\u2460", b"MIT\n"), ("LICENSE-1", b"Other terms\n")],
            "Conflicting Foundry licence path",
            id="label-compatibility",
        ),
    ],
)
def test_npm_notices_reject_invalid_verified_archive_members(
    npm_notices_checkout: Path, monkeypatch: pytest.MonkeyPatch, members: list[tuple[str, bytes]], message: str,
) -> None:
    replace_verified_vite_archive(monkeypatch, members)
    generated = [npm_notices_checkout / path for path in npm_notice_paths()]
    generated.extend([supply_chain.FRONTEND_NOTICE_MANIFEST, supply_chain.ATTRIBUTION_REPORT])
    original = [path.read_bytes() for path in generated]
    with pytest.raises(SystemExit, match=message):
        run_npm_notices(monkeypatch, "--refresh-frontend-notices")
    assert [path.read_bytes() for path in generated] == original


def replace_verified_vite_archive(monkeypatch: pytest.MonkeyPatch, members: list[tuple[str, bytes | str]]) -> None:
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        for path, payload in members:
            entry = tarfile.TarInfo(path)
            if isinstance(payload, str):
                entry.type = tarfile.SYMTYPE
                entry.linkname = payload
                archive.addfile(entry)
            else:
                entry.size = len(payload)
                archive.addfile(entry, io.BytesIO(payload))
    archive_bytes = output.getvalue()
    lock = json.loads(supply_chain.FOUNDRY_LOCK.read_bytes())
    package = lock["packages"]["node_modules/vite"]
    integrity = base64.b64encode(hashlib.sha512(archive_bytes).digest()).decode("ascii")
    package["integrity"] = f"sha512-{integrity}"
    supply_chain.FOUNDRY_LOCK.write_text(json.dumps(lock), encoding="utf-8")
    open_original = supply_chain.urlopen

    def open_archive(url: str, *, timeout: int) -> io.BytesIO:
        if url == package["resolved"]:
            return io.BytesIO(archive_bytes)
        return open_original(url, timeout=timeout)

    monkeypatch.setattr(supply_chain, "urlopen", open_archive)


@pytest.mark.parametrize(
    ("members", "limit", "size", "message"),
    [
        pytest.param(
            [(f"package/NOTICE-{index}", b"Text\n") for index in range(13)],
            "MAX_ARCHIVE_MEMBERS", 12, "archive member count", id="members",
        ),
        pytest.param(
            [("package/LICENSE", b"MIT\n"), ("package/data.bin", b"x" * 13_000)],
            "MAX_TAR_BYTES", 12_288, "expanded tar byte budget", id="expanded-tar",
        ),
        pytest.param(
            [("package/LICENSE", b"x" * 512)],
            "MAX_MEMBER_BYTES", 256, "member byte budget", id="member",
        ),
        pytest.param(
            [("package/NOTICE.gz", gzip.compress(b"x" * 512, mtime=0))],
            "MAX_MEMBER_BYTES", 256, "expanded licence byte budget", id="nested-gzip",
        ),
    ],
)
def test_npm_notices_reject_verified_archives_over_budget(
    npm_notices_checkout: Path, monkeypatch: pytest.MonkeyPatch,
    members: list[tuple[str, bytes]], limit: str, size: int, message: str,
) -> None:
    replace_verified_vite_archive(monkeypatch, members)
    monkeypatch.setattr(supply_chain, limit, size, raising=False)
    with pytest.raises(SystemExit, match=message):
        run_npm_notices(monkeypatch, "--refresh-frontend-notices")


def test_npm_notices_reject_a_linked_notice_with_a_regular_licence(
    npm_notices_checkout: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    replace_verified_vite_archive(monkeypatch, [
        ("package/LICENSE", b"MIT\n"),
        ("package/README.md", b"Upstream attribution.\n"),
        ("package/NOTICE", "README.md"),
    ])
    with pytest.raises(SystemExit, match="Unsupported linked Foundry licence"):
        run_npm_notices(monkeypatch, "--refresh-frontend-notices")


@pytest.mark.parametrize(
    ("url", "integrity", "message", "requests"),
    [
        ("https://registry.example.invalid/package.tgz", None, "npm registry URL", 0),
        ("https://registry.npmjs.org/package.tgz", "sha512-AAAA", "archive integrity format", 0),
        ("https://registry.npmjs.org/package.tgz", None, "download byte budget", 1),
    ],
    ids=["host", "integrity", "download"],
)
def test_npm_archive_checks_transport_boundaries(
    monkeypatch: pytest.MonkeyPatch, url: str, integrity: str | None, message: str, requests: int,
) -> None:
    payload = b"Test archive bytes"
    digest = base64.b64encode(hashlib.sha512(payload).digest()).decode("ascii")
    contacted = []

    def open_archive(url: str, *, timeout: int) -> io.BytesIO:
        contacted.append(url)
        return io.BytesIO(payload)

    monkeypatch.setattr(supply_chain, "urlopen", open_archive)
    monkeypatch.setattr(supply_chain, "MAX_DOWNLOAD_BYTES", len(payload) - 1, raising=False)
    with pytest.raises(ValueError, match=message):
        supply_chain.verified_archive("synthetic", {"resolved": url, "integrity": integrity or f"sha512-{digest}"})
    assert len(contacted) == requests


def test_npm_archive_rejects_an_off_registry_redirect() -> None:
    handler = getattr(supply_chain, "RegistryRedirectHandler", HTTPRedirectHandler)()
    request = Request("https://registry.npmjs.org/package.tgz")
    with pytest.raises(ValueError, match="npm registry URL"):
        handler.redirect_request(request, io.BytesIO(), 302, "Found", {}, "https://redirect.example.invalid/package.tgz")


@pytest.mark.parametrize(
    "source_map",
    [
        None,
        {"sections": [None]},
        {"sections": [{"map": []}]},
        {"sources": [1], "sourcesContent": ["text"]},
        {"sources": ["index.js"], "sourcesContent": [5]},
        {"sources": ["index.js"], "sourcesContent": []},
    ],
)
def test_npm_notices_reject_malformed_source_maps(
    npm_notices_checkout: Path, monkeypatch: pytest.MonkeyPatch, source_map: object,
) -> None:
    replace_verified_vite_archive(monkeypatch, [
        ("package/LICENSE", b"MIT\n"),
        ("package/index.js.map", json.dumps(source_map).encode()),
    ])
    with pytest.raises(SystemExit, match="Invalid Foundry source map.*index"):
        run_npm_notices(monkeypatch, "--refresh-frontend-notices")


def test_npm_notices_rejects_omitting_an_unaudited_locked_version(
    npm_notices_checkout: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert "notice-only" not in json.loads(supply_chain.FRONTEND_NOTICE_MANIFEST.read_bytes())
    separator = supply_chain.FRONTEND_SECTION.encode()
    for relative in npm_notice_paths():
        path = npm_notices_checkout / relative
        sections = path.read_bytes().split(separator)
        path.write_bytes(separator.join(
            section for section in sections if not section.startswith(b"notice-only 1.0.0 ")
        ))

    with pytest.raises(SystemExit, match=r"Missing Foundry frontend notice sections for: notice-only@1\.0\.0\."):
        run_npm_notices(monkeypatch, "--check")


def test_npm_notices_rejects_an_unresolved_attribution(
    npm_notices_checkout: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    checked = supply_chain.ATTRIBUTION_RULES
    checked.write_text('{"schemaVersion":1,"supplemental":{},"rules":{}}', encoding="utf-8")
    with pytest.raises(SystemExit, match=r"rolldown src/alien\.ts:1: Adapted from Synthetic Signals"):
        run_npm_notices(monkeypatch, "--check")


@pytest.mark.parametrize(
    "marker",
    [
        "Inspired by Synthetic Signals",
        "Credit: Synthetic Signals",
        "Credits Synthetic Signals",
        "Credited to Synthetic Signals",
        "Adapted from Synthetic Signals",
        "Derived from Synthetic Signals",
        "Port of Synthetic Signals",
        "Ported from Synthetic Signals",
        "Fork of Synthetic Signals",
        "Forked from Synthetic Signals",
        "Based on Synthetic Signals",
        "Taken from Synthetic Signals",
        "Borrowed Synthetic Signals code",
        "Original by Synthetic Signals",
        "Originally from Synthetic Signals",
        "Copied from Synthetic Signals",
        "Courtesy of Synthetic Signals",
        "Thanks to Synthetic Signals",
        "Licensed under MIT",
        "Licenced under MIT",
        "SPDX-License-Identifier: MIT",
    ],
)
def test_source_map_rejects_unclassified_attribution_vocabulary(marker: str) -> None:
    hits: dict[str, list[str]] = {}
    supply_chain.scan_source_map(
        "dist/index.js.map", {"sources": ["../src/index.ts"], "sourcesContent": [f"// {marker}"]}, hits,
    )
    assert hits == {marker: ["dist/index.js.map::../src/index.ts:1"]}
    with pytest.raises(ValueError, match=re.escape(f"dist/index.js.map::../src/index.ts:1: {marker}")):
        supply_chain.resolve_hits({"synthetic": hits}, {"synthetic": {}}, {})


def test_npm_notices_rejects_missing_generated_output(
    npm_notices_checkout: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    supply_chain.OPENAPI_PROVENANCE.write_text('{"package":"@hey-api/openapi-ts"}', encoding="utf-8")
    with pytest.raises(SystemExit, match="needs a relative output directory under src"):
        run_npm_notices(monkeypatch, "--check")


def test_npm_notices_rejects_attribution_report_drift(
    npm_notices_checkout: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    supply_chain.ATTRIBUTION_REPORT.write_text("{}", encoding="utf-8")
    with pytest.raises(SystemExit, match="Foundry attribution report differs"):
        run_npm_notices(monkeypatch, "--check")


def test_npm_notices_check_rejects_a_hand_edited_row(
    npm_notices_checkout: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    notices = Path("THIRD-PARTY-NOTICES")
    heading = "\nNPM LOCKFILE LICENCE METADATA\n"
    header = "Columns: component | version | declared licence | source\n"
    target = npm_notices_checkout / notices
    before, generated = target.read_text(encoding="utf-8").split(heading, 1)
    preamble, rows = generated.split(header, 1)
    first, remaining = rows.split("\n", 1)
    edited = f"{before}{heading}{preamble}{header}{first} (hand edited)\n{remaining}".encode("utf-8")
    target.write_bytes(edited)

    with pytest.raises(SystemExit, match=r"THIRD-PARTY-NOTICES differs from the npm locks\."):
        run_npm_notices(monkeypatch, "--check")
    assert target.read_bytes() == edited


def test_npm_notices_check_rejects_an_outdated_frontend_version(
    npm_notices_checkout: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    foundry = npm_notices_checkout / "src/baloot_platform" / FOUNDRY_NPM
    version = json.loads((foundry / "package-lock.json").read_bytes())["packages"]["node_modules/vite"]["version"]

    for relative in npm_notice_paths():
        target = npm_notices_checkout / relative
        original = target.read_bytes()
        edited = original.replace(f"\nvite {version} —".encode(), "\nvite 8.2.0 —".encode(), 1)
        assert edited != original
        target.write_bytes(edited)

    message = f"Foundry frontend notice for vite has 8.2.0 (MIT) but the lock has {version} (MIT)."
    with pytest.raises(SystemExit, match=re.escape(message)):
        run_npm_notices(monkeypatch, "--check")


@pytest.mark.parametrize(
    ("package", "change", "message"),
    [
        ("vite", "remove", "Missing Foundry frontend notice sections for: vite."),
        ("rolldown", "remove", "Missing Foundry frontend notice sections for: rolldown."),
        pytest.param(
            "@hey-api/openapi-ts", "remove", "Missing Foundry frontend notice sections for: @hey-api/openapi-ts.",
            id="openapi-section-removed",
        ),
        pytest.param(
            "@hey-api/openapi-ts", "unlist",
            "Missing Foundry frontend notice manifest entry for generated code from @hey-api/openapi-ts.",
            id="openapi-manifest-entry-removed",
        ),
        ("vite", "edit", "Foundry frontend notice for vite differs from the locked tarball."),
        ("vite", "forge", "Foundry frontend notice for vite differs from the locked tarball."),
    ],
)
def test_npm_notices_check_rejects_missing_or_edited_licences(
    npm_notices_checkout: Path, monkeypatch: pytest.MonkeyPatch, package: str, change: str, message: str,
) -> None:
    separator = b"\n" + b"=" * 72 + b"\n"
    for relative in npm_notice_paths():
        target = npm_notices_checkout / relative
        sections = target.read_bytes().split(separator)
        section = next(part for part in sections if part.startswith(f"{package} ".encode()))
        if change in {"remove", "unlist"}:
            sections.remove(section)
        else:
            edited = section.replace(b"# Vite core license", b"# Edited Vite core license", 1)
            assert edited != section
            sections[sections.index(section)] = edited
        target.write_bytes(separator.join(sections))

    if change == "unlist":
        manifest = json.loads(supply_chain.FRONTEND_NOTICE_MANIFEST.read_bytes())
        del manifest[package]
        supply_chain.FRONTEND_NOTICE_MANIFEST.write_text(json.dumps(manifest), encoding="utf-8")
    elif change == "forge":
        manifest = json.loads(supply_chain.FRONTEND_NOTICE_MANIFEST.read_bytes())
        lock = json.loads(supply_chain.FOUNDRY_LOCK.read_bytes())
        integrity = lock["packages"][f"node_modules/{package}"]["integrity"]
        manifest[package] = hashlib.sha256(f"{integrity}\n".encode() + edited).hexdigest()
        supply_chain.FRONTEND_NOTICE_MANIFEST.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(SystemExit, match=re.escape(message)):
        run_npm_notices(monkeypatch, "--check")


@pytest.mark.parametrize(
    ("package_dir", "dependency", "first_patched"),
    [
        (FOUNDRY_NPM, "cross-spawn", "7.1.1"),  # GHSA-w3gc-668g-rf8f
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
