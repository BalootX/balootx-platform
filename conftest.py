"""Hosted test policy shared by the repository's pytest entry points."""

import os


pytest_plugins = ("ci.pytest_budgets",) if os.environ.get("BALOOT_CI_TEST_BUDGETS") == "1" else ()
