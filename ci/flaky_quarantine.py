"""Validate the CI quarantine and identify the exact call failures it covers."""

import ast
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from collections import deque
from hashlib import sha256
import inspect
import json
from pathlib import Path
import re
from types import TracebackType
from urllib.parse import unquote, urlsplit

from ci.critical_review import POLICY_PATH as CRITICAL_PATHS, PYTEST_MODULE, path_patterns

ROOT = Path(__file__).resolve().parents[1]
POLICY = "ci/flaky-quarantine.json"
ENABLED = "BALOOT_CI_FLAKY_QUARANTINE"
PROTECTED_MARKER = "quarantine_protected"
ELIGIBLE_MARKER = "quarantine_eligible"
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
    r"permissions?|operator[-_]audit|privacy|private|sensitive|secrets?|credentials?|redact[a-z]*|consent|"
    r"migrat[a-z]*|upgrad[a-z]*|concurren[a-z]*|parallel|leases?|lock(?:s|ed|ing)?|fenc[a-z]*|reclaim[a-z]*|"
    r"stale[-_]writes?|etags?|optimistic|readers?|writers?|races?|idempoten[a-z]*|rls|"
    r"safety|observer[a-z]*|disclos[a-z]*|publish[a-z]*|publication|never_post|tenant[a-z]*|"
    r"access|roles?|commit_screen|release_readiness|release_completeness)(?:$|[^a-z0-9])",
    re.IGNORECASE,
)
_SUITE_FIELDS = {"body", "orelse", "finalbody", "handlers", "cases"}
_MARKDOWN_LINK = re.compile(r"\]\(([^\s()]+)\)")
_HEADING = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$", re.MULTILINE)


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


def _section(markdown: str, anchor: str) -> str:
    if not anchor:
        return markdown
    headings = list(_HEADING.finditer(markdown))
    for index, heading in enumerate(headings):
        slug = re.sub(r"[^\w -]", "", heading[2].lower()).replace(" ", "-")
        if slug == anchor:
            end = next((later.start() for later in headings[index + 1:] if len(later[1]) <= len(heading[1])),
                       len(markdown))
            return markdown[heading.end():end]
    return ""


def _enforcement_tests(root: Path) -> set[str]:
    agents = root / "AGENTS.md"
    table = _section(agents.read_text(encoding="utf-8"), "project-limits")
    if "| Limit | Reason and what to do | Enforcement |" not in table:
        raise ValueError("cannot locate the AGENTS.md Project limits enforcement table")
    cells = [line.split("|")[-2] for line in table.splitlines() if line.startswith("|") and line.endswith("|")]
    links = deque((agents, link) for link in _MARKDOWN_LINK.findall("\n".join(cells)))
    visited = set()
    tests = set()
    while links:
        source, link = links.popleft()
        url = urlsplit(link)
        if url.scheme or url.netloc:
            continue
        target = (source.parent / unquote(url.path)).resolve() if url.path else source
        if not target.is_relative_to(root) or (target, url.fragment) in visited:
            continue
        visited.add((target, url.fragment))
        relative = target.relative_to(root).as_posix()
        if PYTEST_MODULE.fullmatch(relative.encode()):
            tests.add(relative)
        elif target.suffix.lower() == ".md" and target.is_file():
            content = _section(target.read_text(encoding="utf-8"), unquote(url.fragment))
            links.extend((target, ref) for ref in _MARKDOWN_LINK.findall(content))
    return tests


def _declares_eligibility(file: Path, node: str) -> bool:
    parts = node.split("[", 1)[0].split("::")[1:]
    body = _source_tree(file.read_bytes()).body
    for parent in parts[:-1]:
        classes = [item for item in body if isinstance(item, ast.ClassDef) and item.name == parent]
        if len(classes) != 1:
            return False
        body = classes[0].body
    definitions = [item for item in body if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                   and item.name == parts[-1]]
    if len(definitions) != 1:
        return False
    marks = {ast.unparse(mark) for mark in definitions[0].decorator_list}
    return f"pytest.mark.{ELIGIBLE_MARKER}" in marks and f"pytest.mark.{PROTECTED_MARKER}" not in marks


def protected_paths(root: Path, *, checkout: Path | None = None) -> set[str]:
    root = root.resolve()
    checkout = root if checkout is None else checkout
    config = json.loads((root / CRITICAL_PATHS).read_bytes())
    critical = [
        pattern for name, globs in config["classes"].items()
        for pattern in path_patterns(globs, name, CRITICAL_PATHS)
    ]
    inventory = (file.relative_to(checkout).as_posix() for file in (checkout / "tests").glob("test_*.py"))
    paths = {path for path in inventory if any(pattern.fullmatch(path) for pattern in critical)}
    for workflow in (root / ".github/workflows").glob("*.y*ml"):
        paths.update(match.decode("ascii") for match in PYTEST_MODULE.findall(workflow.read_bytes()))
    return paths | _enforcement_tests(root)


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
        protected = protected_paths(root, checkout=checkout) if rows else set()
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
            if match["path"] in protected or _PROTECTED_NAME.search(node.split("[", 1)[0]):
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
            if not _declares_eligibility(checkout / match["path"], node):
                raise ValueError(f"test does not declare quarantine eligibility: {node}")
            entries[node] = {**row, "active": today < expires}
        except (OSError, SyntaxError, ValueError) as exc:
            raise ValueError(f"{POLICY} entry {index}: {exc}") from exc
    return entries


@lru_cache(maxsize=16)
def _source_tree(source: bytes) -> ast.AST:
    return ast.parse(source)


def _bounds(node):
    return (node.lineno, node.col_offset), (node.end_lineno, node.end_col_offset)


def _site_shape(node):
    fields = []
    for name, value in ast.iter_fields(node):
        if name in _SUITE_FIELDS:
            continue
        if isinstance(value, ast.AST):
            value = ast.dump(value)
        elif isinstance(value, list):
            value = [ast.dump(item) if isinstance(item, ast.AST) else repr(item) for item in value]
        else:
            value = repr(value)
        fields.append((name, value))
    return type(node).__name__, fields


def _site_path(scope, site):
    parents = {}
    for parent in ast.walk(scope):
        for name, value in ast.iter_fields(parent):
            siblings = value if isinstance(value, list) else [value]
            for child in siblings:
                if isinstance(child, ast.AST):
                    parents[child] = parent, name, siblings

    path = []
    while site != scope:
        parent, field, siblings = parents[site]
        shape = _site_shape(site)
        equivalent = [node for node in siblings if type(node) is type(site) and _site_shape(node) == shape]
        # Ordinals identify repeated sites only while their surrounding suite is
        # unchanged. AST dumps include branch contents but omit source locations.
        context = (
            [ast.dump(node) if isinstance(node, ast.AST) else node for node in siblings]
            if len(equivalent) > 1 else []
        )
        path.append((field, shape, equivalent.index(site), context))
        site = parent
    return path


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
    site = max((node for node in ast.walk(scope) if encloses(node)), key=innermost, default=None)
    if site is None or site == scope:
        return None
    return sha256(json.dumps(_site_path(scope, site)).encode("utf-8")).hexdigest()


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
