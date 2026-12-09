"""Derive Linux and required Windows selections from pytest declarations."""

import ast
from pathlib import Path

MARKERS = {
    "pytest.mark.requires_windows": "windows",
    "pytest.mark.requires_capped_windows": "capped-windows",
}


def windows_routes(root: Path, file: str) -> tuple[dict[str, str], bool]:
    source = (root / file).read_bytes()
    if b"requires_windows" not in source and b"requires_capped_windows" not in source:
        return {}, False
    tests: dict[str, str | None] = {}

    def visit(statements, prefix, inherited=None):
        for item in statements:
            if isinstance(item, ast.ClassDef) and item.name.startswith("Test"):
                visit(item.body, prefix + item.name + "::", inherited)
            if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) or not item.name.startswith("test_"):
                continue
            marks = [MARKERS[unparsed] for decorator in item.decorator_list
                     if (unparsed := ast.unparse(decorator)) in MARKERS]
            if len(marks) > 1:
                raise ValueError(f"conflicting Windows profiles: {prefix}{item.name}")
            tests[prefix + item.name] = marks[0] if marks else inherited

    body = ast.parse(source, filename=file).body
    module_marks = [
        MARKERS[mark] for item in body if isinstance(item, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "pytestmark" for target in item.targets)
        for value in (item.value.elts if isinstance(item.value, (ast.List, ast.Tuple)) else (item.value,))
        if (mark := ast.unparse(value)) in MARKERS
    ]
    if len(module_marks) > 1:
        raise ValueError(f"conflicting Windows profiles: {file}")
    visit(body, file + "::", module_marks[0] if module_marks else None)
    routes = {node: profile for node, profile in tests.items() if profile is not None}
    return routes, bool(routes) and set(routes) == set(tests)


def windows_inventory(root: Path) -> tuple[dict[str, set[str]], set[str]]:
    profiles = {"windows": set(), "capped-windows": set()}
    dedicated = set()
    for path in sorted((root / "tests").glob("test_*.py")):
        file = path.relative_to(root).as_posix()
        routes, windows_only = windows_routes(root, file)
        for node, profile in routes.items():
            profiles[profile].add(node)
        if windows_only:
            dedicated.add(file)
    return profiles, dedicated


def windows_bases(nodes) -> set[str]:
    return {node.split("[", 1)[0] for node in nodes}
