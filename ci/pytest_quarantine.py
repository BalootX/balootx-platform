"""Report quarantined pytest calls without treating their assertions as passes."""

from html import escape
import os
from pathlib import Path

import _pytest
import pytest

from ci import flaky_quarantine
from ci.quarantine_protection import CriticalCoverage, EXECUTION_HOOKS

_ENTRIES = pytest.StashKey[dict]()
_SELECTED = pytest.StashKey[set[str]]()
_CALLS = pytest.StashKey[set[str]]()
_SKIPPED = pytest.StashKey[set[str]]()
_SOURCE = pytest.StashKey[str | None]()
_BUILTIN_PYTEST = Path(_pytest.__file__).resolve().parent


def _protected_hook(item, coverage):
    # Use the item's actual hook registrations, including conftest plugins and entry points.
    for name in sorted(EXECUTION_HOOKS):
        hooks = item.config.hook if name == "pytest_runtest_protocol" else item.ihook
        for implementation in getattr(hooks, name).get_hookimpls():
            code = getattr(implementation.function, "__code__", None)
            if code is None:
                return name
            file = Path(code.co_filename).resolve()
            if file.is_relative_to(_BUILTIN_PYTEST):
                continue
            if (
                not file.is_relative_to(coverage.checkout)
                or coverage.protects(file.relative_to(coverage.checkout).as_posix())
            ):
                return name
    return None


def pytest_configure(config):
    if os.environ.get(flaky_quarantine.ENABLED) == "1":
        try:
            config.stash[_ENTRIES] = flaky_quarantine.load()
        except ValueError as exc:
            raise pytest.UsageError(str(exc)) from exc
        config.stash[_CALLS] = set()
        config.stash[_SKIPPED] = set()
        if config.stash[_ENTRIES]:
            config.stash[_SOURCE] = flaky_quarantine.source_tree_digest(config.rootpath)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_collection_modifyitems(session, config, items):
    entries = config.stash.get(_ENTRIES, {})
    initial_items = tuple(items) if entries else ()
    result = yield
    if not entries or session.testsfailed:
        return result
    selected = {item.nodeid for item in items}
    required = entries.keys() & {item.nodeid for item in initial_items}
    explicit_nodes = set(config.args)
    whole_paths = [(config.invocation_params.dir / arg).resolve() for arg in config.args if "::" not in arg]
    for node in entries:
        path = config.rootpath / node.split("::", 1)[0]
        if node in explicit_nodes or any(path.is_relative_to(whole_path) for whole_path in whole_paths):
            required.add(node)
    if missing := required - selected:
        raise pytest.UsageError(f"{flaky_quarantine.POLICY} nodes were not collected or were deselected: {', '.join(sorted(missing))}")
    coverage = CriticalCoverage(config.rootpath, flaky_quarantine._critical_sources(config.rootpath))
    for item in initial_items:
        if item.nodeid not in entries:
            continue
        if item.get_closest_marker(flaky_quarantine.PROTECTED_MARKER):
            raise pytest.UsageError(f"{flaky_quarantine.POLICY} names a protected test: {item.nodeid}")
        if (item.get_closest_marker("usefixtures")
                or flaky_quarantine.has_unclassified_fixtures(item.path, getattr(item, "fixturenames", []))):
            raise pytest.UsageError(f"{flaky_quarantine.POLICY} has an unclassified fixture context: {item.nodeid}")
        if hook := _protected_hook(item, coverage):
            raise pytest.UsageError(f"{flaky_quarantine.POLICY} has a protected or unclassified {hook} hook: {item.nodeid}")
        if not any(mark.name == flaky_quarantine.ELIGIBLE_MARKER for mark in item.own_markers):
            raise pytest.UsageError(f"{flaky_quarantine.POLICY} test does not declare quarantine eligibility: {item.nodeid}")
    config.stash[_SELECTED] = required
    return result


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    report = yield
    entries = item.config.stash.get(_ENTRIES, None)
    if entries is None:
        return report
    if (report.when == "call" and report.failed and call.excinfo is not None
            and not hasattr(report, "wasxfail")):
        report.failure_signature = flaky_quarantine.failure_signature(
            call.excinfo.value, item.nodeid, call.excinfo.value.__traceback__, item.config.rootpath,
        )
    row = entries.get(item.nodeid)
    if row is None:
        return report
    if report.skipped or hasattr(report, "wasxfail"):
        item.config.stash[_SKIPPED].add(item.nodeid)
    elif report.when == "call":
        item.config.stash[_CALLS].add(item.nodeid)
    signature = getattr(report, "failure_signature", None)
    if (signature and signature["sourceTreeSha256"] == item.config.stash.get(_SOURCE, None)
            and flaky_quarantine.covers_signature(row, signature)):
        report.quarantined_failure = True
        # Pytest's session counts failed reports. Preserve the failure separately
        # for the terminal and phase receipts without triggering that counter.
        report.outcome = "passed"
    if report.when == "call" or not report.passed:
        outcome = "failed (non-blocking)" if getattr(report, "quarantined_failure", False) else report.outcome
        status = "active" if row["active"] else "expired"
        # Each worker appends a complete, escaped Markdown line to its job summary.
        if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
            node = escape(item.nodeid)
            line = f"- Flaky quarantine ({status}, expires {row['expires']} UTC): <code>{node}</code> "
            line += f"**{report.when} {outcome}** · [Bug]({row['bug']})\n"
            with Path(summary).open("a", encoding="utf-8") as output:
                output.write(line)
    return report


@pytest.hookimpl(tryfirst=True)
def pytest_sessionfinish(session):
    if session.config.option.collectonly:
        return
    stash = session.config.stash
    missing = stash.get(_SELECTED, set()) - stash.get(_CALLS, set())
    skipped = stash.get(_SKIPPED, set())
    if missing or skipped:
        terminal = session.config.pluginmanager.get_plugin("terminalreporter")
        if terminal is not None:
            terminal.write_line(f"{flaky_quarantine.POLICY} nodes require a complete call: {', '.join(sorted(missing | skipped))}")
        if session.exitstatus == pytest.ExitCode.OK:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_report_teststatus(report):
    if getattr(report, "quarantined_failure", False):
        return "quarantined", "Q", "QUARANTINED FAILURE"
    return None


def pytest_terminal_summary(terminalreporter):
    for report in terminalreporter.stats.get("quarantined", ()):
        terminalreporter.write_sep("-", f"QUARANTINED FAILURE {report.nodeid}")
        terminalreporter.write_line(str(report.longrepr))
