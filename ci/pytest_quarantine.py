"""Report quarantined pytest calls without treating their assertions as passes."""

from html import escape
import os
from pathlib import Path

import pytest

from ci import flaky_quarantine

_ENTRIES = pytest.StashKey[dict]()


def pytest_configure(config):
    if os.environ.get(flaky_quarantine.ENABLED) == "1":
        try:
            config.stash[_ENTRIES] = flaky_quarantine.load()
        except ValueError as exc:
            raise pytest.UsageError(str(exc)) from exc


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_collection_modifyitems(config, items):
    entries = config.stash.get(_ENTRIES, {})
    initial_items = tuple(items) if entries else ()
    result = yield
    if not entries:
        return result
    collected = {item.nodeid for item in initial_items}
    whole_paths = [(config.invocation_params.dir / arg).resolve() for arg in config.args if "::" not in arg]
    for node in entries.keys() - collected:
        path = config.rootpath / node.split("::", 1)[0]
        if any(path.is_relative_to(whole_path) for whole_path in whole_paths):
            raise pytest.UsageError(f"{flaky_quarantine.POLICY} node was not collected: {node}")
    for item in initial_items:
        if item.nodeid in entries and item.get_closest_marker(flaky_quarantine.PROTECTED_MARKER):
            raise pytest.UsageError(f"{flaky_quarantine.POLICY} names a protected test: {item.nodeid}")
    return result


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    report = yield
    row = item.config.stash.get(_ENTRIES, {}).get(item.nodeid)
    if row is None:
        return report
    if (report.when == "call" and report.failed and row["active"]
            and call.excinfo is not None and not hasattr(report, "wasxfail")):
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


def pytest_report_teststatus(report):
    if getattr(report, "quarantined_failure", False):
        return "quarantined", "Q", "QUARANTINED FAILURE"
    return None


def pytest_terminal_summary(terminalreporter):
    for report in terminalreporter.stats.get("quarantined", ()):
        terminalreporter.write_sep("-", f"QUARANTINED FAILURE {report.nodeid}")
        terminalreporter.write_line(str(report.longrepr))
