from __future__ import annotations

from baloot_platform.observability import configure_service_logging, service_startup


def main() -> None:
    configure_service_logging()
    with service_startup("mcp"):
        # Import the adapter here so opening the task store is covered by the launcher.
        from baloot_platform.service.mcp_server import _run

        _run()
