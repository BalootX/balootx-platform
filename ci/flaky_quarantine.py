"""Validate the CI quarantine and identify the exact call failures it covers."""

import ast
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from hashlib import sha256
import inspect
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
    r"migrat[a-z]*|concurren[a-z]*|leases?|lock(?:s|ed|ing)?|fenc[a-z]*|reclaim[a-z]*|"
    r"stale[-_]writes?|etags?|optimistic|readers?|writers?|races?|idempoten[a-z]*|rls|"
    r"safety|observer[a-z]*|publish[a-z]*|publication|never_post|tenant[a-z]*|"
    r"access|roles?|commit_screen|release_readiness|release_completeness)(?:$|[^a-z0-9])",
    re.IGNORECASE,
)
_CI_TEST = re.compile(
    r"tests/test_(?:ci_\w+|repository_structure|media_render_artifact|heavy_pytest|isolated_pytest|local_cpu_launcher)\.py"
)
_SERVICE_BOUNDARIES = {"tests/test_mcp_builtin.py", "tests/test_v8_api_sakka.py"}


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


def _valid_reason(reason: dict) -> bool:
    if not isinstance(reason, dict) or set(reason) != {
        "summary", "passedRun", "failedRun", "passedArtifact", "failedArtifact", "signature",
    }:
        return False
    if not all(isinstance(reason[key], str) for key in ("summary", "passedRun", "failedRun")):
        return False
    passed, failed = (RUN.fullmatch(reason[key]) for key in ("passedRun", "failedRun"))
    signature = reason["signature"]
    return bool(
        reason["summary"].strip()
        and passed and failed and passed["id"] != failed["id"]
        and all(type(reason[key]) is int and reason[key] > 0 for key in ("passedArtifact", "failedArtifact"))
        and reason["passedArtifact"] != reason["failedArtifact"]
        and isinstance(signature, dict) and set(signature) == {"nodeid", "exception", "messageSha256", "frames"}
        and isinstance(signature["exception"], str) and re.fullmatch(r"(?:[\w]+\.)+[\w]+", signature["exception"])
        and isinstance(signature["messageSha256"], str) and re.fullmatch(r"[0-9a-f]{64}", signature["messageSha256"])
        and isinstance(signature["frames"], list) and signature["frames"]
        and all(isinstance(frame, str) and re.fullmatch(r"[A-Za-z0-9_.\-/]+\.py::[\w.<>]+#[0-9a-f]{64}", frame)
                for frame in signature["frames"])
    )


def load(root: Path = ROOT, *, checkout: Path | None = None, today: date | None = None) -> dict:
    """Return validated entries, including expired ones so CI still schedules them."""
    today = today if today is not None else datetime.now(UTC).date()
    checkout = root if checkout is None else checkout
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
    for index, row in enumerate(rows, 1):
        try:
            if not isinstance(row, dict) or set(row) != {"nodeid", "bug", "reason", "added", "expires"}:
                raise ValueError("expected nodeid, bug, reason, added and expires")
            node = row["nodeid"]
            match = _TEST_NODE.fullmatch(node) if isinstance(node, str) else None
            if not match or not (checkout / match["path"]).is_file() or node in entries:
                raise ValueError("expected a unique, exact repository pytest node ID")
            if (node in excluded or match["path"] in protected or _CI_TEST.fullmatch(match["path"])
                    or _PROTECTED_NAME.search(node.split("[", 1)[0])):
                raise ValueError(f"protected test: {node}")
            if not isinstance(row["bug"], str) or not ISSUE.fullmatch(row["bug"]):
                raise ValueError("bug must link to a GitHub Bug issue")
            if not _valid_reason(row["reason"]):
                raise ValueError("reason must give a summary, distinct run links and artifact IDs, and a failure signature")
            if row["reason"]["signature"]["nodeid"] != node:
                raise ValueError("failure signature must name the quarantined node")
            added, expires = _utc_date(row["added"]), _utc_date(row["expires"])
            if added > today or expires - added != DURATION:
                raise ValueError(f"added must be on or before today and expires must be added plus {DURATION.days} days")
            entries[node] = {**row, "active": today < expires}
        except ValueError as exc:
            raise ValueError(f"{POLICY} entry {index}: {exc}") from exc
    return entries


@lru_cache(maxsize=16)
def _source_tree(source: bytes) -> ast.AST:
    return ast.parse(source)


def _bounds(node):
    return (node.lineno, node.col_offset), (node.end_lineno, node.end_col_offset)


def _statement_digest(path: Path, frame: TracebackType) -> str | None:
    position = inspect.getframeinfo(frame, context=0).positions
    if position is None or None in position:
        return None
    start = position.lineno, position.col_offset
    end = position.end_lineno, position.end_col_offset

    def encloses(node):
        if getattr(node, "end_lineno", None) is None:
            return False
        opening, closing = _bounds(node)
        return opening <= start <= end <= closing

    def innermost(node):
        opening, closing = _bounds(node)
        return opening[0], opening[1], -closing[0], -closing[1]

    tree = _source_tree(path.read_bytes())
    scopes = (node for node in ast.walk(tree)
              if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and encloses(node))
    scope = max(scopes, key=innermost, default=tree)
    statements = [node for node in ast.walk(scope) if isinstance(node, ast.stmt)]
    statement = max((node for node in statements if encloses(node)), key=innermost, default=None)
    if statement is None:
        return None

    # The AST removes formatting and line numbers. The occurrence distinguishes
    # repeated statements, and the position within the AST distinguishes inline calls.
    syntax = ast.dump(statement)
    occurrence = sum(type(node) is type(statement) and _bounds(node)[0] < _bounds(statement)[0]
                     and ast.dump(node) == syntax for node in statements)
    index, _ = max(((i, node) for i, node in enumerate(ast.walk(statement)) if encloses(node)),
                   key=lambda item: (innermost(item[1]), item[0]))
    return sha256(json.dumps([syntax, occurrence, index]).encode("utf-8")).hexdigest()


def failure_signature(error: BaseException, node: str, traceback: TracebackType | None,
                      root: Path) -> dict | None:
    message = " ".join(str(error).split())
    if not message:
        return None
    test_file, qualified = node.split("::", 1)
    test_name = qualified.split("[", 1)[0].replace("::", ".")
    frames = []
    while traceback is not None:
        code = traceback.tb_frame.f_code
        path = (root / code.co_filename).resolve()
        if path.is_relative_to(root) and path.is_file():
            relative = path.relative_to(root).as_posix()
            if (not relative.startswith((".venv/", "venv/"))
                    and (frames or (relative == test_file and code.co_qualname == test_name))):
                try:
                    statement = _statement_digest(path, traceback)
                except (OSError, SyntaxError, ValueError):
                    return None
                if statement is None:
                    return None
                frames.append(f"{relative}::{code.co_qualname}#{statement}")
        traceback = traceback.tb_next
    if not frames:
        return None
    kind = type(error)
    return {
        "nodeid": node,
        "exception": f"{kind.__module__}.{kind.__qualname__}",
        "messageSha256": sha256(message.encode("utf-8", errors="surrogatepass")).hexdigest(),
        "frames": frames,
    }


def covers_signature(row: dict | None, signature: dict | None) -> bool:
    return bool(signature and row and row["active"] and row["reason"]["signature"] == signature)


def allows_call_failure(node: str, event: dict) -> bool:
    if event["outcome"] != "quarantined" or event.get("xfail") or event["phase"] != "call":
        return False
    return covers_signature(load().get(node), event.get("failureSignature"))
