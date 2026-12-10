"""Resolve the project-limit evidence and the repository code a pytest file reaches."""

import ast
from collections import deque
from importlib.util import resolve_name
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit

from ci.critical_review import PYTEST_MODULE

_HEADING = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$", re.MULTILINE)
_DESTINATION = r"<([^>]+)>|([^\s()<>]+)"
_DEFINITION = re.compile(rf"^ {{0,3}}\[([^\]\n]+)\]:[ \t]*(?:{_DESTINATION}).*$", re.MULTILINE)
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})[^\n]*\n.*?^ {0,3}\1[ \t]*$", re.MULTILINE | re.DOTALL)
_LINK = re.compile(
    rf"(?<!\\)\[([^\]\n]+)\](?:\((?:{_DESTINATION})(?:[ \t]+[^\n)]*)?\)|[ \t]*\[([^\]\n]*)\])?"
    r"|<(https?://[^>]+)>|(`+[^`\n]*`+)"
)
# Consume escapes before looking for a cell boundary to preserve escaped link labels.
_TABLE_SEPARATOR = re.compile(r"\\.|(\|)")
_EXECUTION_HOOKS = {
    "pytest_fixture_setup", "pytest_runtest_protocol", "pytest_runtest_setup",
    "pytest_runtest_call", "pytest_pyfunc_call", "pytest_runtest_teardown",
}
_DYNAMIC = {
    "eval", "exec", "compile", "__import__", "getattr", "import_module", "importorskip", "run_path",
    "open", "read_text", "read_bytes", "getfixturevalue", "usefixtures", "globals", "locals", "vars",
}
_INDIRECT_MODULES = {"ctypes", "grpc", "httpx", "importlib", "requests", "runpy", "socket", "subprocess"}


def _path_parts(node: ast.AST) -> tuple[str, ...]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return (node.value,)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        if right := _path_parts(node.right):
            return _path_parts(node.left) + right
    return ()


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
    raise ValueError(f"cannot resolve enforcement section #{anchor}")


def _links(text: str, document: str) -> list[str]:
    def key(label):
        label = re.sub(r"\\([\\|])", r"\1", label)
        return " ".join(label.split()).casefold()

    targets = {}
    for definition in _DEFINITION.finditer(_FENCE.sub("", document)):
        label, angle, plain = definition.groups()
        targets.setdefault(key(label), angle or plain)
    text = _DEFINITION.sub("", _FENCE.sub("", text))
    links = []
    for match in _LINK.finditer(text):
        label, angle, plain, reference, autolink, code = match.groups()
        if code:
            continue
        destination = angle or plain or autolink
        if destination:
            links.append(destination)
        elif label.strip() not in {"", "x", "X"}:
            resolved = targets.get(key(reference or label))
            if not resolved:
                raise ValueError(f"cannot resolve enforcement reference [{reference or label}]")
            links.append(resolved)
    return links


def enforcement_tests(authority: Path, checkout: Path) -> set[str]:
    agents = (authority / "AGENTS.md").read_text(encoding="utf-8")
    rows = [line.strip() for line in _section(agents, "project-limits").splitlines()]
    header = "| Limit | Reason and what to do | Enforcement |"
    if header not in rows:
        raise ValueError("cannot locate the AGENTS.md Project limits enforcement table")
    cells = []
    for line in rows[rows.index(header) + 1:]:
        if not line:
            break
        separators = [match.start() for match in _TABLE_SEPARATOR.finditer(line) if match[1]]
        if not separators or separators[0] != 0:
            separators.insert(0, -1)
        if separators[-1] != len(line) - 1:
            separators.append(len(line))
        if len(separators) != 4:
            raise ValueError("cannot resolve a row of the AGENTS.md Project limits enforcement table")
        cells.append(line[separators[-2] + 1:separators[-1]])
    pending = deque(("AGENTS.md", link) for link in _links("\n".join(cells), agents))
    visited = set()
    tests = set()
    while pending:
        source, reference = pending.popleft()
        url = urlsplit(reference)
        fragment = unquote(url.fragment)
        if url.netloc or url.scheme:
            address = url.path.split("/")
            if url.hostname != "github.com" or "/".join(address[1:3]).casefold() != "balootx/balootx-platform":
                continue
            if len(address) < 6 or address[3] not in {"blob", "tree"}:
                continue
            target = authority / unquote("/".join(address[5:]))
        else:
            target = authority / Path(source).parent / unquote(url.path) if url.path else authority / source
        target = target.resolve()
        if not target.is_relative_to(authority):
            raise ValueError(f"enforcement link leaves the repository: {source}")
        relative = target.relative_to(authority).as_posix()
        if (relative, fragment) in visited:
            continue
        visited.add((relative, fragment))
        if target.suffix.lower() == ".md":
            document = target.read_text(encoding="utf-8")
            pending.extend((relative, link) for link in _links(_section(document, fragment), document))
            continue
        local = checkout / relative
        if not (target.exists() or local.exists()):
            raise ValueError(f"cannot resolve enforcement target {relative}")
        if PYTEST_MODULE.fullmatch(relative.encode()):
            tests.add(relative)
        if target.suffix in {".py", ".yml", ".yaml"}:
            content = (target if target.is_file() else local).read_bytes()
            tests.update(match.decode("ascii") for match in PYTEST_MODULE.findall(content))
    return tests


