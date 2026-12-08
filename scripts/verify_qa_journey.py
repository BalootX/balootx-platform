"""Require complete Go and Foundry evidence for a hosted QA journey."""

from collections import defaultdict
from glob import glob
import json
from pathlib import Path
from struct import unpack_from
import sys
from typing import BinaryIO
from xml.etree import ElementTree
from zlib import crc32


GO_PACKAGE = "github.com/example/baloot-platform-sdk-go"
GO_TESTS = (
    "TestResearchBundleSelectorsPreserveLegacyReads",
    "TestResearchRenderRequestsForwardObserverSeat",
    "TestResearchRecipeMutationsGenerateOnlyAbsentIdempotencyKeys",
    "TestResearchRecipeListCursorAndTypedPagePreserveLegacyCallers",
    "TestResearchResultOperatorAuditDecodesTypedResponse",
    "TestResearchResultFiltersCoverV4SemanticFacets",
)
FOUNDRY_PROJECTS = {"desktop-chrome", "mobile-touch-chrome"}
FOUNDRY_SPEC = "foundry_ortools_operator.spec.ts"
FOUNDRY_TEST = (
    "ACC-19 exact request and disclosed alternative › "
    "the disclosed target-wins-trick-6 alternative diagnoses its first result"
)
FOUNDRY_SCREENSHOT_PAIRS = {
    f"alternate-first-result-{view}.png": f"alternate-first-result-{view}-state.png"
    for view in ("estimate", "terminal-run", "terminal-result")
}
FOUNDRY_SCREENSHOTS = set(FOUNDRY_SCREENSHOT_PAIRS) | set(FOUNDRY_SCREENSHOT_PAIRS.values())
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_MAX_INTEGER = (1 << 31) - 1


def verify_go(receipt: Path) -> None:
    phases = defaultdict(list)
    with receipt.open(encoding="utf-8") as stream:
        for line in stream:
            event = json.loads(line)
            action = event["Action"]
            test = event.get("Test")
            if event["Package"] != GO_PACKAGE or action in {"fail", "skip"}:
                raise ValueError("Go SDK package or test failed to complete successfully")
            if action == "output" and test is None and event["Output"].rstrip().endswith("\t(cached)"):
                raise ValueError("Go SDK receipt contains cached results")
            if action in {"start", "run", "pass"}:
                phases[test].append(action)
    for name in GO_TESTS:
        if phases.get(name) != ["run", "pass"]:
            raise ValueError(f"Go SDK receipt requires one run and pass for {name}")
    if phases.get(None) != ["start", "pass"] or action != "pass" or test is not None:
        raise ValueError("Go SDK receipt requires one final package pass")


def _passed_count(group: ElementTree.Element, count: int) -> bool:
    return group.get("tests") == str(count) and all(group.get(field) == "0" for field in ("skipped", "errors", "failures"))


def _verify_png_chunks(image: BinaryIO, filename: str) -> None:
    has_image_data = False
    while True:
        header = image.read(8)
        if not header:
            raise ValueError(f"Foundry screenshot is missing PNG IEND: {filename}")
        if len(header) != 8:
            raise ValueError(f"Foundry screenshot has a truncated PNG chunk header: {filename}")
        length, chunk = unpack_from(">I4s", header)
        if length > PNG_MAX_INTEGER:
            raise ValueError(f"Foundry screenshot has an invalid PNG chunk length: {filename}")
        if chunk == b"IHDR":
            raise ValueError(f"Foundry screenshot has a repeated PNG IHDR: {filename}")

        checksum = crc32(chunk)
        remaining = length
        while remaining:
            block = image.read(min(remaining, 64 * 1024))
            if not block:
                raise ValueError(f"Foundry screenshot has a truncated PNG chunk: {filename}")
            checksum = crc32(block, checksum)
            remaining -= len(block)
        stored_checksum = image.read(4)
        if len(stored_checksum) != 4:
            raise ValueError(f"Foundry screenshot has a truncated PNG chunk CRC: {filename}")
        if stored_checksum != checksum.to_bytes(4, "big"):
            raise ValueError(f"Foundry screenshot has an invalid PNG chunk CRC: {filename}")

        if chunk == b"IEND":
            if length != 0 or image.read(1):
                raise ValueError(f"Foundry screenshot has an invalid PNG IEND: {filename}")
            if not has_image_data:
                raise ValueError(f"Foundry screenshot is missing PNG IDAT data: {filename}")
            return
        if chunk == b"IDAT" and length > 0:
            has_image_data = True


