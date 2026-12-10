#!/usr/bin/env python3
"""Generate the deterministic release SBOM, license inventory, or npm notices.

The inventory covers Python requirements, both shipped npm lockfiles, bundled
fonts, card packs, voice packs, and professional video assets. Optional source
requirements may be absent from the build environment; anything actually used
by the release must have a resolved license/provenance declaration.
"""
from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import io
import json
import os
import posixpath
import re
import tarfile
import tomllib
import uuid
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path, PurePosixPath
from textwrap import fill
from typing import Any
from unicodedata import normalize
from urllib.parse import urlsplit
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
UNRESOLVED = {"", "NOASSERTION", "UNKNOWN", "user_supplied_review_required"}
FOUNDRY_LOCK = ROOT / "src/baloot_platform/service/foundry_dashboard/package-lock.json"
FRONTEND_NOTICES = FOUNDRY_LOCK.parent / "public/THIRD-PARTY-NOTICES.txt"
SERVED_FRONTEND_NOTICES = FOUNDRY_LOCK.parents[1] / "static/foundry/THIRD-PARTY-NOTICES.txt"
FRONTEND_NOTICE_MANIFEST = FOUNDRY_LOCK.parent / "frontend-notices.json"
OPENAPI_PROVENANCE = FOUNDRY_LOCK.parent / "openapi-ts.provenance.json"
ATTRIBUTION_RULES = FOUNDRY_LOCK.parent / "frontend-attribution-rules.json"
ATTRIBUTION_REPORT = FOUNDRY_LOCK.parent / "frontend-attribution.json"
FRONTEND_HEADING = "FRONTEND THIRD-PARTY NOTICES\n"
FRONTEND_INTRODUCTION = (
    FRONTEND_HEADING
    + "\nUpstream licences for every package in the Foundry npm lock and supplemental attributions.\n"
    "The dashboard serves this notice with its compiled assets.\n"
)
FRONTEND_SECTION = "\n" + "=" * 72 + "\n"
NPM_PROJECTS = (
    ROOT / "src/baloot_platform/video/remotion/package-lock.json",
    FOUNDRY_LOCK,
)


LICENCE_PREFIXES = ("LICENSE", "LICENCE", "COPYING", "NOTICE", "THIRD-PARTY", "THIRD_PARTY")
SOURCE_SUFFIXES = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".mts", ".cjs", ".cts", ".css", ".html", ".vue", ".svelte"}
SIGNAL = re.compile(
    r"\b(?:inspired\s+by|credit(?:s|ed)?|(?:adapted|derived|ported|forked|taken|copied|vendored)\s+from"
    r"|(?:port|fork|re-export)\s+of|based\s+on|borrowed|original(?:ly)?\s+(?:by|from)"
    r"|courtesy\s+of|thanks?\s+to|licen[cs]ed\s+under|SPDX)\b|@(?:license|preserve)\b",
    re.I,
)
COPYRIGHT = re.compile(r"^copyright\s+(?:\(c\)\s*|©\s*|\d{4}\b|(?-i:[A-Z]))|^©\s+", re.I)


def dependency_name(spec: str) -> str:
    return re.split(r"[<>=!~;\[ ]", spec, maxsplit=1)[0].strip()


