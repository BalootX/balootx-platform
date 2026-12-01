from __future__ import annotations

import os

import uvicorn
from starlette.types import ASGIApp

from baloot_platform.observability import configure_service_logging


def serve_http(app: ASGIApp | str, *, host: str, port: int, log_level: str) -> None:
    configure_service_logging()
    uvicorn.run(
        app,
        host=host,
        port=port,
        reload=False,
        access_log=False,
        log_level=log_level,
        log_config=None,
    )


def main() -> None:
    serve_http(
        # The app opens database pools at import, after logging is configured.
        "baloot_platform.service.api:app",
        host=os.environ.get("BALOOT_HOST", "0.0.0.0"),
        port=int(os.environ.get("BALOOT_PORT", "8080")),
        # Uvicorn sends its WebSocket access lines through the error logger.
        log_level="warning",
    )
