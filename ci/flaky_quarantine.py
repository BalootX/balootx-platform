"""Validate the CI quarantine and identify the exact call failures it covers."""

import ast
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import re
from types import TracebackType

ROOT = Path(__file__).resolve().parents[1]
POLICY = "ci/flaky-quarantine.json"
ENABLED = "BALOOT_CI_FLAKY_QUARANTINE"
PROTECTED_MARKER = "quarantine_protected"
MAX_TESTS = 10
DURATION = timedelta(days=14)

_TEST_NODE = re.compile(
    r"(?P<path>tests/test_[A-Za-z0-9_]+\.py)::(?:[A-Za-z_][A-Za-z0-9_]*::)*"
    r"test_[A-Za-z0-9_]+(?:\[[^\x00-\x1f\x7f]+\])?"
)
_REPO = r"https://github\.com/(?P<repo>[\w.-]+/[\w.-]+)"
ISSUE = re.compile(rf"{_REPO}/issues/(?P<id>[1-9][0-9]*)", re.ASCII)
RUN = re.compile(rf"{_REPO}/actions/runs/(?P<id>[1-9][0-9]*)", re.ASCII)
_PROTECTED_NAME = re.compile(
    r"(?:^|[^a-z0-9])(?:auth|authz|authenticat[a-z]*|authoriz[a-z]*|unauth[a-z]*|"
    r"permissions?|privacy|private|sensitive|secrets?|credentials?|redact[a-z]*|"
    r"migrat[a-z]*|concurren[a-z]*|races?|idempoten[a-z]*|rls|"
    r"safety|observer[a-z]*|publish[a-z]*|publication|never_post|tenant[a-z]*|"
    r"access|roles?|commit_screen|release_readiness|release_completeness)(?:$|[^a-z0-9])",
    re.IGNORECASE,
)
_CI_TEST = re.compile(
    r"tests/test_(?:ci_\w+|repository_structure|media_render_artifact|heavy_pytest|isolated_pytest|local_cpu_launcher)\.py"
)
_SERVICE_BOUNDARIES = {"tests/test_mcp_builtin.py", "tests/test_v8_api_sakka.py"}
_CONCURRENCY = re.compile(r"(?<![a-z0-9])(?:leases?|lock(?:s|ed|ing)?|mutex(?:es)?|semaphores?|fenc[a-z]*|"
                          r"reclaim[a-z]*|readers?|writers?|races?|concurren[a-z]*|threads?|atomic|cas)(?![a-z0-9])", re.I)
_CAMEL_CASE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate key: {key}")
        obj[key] = value
    return obj


def _utc_date(value: str) -> date:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("expected a UTC date in YYYY-MM-DD format")
    return date.fromisoformat(value)


def _enforcement_tests(root: Path) -> set[str]:
    limits = (root / "AGENTS.md").read_text(encoding="utf-8").split("## Project limits\n", 1)
    if len(limits) != 2 or "| Limit | Reason and what to do | Enforcement |" not in limits[1]:
        raise ValueError("cannot locate the AGENTS.md Project limits enforcement table")
    table = limits[1].split("\n## ", 1)[0]
    return set(re.findall(r"\]\((tests/[^)]+\.py)(?:#[^)]+)?\)", table))


def _runner_exclusions(root: Path) -> set[str]:
    policy = (root / "ci/expected-pytest-skips.txt").read_text(encoding="utf-8")
    return set(re.findall(r"^(?:setup|call) (.+?) # ", policy, re.MULTILINE))


def _concurrency_signal(name: str) -> bool:
    return bool(_CONCURRENCY.search(_CAMEL_CASE.sub("_", name)))


def _test_functions(body, prefix=""):
    for statement in body:
        if isinstance(statement, ast.ClassDef):
            yield from _test_functions(statement.body, f"{prefix}{statement.name}::")
        elif isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)) and statement.name.startswith("test_"):
            yield f"{prefix}{statement.name}", statement


def concurrency_tests(path: Path) -> set[str]:
    """Inventory concurrency signals in names and in APIs or state a test exercises."""
    tests = set()
    for name, function in _test_functions(ast.parse(path.read_bytes(), str(path)).body):
        identifiers = [name, path.stem]
        for part in ast.walk(function):
            if isinstance(part, ast.Name):
                identifiers.append(part.id)
            elif isinstance(part, ast.Attribute):
                identifiers.append(part.attr)
            elif isinstance(part, ast.keyword) and part.arg:
                identifiers.append(part.arg)
            elif isinstance(part, ast.Constant) and isinstance(part.value, str):
                identifiers.append(part.value)
        if any(map(_concurrency_signal, identifiers)):
            tests.add(name)
    return tests


def _valid_reason(reason: dict) -> bool:
    if not isinstance(reason, dict) or set(reason) != {
        "kind", "summary", "commit", "passedRun", "failedRun", "passedArtifact", "failedArtifact", "signature",
    }:
        return False
    if not all(isinstance(reason[key], str) for key in ("kind", "summary", "commit", "passedRun", "failedRun")):
        return False
    passed, failed = (RUN.fullmatch(reason[key]) for key in ("passedRun", "failedRun"))
    signature = reason["signature"]
    return bool(
        reason["kind"] in {"sameCommit", "prRepeat", "prIndependent"}
        and reason["summary"].strip() and re.fullmatch(r"[0-9a-f]{40}", reason["commit"])
        and passed and failed and passed["id"] != failed["id"]
        and all(type(reason[key]) is int and reason[key] > 0 for key in ("passedArtifact", "failedArtifact"))
        and reason["passedArtifact"] != reason["failedArtifact"]
        and isinstance(signature, dict) and set(signature) == {"exception", "messageSha256", "location"}
        and isinstance(signature["exception"], str) and re.fullmatch(r"(?:[\w]+\.)+[\w]+", signature["exception"])
        and isinstance(signature["messageSha256"], str) and re.fullmatch(r"[0-9a-f]{64}", signature["messageSha256"])
        and _valid_location(signature["location"])
    )