def license_for(dist: metadata.Distribution) -> str:
    meta = dist.metadata
    for key in ("License-Expression", "License"):
        value = str(meta.get(key, "")).strip()
        if value and value.upper() != "UNKNOWN":
            return value
    classifiers = meta.get_all("Classifier") or []
    values = [item.split(" :: ")[-1] for item in classifiers if item.startswith("License ::")]
    return "; ".join(values) if values else "NOASSERTION"


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def component(
    *,
    kind: str,
    name: str,
    version: str,
    license_value: str,
    scope: str,
    properties: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    props = [
        {"name": key, "value": json.dumps(value, sort_keys=True) if not isinstance(value, str) else value}
        for key, value in sorted(properties.items())
    ]
    bom = {
        "type": kind,
        "name": name,
        "version": version,
        "scope": "required" if scope in {"required", "runtime", "asset"} else "optional",
        "licenses": [{"license": {"name": license_value}}],
        "properties": props,
    }
    inventory = {
        "name": name,
        "version": version,
        "license": license_value,
        "scope": scope,
        **properties,
    }
    return bom, inventory


def python_components(pyproject: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    specs: dict[str, dict[str, Any]] = {}
    for spec in pyproject["project"]["dependencies"]:
        specs[dependency_name(spec).lower()] = {"spec": spec, "scope": "required"}
    for group, entries in pyproject["project"].get("optional-dependencies", {}).items():
        for spec in entries:
            name = dependency_name(spec).lower()
            specs.setdefault(name, {"spec": spec, "scope": "optional"})
            specs[name].setdefault("groups", []).append(group)

    values = []
    for name, item in sorted(specs.items()):
        try:
            dist = metadata.distribution(name)
            version = dist.version
            license_value = license_for(dist)
        except metadata.PackageNotFoundError:
            version = "not-installed-in-build-environment"
            license_value = "NOASSERTION"
        released = item["scope"] == "required"
        if released and license_value in UNRESOLVED:
            raise RuntimeError(f"required Python dependency has unresolved license: {name}")
        values.append(
            component(
                kind="library",
                name=name,
                version=version,
                license_value=license_value,
                scope=item["scope"],
                properties={
                    "baloot:ecosystem": "python",
                    "baloot:requirement": item["spec"],
                    "baloot:optional-groups": ",".join(sorted(item.get("groups", []))),
                    "baloot:released": str(released).lower(),
                },
            )
        )
    return values


def npm_components(*, one_per_lock_entry: bool = False) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    values: list[tuple[dict[str, Any], dict[str, Any]]] = []
    seen: set[tuple[str, str, str]] = set()
    for lock_path in NPM_PROJECTS:
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
        root_package = lock["packages"][""]
        direct = set(root_package.get("dependencies", {}))
        development = set(root_package.get("devDependencies", {}))
        project = str(lock_path.parent.relative_to(ROOT)).replace("\\", "/")
        for node_path, package in sorted(lock.get("packages", {}).items()):
            if not node_path or "node_modules/" not in node_path:
                continue
            name = node_path.rsplit("node_modules/", 1)[-1]
            version = package["version"]
            key = (project, name, version)
            if not one_per_lock_entry and key in seen:
                continue
            seen.add(key)
            scope = "runtime" if name in direct else "development" if name in development else "transitive"
            license_value = str(package.get("license") or "").strip()
            if license_value in UNRESOLVED:
                raise RuntimeError(f"npm package has unresolved license: {project}:{name}@{version}")
            values.append(
                component(
                    kind="library",
                    name=name,
                    version=version,
                    license_value=license_value,
                    scope=scope,
                    properties={
                        "baloot:ecosystem": "npm",
                        "baloot:project": project,
                        "baloot:lockfile": str(lock_path.relative_to(ROOT)).replace("\\", "/"),
                        "baloot:integrity": str(package.get("integrity") or ""),
                        "baloot:released": "true",
                    },
                )
            )
    return values


def locked_frontend_packages() -> dict[tuple[str, str], dict]:
    packages = json.loads(FOUNDRY_LOCK.read_bytes())["packages"]
    locked = {}
    for path, row in packages.items():
        if not path:
            continue
        _, separator, name = path.rpartition("node_modules/")
        if not separator or not name or not all(row.get(field) for field in ("version", "license", "integrity", "resolved")):
            raise ValueError(f"Foundry lock entry {path} needs a package, version, licence and verifiable archive.")
        key = (name, row["version"])
        previous = locked.setdefault(key, row)
        if (previous["integrity"], previous["license"]) != (row["integrity"], row["license"]):
            raise ValueError(f"Foundry lock entry {path} has conflicting archives or licences for {name}@{key[1]}.")
    return locked


def audited_frontend_packages(locked: dict[tuple[str, str], dict], names: Iterable[str]) -> dict[str, dict]:
    audited = {}
    for name in names:
        versions = [row for (package, _), row in locked.items() if package == name]
        if len(versions) != 1:
            raise ValueError(f"Foundry source attribution for {name} needs one locked version.")
        audited[name] = versions[0]
    return audited


def verified_archive(name: str, package: dict[str, str]) -> bytes:
    url = package["resolved"]
    if urlsplit(url).scheme != "https":
        raise ValueError(f"Foundry package {name} needs an HTTPS archive URL in its lock.")
    with urlopen(url, timeout=30) as response:
        archive = response.read()
    algorithm, _, integrity = package["integrity"].partition("-")
    actual = base64.b64encode(hashlib.new(algorithm, archive).digest()).decode("ascii")
    if actual != integrity:
        raise ValueError(f"Archive integrity differs from the Foundry lock for {name}.")

    return archive


def frontend_section_digest(section: str, package: dict[str, str]) -> str:
    # Bind the exact section, including the licence bytes, to the tarball in the lock.
    return hashlib.sha256(f"{package['integrity']}\n{section}".encode()).hexdigest()


def check_frontend_notices(
    sections: list[str], digests: dict[tuple[str, str], str], packages: dict[tuple[str, str], dict],
) -> None:
    versions: dict[str, list[str]] = {}
    for name, version in packages:
        versions.setdefault(name, []).append(version)
    seen = set()
    for section in sections:
        heading = section.split("\n", 1)[0]
        package_heading, _, licence = heading.partition(" — ")
        name, _, version = package_heading.rpartition(" ")
        key = (name, version)
        if name not in versions or key in seen:
            raise ValueError(f"Unexpected or duplicate Foundry frontend notice section: {heading}.")
        seen.add(key)
        expected_versions = versions[name]
        if version not in expected_versions and len(expected_versions) > 1:
            raise ValueError(f"Foundry frontend notice for {name} has unlocked version {version}.")
        package = packages.get(key) or packages[(name, expected_versions[0])]
        if (version, licence) != (package["version"], package["license"]):
            raise ValueError(
                f"Foundry frontend notice for {name} has {version} ({licence}) "
                f"but the lock has {package['version']} ({package['license']})."
            )
        if frontend_section_digest(section, package) != digests[key]:
            raise ValueError(f"Foundry frontend notice for {name} differs from the locked tarball.")
    if missing := packages.keys() - seen:
        labels = [name if len(versions[name]) == 1 else f"{name}@{version}" for name, version in sorted(missing)]
        raise ValueError(f"Missing Foundry frontend notice sections for: {', '.join(labels)}.")


def canonical_path_key(path: str) -> str:
    """Compare POSIX paths with Unicode canonical caseless matching."""
    decomposed = normalize("NFD", posixpath.normpath(path))
    return normalize("NFD", decomposed.casefold())


def archive_members(upstream: tarfile.TarFile) -> dict[str, tarfile.TarInfo]:
    members = {}
    for member in upstream:
        path = canonical_path_key(member.name)
        if path.startswith("/") or ".." in member.name.split("/") or (path == "." and not member.isdir()):
            raise ValueError(f"Invalid Foundry archive member path: {member.name}.")
        if path in members:
            raise ValueError(f"Duplicate Foundry archive member path: {member.name} conflicts with {members[path].name}.")
        members[path] = member

    for path, member in members.items():
        parent = posixpath.dirname(path)
        while parent:
            entry = members.get(parent)
            if entry is not None and not entry.isdir():
                raise ValueError(
                    f"Conflicting Foundry archive member path: {member.name} is below non-directory {entry.name}."
                )
            parent = posixpath.dirname(parent)
    return members


def inspect_archive(upstream: tarfile.TarFile, *, scan: bool) -> tuple[dict[str, str], dict[str, list[str]]]:
    licences: dict[str, str] = {}
    licence_paths = set()
    hits: dict[str, list[str]] = {}
    for member in sorted(archive_members(upstream).values(), key=lambda entry: entry.name):
        if not member.isfile():
            continue
        path = member.name.removeprefix("package/")
        basename = PurePosixPath(path).name
        is_licence = basename.upper().startswith(LICENCE_PREFIXES)
        suffix = PurePosixPath(path).suffix
        if not is_licence and (not scan or suffix not in SOURCE_SUFFIXES | {".map"}):
            continue
        with upstream.extractfile(member) as stream:
            payload = stream.read()
        compressed = is_licence and suffix == ".gz"
        if compressed:
            payload = gzip.decompress(payload)
        try:
            source = payload.decode("utf-8")
        except UnicodeDecodeError as error:
            raise ValueError(f"Foundry archive entry {member.name} is not UTF-8 text.") from error
        if is_licence:
            if not source.removeprefix("\ufeff").strip():
                raise ValueError(f"Blank Foundry licence text: {member.name}.")
            label = f"{path} (decompressed)" if compressed else path
            key = canonical_path_key(label)
            if key in licence_paths:
                raise ValueError(f"Conflicting Foundry licence path: {label}.")
            licence_paths.add(key)
            licences[label] = source
        elif suffix == ".map":
            scan_source_map(path, json.loads(source), hits)
        else:
            scan_source(path, source, hits)
    return licences, hits


def scan_source_map(path: str, source_map: dict, hits: dict[str, list[str]]) -> None:
    for index, section in enumerate(source_map.get("sections", [])):
        if "map" in section:
            scan_source_map(f"{path}#{index}", section["map"], hits)
    for name, content in zip(source_map.get("sources", []), source_map.get("sourcesContent") or []):
        if content is not None:
            scan_source(f"{path}::{name}", content, hits)


def scan_source(path: str, source: str, hits: dict[str, list[str]]) -> None:
    for lineno, line in enumerate(source.splitlines(), 1):
        text = line.strip().lstrip("/*!").strip().removesuffix("*/").rstrip()
        if SIGNAL.search(text) or COPYRIGHT.match(text):
            hits.setdefault(text, []).append(f"{path}:{lineno}")


def resolve_hits(
    hits: dict[str, dict[str, list[str]]],
    licences: dict[str, dict[str, str]],
    rules: dict[str, dict[str, dict]],
) -> dict[str, list[dict]]:
    report = {}
    unresolved = []
    for name, markers in hits.items():
        package_licences = licences[name]
        rows = [
            {"kind": "licence-file", "file": file, "disposition": "noticed", "notice": f"{name}:{file}"}
            for file in package_licences
        ]
        for text, locations in markers.items():
            rule = rules.get(name, {}).get(text)
            if rule and locations == rule["locations"]:
                resolution = {key: value for key, value in rule.items() if key != "locations"}
                if resolution["disposition"] == "noticed":
                    package, file = resolution["notice"].split(":", 1)
                    if not all(anchor in licences[package][file] for anchor in resolution["anchors"]):
                        raise ValueError(f"Missing licence evidence for {name}: {text}")
                elif resolution["disposition"] not in {"not-third-party", "outside-served-output"}:
                    raise ValueError(f"Invalid attribution disposition for {name}: {text}")
                if not resolution["reason"].strip():
                    raise ValueError(f"Missing attribution reason for {name}: {text}")
            elif not rule and COPYRIGHT.match(text) and (
                file := next((file for file, body in package_licences.items() if text in body), None)
            ):
                resolution = {"disposition": "noticed", "notice": f"{name}:{file}", "reason": "Exact copyright in notice."}
            else:
                unresolved.append(f"{name} {locations[0]}: {text}")
                continue
            rows.append({"kind": "source-marker", "text": text, "locations": locations, **resolution})
        report[name] = rows
    if unresolved:
        raise ValueError("Unresolved frontend attributions:\n" + "\n".join(unresolved))
    return report


def licence_section(name: str, package: dict, licences: dict[str, str]) -> str:
    if not licences:
        raise ValueError(f"Foundry package {name}@{package['version']} has no licence file.")
    body = "\n".join(f"Upstream {path}:\n{text}" for path, text in licences.items())
    return f"{name} {package['version']} — {package['license']}\n\n{body}"


def archive_package(upstream: tarfile.TarFile) -> dict:
    with upstream.extractfile("package/package.json") as stream:
        return json.load(stream)


def unscanned_notice_sections(
    locked: dict[tuple[str, str], dict],
    audited: dict[str, dict],
    licences: dict[str, dict[str, str]],
    archives: dict[str, bytes],
    licence_sources: dict,
) -> dict[tuple[str, str], str]:
    sources = {}
    for source, rule in licence_sources.items():
        if source not in audited or not isinstance(rule, dict) or not rule.get("reason"):
            raise ValueError(f"Invalid Foundry shared licence source: {source}.")
        releases = rule.get("packages", {})
        optional = rule.get("optionalDependencies", False)
        if not isinstance(releases, dict) or not isinstance(optional, bool) or not (releases or optional):
            raise ValueError(f"Foundry shared licence source {source} needs package releases or optional dependencies.")
        if optional:
            with tarfile.open(fileobj=io.BytesIO(archives[source]), mode="r:gz") as upstream:
                publisher = archive_package(upstream)
            for name, version in publisher["optionalDependencies"].items():
                sources[name, version] = (source, publisher["repository"])
        for name, version in releases.items():
            if not isinstance(version, str):
                raise ValueError(f"Foundry shared licence source for {name} needs an exact version.")
            sources[name, version] = (source, None)

    def render(key: tuple[str, str]) -> tuple[tuple[str, str], str]:
        name, version = key
        package = locked[key]
        archive = verified_archive(f"{name}@{version}", package)
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as upstream:
            files, _ = inspect_archive(upstream, scan=False)
            if not files and key in sources:
                source, repository = sources[key]
                publisher = archive_package(upstream)
                if (publisher.get("name"), publisher.get("version"), publisher.get("license")) != (
                    name, version, audited[source]["license"],
                ) or package["license"] != audited[source]["license"] or (
                    repository is not None and publisher.get("repository") != repository
                ):
                    raise ValueError(f"Foundry shared licence source {source} does not match {name}@{version}.")
                files = {
                    f"{source}@{audited[source]['version']}/{path}": content
                    for path, content in licences[source].items()
                }
        return key, licence_section(name, package, files)

    audited_releases = {(name, row["version"]) for name, row in audited.items()}
    keys = sorted(locked.keys() - audited_releases)
    with ThreadPoolExecutor(max_workers=8) as workers:
        return dict(workers.map(render, keys))


def rendered_frontend_notices(
    locked: dict[tuple[str, str], dict],
    packages: dict[str, dict],
    supplemental: dict[str, dict[str, Any]],
    rules: dict,
    licence_sources: dict,
) -> tuple[dict[tuple[str, str], str], dict]:
    licences = {}
    hits = {}
    sections = {}
    archives = {}
    for name, package in (packages | supplemental).items():
        if embedded := package.get("embedded"):
            origin = embedded["archive"]
            path = embedded["path"]
            if package["integrity"] != packages[origin]["integrity"]:
                raise ValueError(f"Embedded licence for {name} needs the current archive integrity for {origin}.")
            with tarfile.open(fileobj=io.BytesIO(archives[origin]), mode="r:gz") as upstream:
                with upstream.extractfile(f"package/{path}") as stream:
                    source = stream.read().decode("utf-8")
            _, start, remaining = source.partition(embedded["start"])
            licence, end, _ = remaining.partition(embedded["end"])
            if not start or not end:
                raise ValueError(f"Missing embedded licence for {name} in {origin}:{path}.")
            licences[name] = {path: start + licence}
        else:
            archive = verified_archive(name, package)
            with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as upstream:
                licences[name], markers = inspect_archive(upstream, scan=name in packages)
            if name in packages:
                archives[name] = archive
                hits[name] = markers
        sections[name, package["version"]] = licence_section(name, package, licences[name])
    sections.update(unscanned_notice_sections(locked, packages, licences, archives, licence_sources))
    findings = resolve_hits(hits, licences, rules)
    report = {
        "schemaVersion": 1,
        "packages": {
            name: {"version": row["version"], "integrity": row["integrity"], "findings": findings[name]}
            for name, row in packages.items()
        },
        "supplemental": {name: list(licences[name]) for name in supplemental},
    }
    return sections, report


def frontend_notices(*, refresh: bool) -> tuple[str, dict[str, str], str]:
    manifest = json.loads(FRONTEND_NOTICE_MANIFEST.read_bytes())
    if not isinstance(manifest, dict) or not manifest:
        raise ValueError("Foundry frontend notices need a package manifest.")
    provenance = json.loads(OPENAPI_PROVENANCE.read_bytes())
    if not isinstance(provenance, dict):
        raise ValueError("Foundry OpenAPI provenance must be an object.")
    generator_package, output = provenance.get("package"), provenance.get("output")
    if not isinstance(generator_package, str) or not generator_package:
        raise ValueError("Foundry OpenAPI provenance needs a generator package.")
    if not isinstance(output, str) or not re.fullmatch(r"src/(?:[\w-]+/)*[\w-]+", output):
        raise ValueError("Foundry OpenAPI provenance needs a relative output directory under src.")
    if not refresh and generator_package not in manifest:
        raise ValueError(f"Missing Foundry frontend notice manifest entry for generated code from {generator_package}.")
    attribution = json.loads(ATTRIBUTION_RULES.read_bytes())
    if (
        not isinstance(attribution, dict)
        or attribution.get("schemaVersion") != 1
        or not isinstance(attribution.get("supplemental"), dict)
        or not isinstance(attribution.get("rules"), dict)
    ):
        raise ValueError("Foundry attribution rules need schema version 1, supplemental archives and dispositions.")
    supplemental = attribution["supplemental"]
    licence_sources = attribution.get("licenceSources", {})
    if not isinstance(licence_sources, dict):
        raise ValueError("Foundry shared licence sources must be an object.")
    locked = locked_frontend_packages()
    packages = audited_frontend_packages(locked, dict.fromkeys([*manifest, generator_package]))
    supplemental_releases = {(name, row["version"]): row for name, row in supplemental.items()}
    if locked.keys() & supplemental_releases.keys() or packages.keys() & supplemental.keys():
        raise ValueError("Foundry supplemental attributions overlap with locked or audited packages.")
    rendered, report = rendered_frontend_notices(locked, packages, supplemental, attribution["rules"], licence_sources)
    all_packages = locked | supplemental_releases
    digests = {key: frontend_section_digest(section, all_packages[key]) for key, section in rendered.items()}
    packaged_digests = {name: digests[name, row["version"]] for name, row in packages.items()}
    expected = FRONTEND_SECTION.join([FRONTEND_INTRODUCTION, *rendered.values()])
    report["noticeSha256"] = hashlib.sha256(expected.encode()).hexdigest()
    audit = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if not refresh:
        notices = FRONTEND_NOTICES.read_bytes().decode("utf-8")
        introduction, *sections = notices.split(FRONTEND_SECTION)
        if introduction != FRONTEND_INTRODUCTION:
            raise ValueError("Foundry frontend notices need the generated introduction.")
        check_frontend_notices(sections, digests, all_packages)
        if manifest != packaged_digests or notices != expected:
            raise ValueError("Foundry frontend notices or their manifest differ from the locked tarballs.")
        if ATTRIBUTION_REPORT.read_bytes() != audit.encode():
            raise ValueError("Foundry attribution report differs from the integrity-verified archives.")
    return expected, packaged_digests, audit


def render_npm_notices(notices: str, frontend: str) -> str:
    heading = "\nNPM LOCKFILE LICENCE METADATA\n"
    appendix = "\n" + FRONTEND_HEADING
    before, start, remainder = notices.partition(heading)
    _, end, after = remainder.partition(appendix)
    if not start or not end:
        raise ValueError("THIRD-PARTY-NOTICES is missing its npm inventory or frontend appendix heading")
    if re.search(r"(?m)^.+ \| .*/package-lock\.json[ \t]*$", before + after):
        raise ValueError("THIRD-PARTY-NOTICES has npm rows outside the npm inventory")

    packages = [item for _, item in npm_components(one_per_lock_entry=True)]
    mpl_names = sorted({item["name"] for item in packages if item["license"] == "MPL-2.0"})
    mpl_licenses = fill(
        f"Packages declaring MPL-2.0 in the npm locks: {', '.join(mpl_names)}.",
        width=78,
        break_on_hyphens=False,
        break_long_words=False,
    )
    rows = sorted(
        (item["baloot:lockfile"], item["name"], item["version"], item["license"])
        for item in packages
    )
    lines = [
        "Generated by: python scripts/generate_supply_chain.py --notices",
        mpl_licenses,
        "",
        "Columns: component | version | declared licence | source",
        *(
            f"{name} | {version} | {license_value} | {source}"
            for source, name, version, license_value in rows
        ),
        "",
    ]
    return before + start + "\n".join(lines) + "\n\n" + frontend


def card_components() -> list[tuple[dict[str, Any], dict[str, Any]]]:
    import yaml

    config = yaml.safe_load((ROOT / "configs/assets/card_packs.yaml").read_text(encoding="utf-8"))
    configured = config["packs"]
    values = []
    for manifest_path in sorted((ROOT / "assets/cards/packs").glob("*/manifest.json")):
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        pack_id = str(data.get("packId") or manifest_path.parent.name)
        settings = configured.get(pack_id, {})
        enabled = bool(settings.get("enabled", False))
        license_value = str(data.get("licenseStatus") or settings.get("license_status") or "NOASSERTION")
        if enabled and license_value in UNRESOLVED:
            raise RuntimeError(f"enabled card pack has unresolved license: {pack_id}")
        values.append(
            component(
                kind="data",
                name=pack_id,
                version=str(data.get("schemaVersion", 1)),
                license_value=license_value,
                scope="asset" if enabled else "excluded-unresolved-asset",
                properties={
                    "baloot:asset-kind": "playing-card-pack",
                    "baloot:enabled": str(enabled).lower(),
                    "baloot:released": str(enabled).lower(),
                    "baloot:source": str(data.get("source") or ""),
                    "baloot:manifest": str(manifest_path.relative_to(ROOT)).replace("\\", "/"),
                    "baloot:manifest-sha256": sha256(manifest_path),
                },
            )
        )
    return values


def bundled_asset_components() -> list[tuple[dict[str, Any], dict[str, Any]]]:
    values = []
    fonts_path = ROOT / "assets/fonts/manifest.json"
    fonts = json.loads(fonts_path.read_text(encoding="utf-8"))
    font_licenses = {"noto": "OFL-1.1", "dejavu": "Bitstream-Vera-and-Arev"}
    for family, package in sorted(fonts["packages"].items()):
        license_file = ROOT / "assets/fonts" / package["license"]
        if not license_file.is_file():
            raise RuntimeError(f"font license file is missing: {license_file}")
        files = {
            name: detail["sha256"]
            for name, detail in sorted(fonts["fonts"].items())
            if detail["family"] == family
        }
        values.append(
            component(
                kind="data",
                name=f"font-family-{family}",
                version=str(package["version"]),
                license_value=font_licenses[family],
                scope="asset",
                properties={
                    "baloot:asset-kind": "font",
                    "baloot:files": files,
                    "baloot:license-file": str(license_file.relative_to(ROOT)).replace("\\", "/"),
                    "baloot:license-sha256": sha256(license_file),
                    "baloot:manifest-sha256": sha256(fonts_path),
                    "baloot:released": "true",
                },
            )
        )

    voice_manifests = (
        ROOT / "assets/audio/voice_packs/ar_sa_baloot_v1/generated-manifest.json",
        ROOT / "assets/audio/voice_packs/ar_sa_baloot_v2_smooth/manifest.json",
    )
    for manifest_path in voice_manifests:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        pack_id = str(data.get("packId") or manifest_path.parent.name)
        provenance = str(data.get("provenance") or data.get("license") or "")
        if not provenance:
            raise RuntimeError(f"voice pack provenance is unresolved: {pack_id}")
        values.append(
            component(
                kind="data",
                name=pack_id,
                version=str(data.get("schemaVersion", 1)),
                license_value="BalootX-project-generated",
                scope="asset",
                properties={
                    "baloot:asset-kind": "voice-pack",
                    "baloot:provenance": provenance,
                    "baloot:manifest": str(manifest_path.relative_to(ROOT)).replace("\\", "/"),
                    "baloot:manifest-sha256": sha256(manifest_path),
                    "baloot:released": "true",
                },
            )
        )

    professional_path = ROOT / "assets/video/professional/manifest.json"
    professional = json.loads(professional_path.read_text(encoding="utf-8"))
    license_value = str(professional.get("licenseStatus") or "NOASSERTION")
    if license_value in UNRESOLVED:
        raise RuntimeError("professional video asset license is unresolved")
    values.append(
        component(
            kind="data",
            name=str(professional["assetSet"]),
            version=str(professional.get("schemaVersion", 1)),
            license_value=license_value,
            scope="asset",
            properties={
                "baloot:asset-kind": "professional-video-svg",
                "baloot:generation": str(professional["generation"]),
                "baloot:assets": professional["assets"],
                "baloot:manifest-sha256": sha256(professional_path),
                "baloot:released": "true",
            },
        )
    )
    return values


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sbom-output", default="release/sbom.cdx.json")
    parser.add_argument("--license-output", default="release/license-inventory.json")
    parser.add_argument(
        "--notices", action="store_true", help="Regenerate the npm inventory in THIRD-PARTY-NOTICES"
    )
    parser.add_argument("--check", action="store_true", help="Check --notices without writing")
    parser.add_argument(
        "--refresh-frontend-notices", action="store_true",
        help="Regenerate Foundry notices and section digests from integrity-verified locked tarballs",
    )
    arguments = parser.parse_args()
    if arguments.check and not arguments.notices:
        parser.error("--check requires --notices")
    if arguments.refresh_frontend_notices and (not arguments.notices or arguments.check):
        parser.error("--refresh-frontend-notices requires --notices without --check")
    if arguments.notices:
        output = ROOT / "THIRD-PARTY-NOTICES"
        current = output.read_bytes().decode("utf-8")
        try:
            frontend, digests, audit = frontend_notices(refresh=arguments.refresh_frontend_notices)
            rendered = render_npm_notices(current, frontend)
            if arguments.check and SERVED_FRONTEND_NOTICES.read_bytes() != frontend.encode():
                raise ValueError("The served Foundry frontend notice differs from the public notice.")
        except (KeyError, OSError, ValueError, tarfile.TarError) as error:
            raise SystemExit(str(error)) from error
        if arguments.check:
            if current != rendered:
                raise SystemExit(
                    "THIRD-PARTY-NOTICES differs from the npm locks. "
                    "Run python scripts/generate_supply_chain.py --notices."
                )
        else:
            if arguments.refresh_frontend_notices:
                FRONTEND_NOTICE_MANIFEST.write_text(
                    json.dumps(digests, indent=2) + "\n", encoding="utf-8", newline="\n"
                )
                ATTRIBUTION_REPORT.write_bytes(audit.encode())
                FRONTEND_NOTICES.write_bytes(frontend.encode())
                SERVED_FRONTEND_NOTICES.write_bytes(frontend.encode())
            output.write_text(rendered, encoding="utf-8", newline="\n")
        return

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pairs = [
        *python_components(pyproject),
        *npm_components(),
        *card_components(),
        *bundled_asset_components(),
    ]
    components = [pair[0] for pair in pairs]
    licenses = [pair[1] for pair in pairs]

    epoch = os.environ.get("SOURCE_DATE_EPOCH")
    created = (
        datetime.fromtimestamp(int(epoch), timezone.utc)
        if epoch
        else datetime.now(timezone.utc)
    )
    project_version = pyproject["project"]["version"]
    serial_seed = hashlib.sha256(f"baloot-platform:{project_version}".encode()).hexdigest()[:32]
    serial = str(uuid.UUID(serial_seed))
    sbom = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": f"urn:uuid:{serial}",
        "version": 1,
        "metadata": {
            "timestamp": created.isoformat().replace("+00:00", "Z"),
            "component": {"type": "application", "name": "baloot-platform", "version": project_version},
            "properties": [
                {"name": "baloot:scope", "value": "Python requirements, npm lockfiles, bundled fonts, card packs, voice packs, and professional video assets"},
                {"name": "baloot:system-dependencies", "value": "FFmpeg and C++20 runtime are externally supplied and recorded by exact release evidence"},
            ],
        },
        "components": components,
    }
    inventory = {
        "schemaVersion": 3,
        "status": "passed",
        "componentCount": len(licenses),
        "unresolvedReleasedComponents": [],
        "components": licenses,
        "proofBoundary": "Inventory is generated from declared Python requirements, npm lockfiles, and bundled asset manifests. It does not itself approve the external Remotion production license.",
    }

    sbom_output = (ROOT / arguments.sbom_output).resolve()
    license_output = (ROOT / arguments.license_output).resolve()
    sbom_output.parent.mkdir(parents=True, exist_ok=True)
    license_output.parent.mkdir(parents=True, exist_ok=True)
    sbom_output.write_text(json.dumps(sbom, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    license_output.write_text(json.dumps(inventory, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(sbom_output)


if __name__ == "__main__":
    main()
