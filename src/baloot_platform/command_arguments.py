from __future__ import annotations

import argparse
from typing import NoReturn


class SafeArgumentParser(argparse.ArgumentParser):
    def error(self, _message: str) -> NoReturn:
        # argparse's diagnostic can contain raw command-line values.
        self.usage_error("Invalid arguments. Use --help for valid options.")

    def usage_error(self, message: str) -> NoReturn:
        """Exit with an application-authored usage message."""
        super().error(message)
