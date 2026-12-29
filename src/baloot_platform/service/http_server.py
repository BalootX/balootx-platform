from __future__ import annotations

import os

import uvicorn
from starlette.types import ASGIApp

from baloot_platform.observability import configure_service_logging, service_log_config, service_startup


def serve_http(app: ASGIApp | str, *, host: str, port: int, log_level: str, factory: bool = False) -> None:
    uvicorn.run(
        app,
        host=host,
        port=port,
        reload=False,
        access_log=False,
        log_level=log_level,
        log_config=service_log_config(),
        factory=factory,
    )


def create_api_app() -> ASGIApp:
    with service_startup("api"):
        from baloot_platform.service.api import CONTAINER, app

        CONTAINER.resolve()
        return app


def main() -> None:
    configure_service_logging()
    with service_startup("api"):
        serve_http(
            "baloot_platform.service.http_server:create_api_app",
            host=os.environ.get("BALOOT_HOST", "0.0.0.0"),
            port=int(os.environ.get("BALOOT_PORT", "8080")),
            # Uvicorn sends its WebSocket access lines through the error logger.
            log_level="warning",
            factory=True,
        )