class CriticalCoverage:
    """Conservatively classify a test file's imports and referenced source paths."""

    def __init__(self, checkout: Path, patterns):
        self.checkout = checkout.resolve()
        self.patterns = patterns
        self.module_roots = [self.checkout / part for part in ("src", "sdk/python", "tests", ".")]
        self.dependencies: dict[Path, set[Path] | None] = {}

    def _critical(self, path: Path) -> bool:
        relative = path.relative_to(self.checkout).as_posix()
        return any(pattern.fullmatch(relative) for pattern in self.patterns)

    def _modules(self, name: str) -> set[Path]:
        files = set()
        for root in self.module_roots:
            parts = name.split(".")
            for end in range(1, len(parts) + 1):
                module = root.joinpath(*parts[:end])
                files.update(path for path in (module.with_suffix(".py"), module / "__init__.py")
                             if path.is_file())
        return files

    def _imports(self, file: Path, tree: ast.AST) -> set[Path] | None:
        dependencies = set()
        package = next((file.parent.relative_to(root).as_posix().replace("/", ".")
                        for root in self.module_roots if file.is_relative_to(root)), "")
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if node.level:
                    try:
                        module = resolve_name("." * node.level + module, package)
                    except ImportError:
                        return None
                names = [module] + [f"{module}.{alias.name}" for alias in node.names if alias.name != "*"]
                if any(alias.name == "*" for alias in node.names):
                    return None
            else:
                continue
            for name in names:
                if name.split(".")[0] in _INDIRECT_MODULES:
                    return None
                files = self._modules(name)
                if not files and name.split(".")[0] in {"baloot_platform", "tests", "scripts", "ci"}:
                    return None
                dependencies.update(files)
        return dependencies

    def _dependencies(self, file: Path) -> set[Path] | None:
        try:
            tree = ast.parse(file.read_bytes(), filename=file.name)
        except (OSError, SyntaxError, ValueError):
            return None
        dependencies = self._imports(file, tree)
        if dependencies is None:
            return None
        for node in ast.walk(tree):
            if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_")
                    and (node.args.posonlyargs or node.args.args or node.args.kwonlyargs)):
                # Pytest may inject fixtures from outside the file's import graph.
                return None
            if (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in _DYNAMIC
                    or isinstance(node, ast.Attribute) and node.attr in _DYNAMIC
                    or isinstance(node, ast.Call) and not isinstance(node.func, (ast.Name, ast.Attribute))):
                # A dynamic target can be saved under an ordinary alias before it is called.
                return None
            candidate = "/".join(_path_parts(node))
            if re.fullmatch(r"[\w.-]+(?:/[\w.-]+)+", candidate):
                path = (self.checkout / candidate).resolve()
                if path.is_relative_to(self.checkout) and self._critical(path):
                    return None
        return dependencies

    def _implicit_contexts(self, test: Path) -> list[Path] | None:
        """Include pytest context that can execute code without a declared test argument."""
        contexts = []
        for directory in (test.parent, *test.parent.parents):
            if not directory.is_relative_to(self.checkout):
                break
            conftest = directory / "conftest.py"
            if not conftest.is_file():
                continue
            try:
                tree = ast.parse(conftest.read_bytes(), filename=conftest.name)
            except (OSError, SyntaxError, ValueError):
                return None
            if any(
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in _EXECUTION_HOOKS
                or isinstance(node, ast.alias) and (node.asname or node.name) in _EXECUTION_HOOKS
                or isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id in _EXECUTION_HOOKS
                or isinstance(node, ast.keyword) and (
                    node.arg == "autouse" and not (isinstance(node.value, ast.Constant) and node.value.value is False)
                    or node.arg == "specname" and (
                        not isinstance(node.value, ast.Constant) or node.value.value in _EXECUTION_HOOKS
                    )
                )
                for node in ast.walk(tree)
            ):
                contexts.append(conftest)
        return contexts

    def protects(self, relative: str) -> bool:
        seen = set()
        test = self.checkout / relative
        contexts = self._implicit_contexts(test)
        if contexts is None:
            return True
        pending = [test, *contexts]
        while pending:
            file = pending.pop().resolve()
            if file in seen:
                continue
            seen.add(file)
            if not file.is_relative_to(self.checkout) or self._critical(file):
                return True
            if file not in self.dependencies:
                self.dependencies[file] = self._dependencies(file)
            dependencies = self.dependencies[file]
            if dependencies is None:
                return True
            pending.extend(dependencies - seen)
        return False
