"""Apply the repository's test limits even when pytest disables autoload."""

import pytest
import pytest_timeout

from ci import test_budgets


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    manager = config.pluginmanager
    if not manager.is_registered(pytest_timeout):
        manager.register(pytest_timeout)
    for name in ("rerunfailures", "flaky", "repeat"):
        if manager.has_plugin(name):
            raise pytest.UsageError(f"The {name} plugin is incompatible with single-attempt hosted tests.")


def pytest_collection_modifyitems(items):
    budget = test_budgets.load()
    for item in items:
        seconds = test_budgets.python_timeout(budget, item.nodeid)
        # Tests also use process alarms for their own application deadlines.
        item.add_marker(pytest.mark.timeout(seconds, method="thread"), append=False)