def _png_height(path: Path) -> int:
    with path.open("rb") as image:
        if image.read(len(PNG_SIGNATURE)) != PNG_SIGNATURE:
            raise ValueError(f"Foundry screenshot is not a PNG: {path.name}")
        # IHDR is the first chunk: 8 bytes of framing, 13 bytes of data and 4 bytes of CRC.
        header = image.read(25)
        if len(header) != 25:
            raise ValueError(f"Foundry screenshot is missing a complete PNG IHDR: {path.name}")
        length, chunk, width, height = unpack_from(">I4sII", header)
        if length != 13 or chunk != b"IHDR":
            raise ValueError(f"Foundry screenshot has an invalid PNG IHDR: {path.name}")
        if header[-4:] != crc32(header[4:-4]).to_bytes(4, "big"):
            raise ValueError(f"Foundry screenshot has an invalid PNG IHDR CRC: {path.name}")
        if width == 0 or height == 0:
            raise ValueError(f"Foundry screenshot must have non-zero PNG dimensions: {path.name}")
        if max(width, height) > PNG_MAX_INTEGER:
            raise ValueError(f"Foundry screenshot PNG dimensions exceed {PNG_MAX_INTEGER}: {path.name}")
        _verify_png_chunks(image, path.name)
        return height


def verify_foundry(receipt: Path, screenshot_glob: str) -> None:
    report = ElementTree.parse(receipt).getroot()
    suites = report.findall("testsuite")
    if (report.tag != "testsuites" or len(suites) != len(FOUNDRY_PROJECTS)
            or {suite.get("hostname") for suite in suites} != FOUNDRY_PROJECTS):
        raise ValueError("Foundry receipt requires one suite for each journey project")
    if not _passed_count(report, len(FOUNDRY_PROJECTS)) or not all(_passed_count(suite, 1) for suite in suites):
        raise ValueError("Foundry receipt requires complete passing browser results")
    if (len(report.findall(".//testcase")) != len(FOUNDRY_PROJECTS)
            or any(report.find(f".//{tag}") is not None for tag in ("skipped", "error", "failure"))):
        raise ValueError("Foundry receipt contains an incomplete browser result")
    for suite in suites:
        cases = suite.findall("testcase")
        if (len(cases) != 1 or cases[0].get("name") != FOUNDRY_TEST
                or cases[0].get("classname") != FOUNDRY_SPEC):
            raise ValueError("Foundry receipt requires the named journey in each browser project")

    screenshots = [Path(path) for path in glob(screenshot_glob)]
    expected_count = len(FOUNDRY_PROJECTS) * len(FOUNDRY_SCREENSHOTS)
    if len(screenshots) != expected_count:
        raise ValueError(f"Foundry requires {expected_count} screenshots across its browser projects, found {len(screenshots)}")
    for project in sorted(FOUNDRY_PROJECTS):
        views = [path for path in screenshots if path.parent.name.endswith(f"-{project}")]
        if ({path.name for path in views} != FOUNDRY_SCREENSHOTS
                or len({path.parent for path in views}) != 1):
            raise ValueError(f"Foundry screenshot set differs for {project}")
        heights = {path.name: _png_height(path) for path in views}
        for full_page, state in FOUNDRY_SCREENSHOT_PAIRS.items():
            if heights[state] >= heights[full_page]:
                raise ValueError(
                    f"Foundry {project} state screenshot {state} ({heights[state]}px) must be shorter "
                    f"than {full_page} ({heights[full_page]}px)"
                )


if __name__ == "__main__":
    try:
        match sys.argv[1:]:
            case ["go", receipt]:
                verify_go(Path(receipt))
            case ["foundry", receipt, screenshot_glob]:
                verify_foundry(Path(receipt), screenshot_glob)
            case _:
                raise ValueError("expected go <jsonl> or foundry <junit> <screenshot glob>")
    except (OSError, ValueError, KeyError, TypeError, ElementTree.ParseError) as error:
        raise SystemExit(f"QA journey evidence rejected: {error}") from None