def _valid_location(location: dict) -> bool:
    if not isinstance(location, dict) or set(location) != {"nodeid", "file", "function", "line"}:
        return False
    return (all(isinstance(location[key], str) and location[key] for key in ("nodeid", "file", "function"))
            and re.fullmatch(r"[A-Za-z0-9_./-]+\.py", location["file"]) is not None
            and all(part not in {"", ".", ".."} for part in location["file"].split("/"))
            and type(location["line"]) is int and location["line"] > 0)


def load(root: Path = ROOT, *, today: date | None = None) -> dict:
    """Return validated entries, including expired ones so CI still schedules them."""
    today = today if today is not None else datetime.now(UTC).date()
    try:
        document = json.loads((root / POLICY).read_bytes(), object_pairs_hook=_unique_object)
        if (not isinstance(document, dict) or set(document) != {"schemaVersion", "tests"}
                or type(document["schemaVersion"]) is not int or document["schemaVersion"] != 1):
            raise ValueError("expected schemaVersion 1 and a tests array")
        rows = document["tests"]
        if not isinstance(rows, list) or len(rows) > MAX_TESTS:
            raise ValueError(f"tests must be an array of at most {MAX_TESTS} entries")
        protected = _enforcement_tests(root) | _SERVICE_BOUNDARIES if rows else set()
        excluded = _runner_exclusions(root) if rows else set()
    except (OSError, ValueError) as exc:
        raise ValueError(f"{POLICY}: {exc}") from exc

    entries = {}
    concurrency = {}
    for index, row in enumerate(rows, 1):
        try:
            if not isinstance(row, dict) or set(row) != {"nodeid", "bug", "bugTriage", "reason", "added", "expires"}:
                raise ValueError("expected nodeid, bug, bugTriage, reason, added and expires")
            node = row["nodeid"]
            match = _TEST_NODE.fullmatch(node) if isinstance(node, str) else None
            if not match or not (root / match["path"]).is_file() or node in entries:
                raise ValueError("expected a unique, exact repository pytest node ID")
            if (node in excluded or match["path"] in protected or _CI_TEST.fullmatch(match["path"])
                    or _PROTECTED_NAME.search(node.split("[", 1)[0])):
                raise ValueError(f"protected test: {node}")
            path, qualified = node.split("::", 1)
            if path not in concurrency:
                concurrency[path] = concurrency_tests(root / path)
            if qualified.split("[", 1)[0] in concurrency[path]:
                raise ValueError(f"protected concurrency test: {node}")
            if not isinstance(row["bug"], str) or not ISSUE.fullmatch(row["bug"]):
                raise ValueError("bug must link to a GitHub Bug issue")
            if type(row["bugTriage"]) is not int or row["bugTriage"] < 1:
                raise ValueError("bugTriage must be a publishing App comment ID")
            if not _valid_reason(row["reason"]):
                raise ValueError("reason must give a proof kind, a summary, a commit, distinct run links and artifact IDs, and a failure signature")
            if row["reason"]["signature"]["location"]["nodeid"] != node:
                raise ValueError("failure signature location must name the quarantined node")
            added, expires = _utc_date(row["added"]), _utc_date(row["expires"])
            if added > today or expires - added != DURATION:
                raise ValueError(f"added must be on or before today and expires must be added plus {DURATION.days} days")
            entries[node] = {**row, "active": today < expires}
        except (OSError, SyntaxError, ValueError) as exc:
            raise ValueError(f"{POLICY} entry {index}: {exc}") from exc
    return entries


def failure_signature(error: BaseException, node: str, traceback: TracebackType | None,
                      root: Path) -> dict | None:
    message = str(error)
    if not message.strip():
        return None
    location = None
    while traceback is not None:
        code = traceback.tb_frame.f_code
        path = (root / code.co_filename).resolve()
        if path.is_relative_to(root) and path.is_file():
            relative = path.relative_to(root).as_posix()
            if not relative.startswith((".venv/", "venv/")):
                location = {"nodeid": node, "file": relative, "function": code.co_qualname,
                            "line": traceback.tb_lineno}
        traceback = traceback.tb_next
    if location is None:
        return None
    kind = type(error)
    return {
        "exception": f"{kind.__module__}.{kind.__qualname__}",
        "messageSha256": sha256(message.encode("utf-8", errors="surrogatepass")).hexdigest(),
        "location": location,
    }


def covers_signature(row: dict | None, signature: dict | None) -> bool:
    return bool(signature and row and row["active"] and row["reason"]["signature"] == signature)


def allows_call_failure(node: str, event: dict) -> bool:
    if event["outcome"] != "quarantined" or event.get("xfail") or event["phase"] != "call":
        return False
    return covers_signature(load().get(node), event.get("failureSignature"))
