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
import hashlib
import io
import json
import os
import re
import tarfile
import tomllib
import uuid
from collections.abc import Iterable
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path, PurePosixPath
from textwrap import fill
from typing import Any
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
    + "\nUpstream licences for the dependencies listed in the Foundry notice manifest.\n"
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


def locked_frontend_packages(names: Iterable[str]) -> dict[str, dict[str, str]]:
    packages = json.loads(FOUNDRY_LOCK.read_bytes())["packages"]
    locked = {}
    for name in names:
        suffix = f"node_modules/{name}"
        entries = [row for path, row in packages.items() if path == suffix or path.endswith(f"/{suffix}")]
        identities = {(row["version"], row["license"], row["integrity"]) for row in entries}
        if len(identities) != 1:
            raise ValueError(f"Foundry frontend notice for {name} needs one locked version, licence and integrity.")
        locked[name] = entries[0]
    return locked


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
    sections: list[str], digests: dict[str, str], packages: dict[str, dict[str, str]],
) -> None:
    seen = set()
    for section in sections:
        heading = section.split("\n", 1)[0]
        package_heading, _, licence = heading.partition(" — ")
        name, _, version = package_heading.rpartition(" ")
        if name not in packages or name in seen:
            raise ValueError(f"Unexpected or duplicate Foundry frontend notice section: {heading}.")
        seen.add(name)
        package = packages[name]
        if (version, licence) != (package["version"], package["license"]):
            raise ValueError(
                f"Foundry frontend notice for {name} has {version} ({licence}) "
                f"but the lock has {package['version']} ({package['license']})."
            )
        if frontend_section_digest(section, package) != digests[name]:
            raise ValueError(f"Foundry frontend notice for {name} differs from the locked tarball.")
    if missing := packages.keys() - seen:
        raise ValueError(f"Missing Foundry frontend notice sections for: {', '.join(sorted(missing))}.")


def inspect_archive(upstream: tarfile.TarFile, *, scan: bool) -> tuple[dict[str, str], dict[str, list[str]]]:
    licences: dict[str, str] = {}
    hits: dict[str, list[str]] = {}
    for member in sorted(upstream, key=lambda entry: entry.name):
        if not member.isfile() or not member.name.startswith("package/"):
            continue
        path = member.name.removeprefix("package/")
        basename = PurePosixPath(path).name
        is_licence = basename.upper().startswith(LICENCE_PREFIXES)
        suffix = PurePosixPath(path).suffix
        if not is_licence and (not scan or suffix not in SOURCE_SUFFIXES | {".map"}):
            continue
        with upstream.extractfile(member) as stream:
            source = stream.read().decode("utf-8")
        if is_licence:
            licences[path] = source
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

def rendered_frontend_notices(
    packages: dict[str, dict[str, str]], supplemental: dict[str, dict[str, Any]], rules: dict,
) -> tuple[dict[str, str], dict]:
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
        if not licences[name]:
            raise ValueError(f"Foundry package {name} has no licence file.")
        body = "\n".join(f"Upstream {path}:\n{text}" for path, text in licences[name].items())
        sections[name] = f"{name} {package['version']} — {package['license']}\n\n{body}"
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
    packages = locked_frontend_packages(dict.fromkeys([*manifest, generator_package]))
    if packages.keys() & supplemental.keys():
        raise ValueError("Foundry attribution sources overlap with packages in the bundle.")
    rendered, report = rendered_frontend_notices(packages, supplemental, attribution["rules"])
    all_packages = packages | supplemental
    digests = {name: frontend_section_digest(section, all_packages[name]) for name, section in rendered.items()}
    packaged_digests = {name: digests[name] for name in packages}
    expected = FRONTEND_SECTION.join([FRONTEND_INTRODUCTION, *rendered.values()])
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
