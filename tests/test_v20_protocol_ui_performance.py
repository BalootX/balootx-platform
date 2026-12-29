from __future__ import annotations

import argparse
import json
import logging
import os
import socket
import subprocess
import sys
import uuid
from importlib import import_module
from pathlib import Path
from textwrap import dedent
from types import ModuleType, SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from baloot_platform.observability import EVENT_LOGGER, Telemetry
from baloot_platform.service.mcp_server import TOOL_DEFINITIONS, create_http_app


_REQUEST_LOG_API_KEY = "synthetic-configured-key"


def test_v20_mcp_streamable_get_sse_and_tool_annotations(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("BALOOT_ENV", "test"); monkeypatch.setenv("BALOOT_DATA_DIR", str(tmp_path))
    client = TestClient(create_http_app())
    response = client.get("/mcp", headers={"Accept": "text/event-stream"})
    assert response.status_code == 200 and "text/event-stream" in response.headers["content-type"]
    assert "event: endpoint" in response.text and response.headers.get("mcp-session-id")
    assert all(set(item["annotations"]) == {"readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"} for item in TOOL_DEFINITIONS)


def test_v20_observability_rejects_sensitive_attributes():
    telemetry = Telemetry("v20-test")
    attrs = telemetry.attributes({"game_id": "G", "hidden_cards": "secret", "access_token": "token", "operation_id": "op"})
    assert attrs["baloot.game.id"] == "G" and attrs["baloot.operation.id"] == "op"
    assert not any("hidden" in key or "token" in key for key in attrs)


def _events(caplog):
    return [
        json.loads(record.getMessage())
        for record in caplog.records
        if record.name == EVENT_LOGGER.name
    ]


@pytest.mark.parametrize(
    ("method", "path", "api_key", "status"),
    [
        ("GET", "/healthz", "private-key", 200),
        ("GET", "/missing/private-name", None, 401),
        ("GET", "/missing/private-name", "private-key", 401),
        ("GET", "/missing/private-name", _REQUEST_LOG_API_KEY, 404),
        ("POST", "/api/v1/options", "private-key", 401),
        ("POST", "/api/v1/options", "private-key", 413),
    ],
)
def test_http_request_logs_contain_only_server_ids_and_status(
    monkeypatch, caplog, method, path, api_key, status
):
    from baloot_platform.service import api

    monkeypatch.setenv("BALOOT_MAX_BODY_BYTES", "1" if status == 413 else "1024")
    monkeypatch.setenv("BALOOT_API_KEY", _REQUEST_LOG_API_KEY)
    monkeypatch.setenv("BALOOT_RATE_LIMIT_PER_MINUTE", "0")
    caplog.set_level(logging.INFO, logger=EVENT_LOGGER.name)
    client = TestClient(api.app)
    headers = {"x-request-id": "private-caller-id"}
    if api_key is not None:
        headers["x-api-key"] = api_key
    response = client.request(
        method,
        f"{path}?ticket=private-query",
        headers=headers,
        content=b"private-body" if method == "POST" else None,
    )

    assert response.status_code == status
    request_id = response.headers["x-request-id"]
    assert uuid.UUID(request_id).version == 4
    assert _events(caplog) == [{
        "event": "request.response",
        "request_id": request_id,
        "transport": "http",
        "status_code": status,
    }]
    if status in {401, 413}:
        assert response.json()["requestId"] == request_id


def test_http_request_error_is_safe(monkeypatch, caplog):
    from baloot_platform.service import api

    def fail_identity(_token):
        raise RuntimeError("private-exception")

    monkeypatch.setattr(api.IDENTITY, "resolve", fail_identity)
    caplog.set_level(logging.INFO, logger=EVENT_LOGGER.name)
    client = TestClient(api.app, raise_server_exceptions=False)
    response = client.get("/healthz", headers={"x-request-id": "private-caller-id"})
    assert response.status_code == 500
    assert _events(caplog) == [{
        "event": "request.failed",
        "request_id": response.headers["x-request-id"],
        "transport": "http",
        "error_type": "RuntimeError",
    }]


@pytest.mark.parametrize(
    ("query", "room_present", "status", "close_code"),
    [
        ("access_token=private-token", False, 403, 4401),
        ("ticket=private-ticket", False, 403, 4404),
        ("ticket=private-ticket", True, 101, 4404),
    ],
)
def test_websocket_handshake_logs_are_safe(monkeypatch, caplog, query, room_present, status, close_code):
    from baloot_platform.service import api

    def consume(ticket, *, room_id):
        assert (ticket, room_id) == ("private-ticket", "private-room")
        return SimpleNamespace(subject_id="synthetic-subject")

    def missing_view(*_args, **_kwargs):
        raise KeyError("private-room")

    monkeypatch.setattr(api.WEBSOCKET_TICKETS, "consume", consume)
    monkeypatch.setattr(api.IDENTITY, "resolve_subject", lambda _: SimpleNamespace(subject_id="synthetic-subject"))
    # Missing rooms are rejected before upgrade (403/4404); a room present at
    # handshake upgrades (101) and closes with 4404 if it disappears on view.
    if room_present:
        monkeypatch.setattr(
            api.LIVE.store,
            "get",
            lambda room_id: SimpleNamespace(room_id=room_id) if room_id == "private-room" else None,
        )
        monkeypatch.setattr(api.LIVE, "view", missing_view)
    monkeypatch.delenv("BALOOT_WEBAUTHN_ORIGIN", raising=False)
    caplog.set_level(logging.INFO, logger=EVENT_LOGGER.name)
    client = TestClient(api.app)
    with pytest.raises(WebSocketDisconnect) as disconnected:
        with client.websocket_connect(
            f"/api/v1/live/rooms/private-room/events?{query}",
            headers={"x-request-id": "private-caller-id"},
        ) as socket:
            socket.receive_json()

    assert disconnected.value.code == close_code
    events = _events(caplog)
    assert len(events) == 1
    assert uuid.UUID(events[0].pop("request_id")).version == 4
    assert events[0] == {
        "event": "request.response",
        "transport": "websocket",
        "status_code": status,
    }


@pytest.fixture
def service_logs(monkeypatch, capsys):
    root = logging.getLogger()
    root_level, event_level = root.level, EVENT_LOGGER.level
    for logger in logging.Logger.manager.loggerDict.copy().values():
        if isinstance(logger, logging.Logger):
            monkeypatch.setattr(logger, "handlers", logger.handlers[:])
            monkeypatch.setattr(logger, "propagate", logger.propagate)
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(EVENT_LOGGER, "handlers", [])
    monkeypatch.setattr(EVENT_LOGGER, "propagate", True)
    monkeypatch.setattr(logging, "lastResort", logging.lastResort)
    try:
        yield capsys
    finally:
        root.setLevel(root_level)
        EVENT_LOGGER.setLevel(event_level)


def _launcher_process(root, *arguments, **environment):
    env = {**os.environ, "PYTHONPATH": str(root / "src"), "BALOOT_ROOT": str(root), **environment}
    return subprocess.run(
        [sys.executable, *arguments], cwd=root, env=env, capture_output=True, text=True, timeout=40,
    )


def _assert_startup_failure(stderr, service, error_type):
    event = json.loads(stderr)
    assert uuid.UUID(event.pop("trace_id")).version == 4
    assert event == {"event": "service.startup_failed", "service": service, "error_type": error_type}


def test_api_entrypoint_installs_logging_in_uvicorn_parent_and_spawned_worker(root, tmp_path):
    probe = tmp_path / "logging_probe.py"
    probe.write_text(dedent("""\
        import logging
        import uuid

        import uvicorn
        from uvicorn._subprocess import get_subprocess
        from baloot_platform.observability import log_event
        from baloot_platform.service.http_server import main

        upstream_logger = "httpx" if __name__ == "__main__" else "probe.child_library"
        for name in ("uvicorn.error", "uvicorn.access", upstream_logger, "baloot_platform.events"):
            logger = logging.getLogger(name)
            logger.handlers = [logging.StreamHandler()]
            logger.propagate = False
            logger.setLevel(logging.INFO)

        def emit(*, sockets):
            assert not sockets
            try:
                raise ValueError("synthetic-request-body")
            except ValueError:
                logging.getLogger("uvicorn.error").exception(
                    "bad path %s from %s", "/synthetic-request-path", "192.0.2.21",
                )
            access = logging.getLogger("uvicorn.access")
            assert not access.hasHandlers()
            access.warning("synthetic-access-fallback")
            logging.getLogger(upstream_logger).warning("synthetic-upstream-request")
            log_event("request.response", request_id=uuid.uuid4().hex, transport="http", status_code=503)

        def run(app, **settings):
            assert app == "baloot_platform.service.http_server:create_api_app"
            assert settings["factory"] is True
            assert settings["access_log"] is False
            assert settings["log_level"] == "warning"
            config = uvicorn.Config(app, **settings)
            assert config.workers == 2
            emit(sockets=[])
            process = get_subprocess(config=config, target=emit, sockets=[])
            process.start()
            try:
                process.join(15)
                assert process.exitcode == 0
            finally:
                if process.is_alive():
                    process.terminate()
                    process.join()

        if __name__ == "__main__":
            uvicorn.run = run
            main()
        """), encoding="utf-8")
    completed = _launcher_process(root, str(probe), WEB_CONCURRENCY="2")
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == ""
    assert "192.0.2.21" not in completed.stderr and "synthetic-" not in completed.stderr
    rows = [json.loads(line) for line in completed.stderr.splitlines()]
    assert len(rows) == 8
    for offset in (0, 4):
        error, access_fallback, warning, response = rows[offset:offset + 4]
        assert uuid.UUID(error.pop("trace_id")).version == 4
        assert error.pop("source").startswith("logging_probe.emit:")
        assert error == {"event": "server.diagnostic", "level": "ERROR", "error_type": "ValueError"}
        for event in (access_fallback, warning):
            assert uuid.UUID(event.pop("trace_id")).version == 4
            assert event.pop("source").startswith("logging_probe.emit:")
            assert event == {"event": "server.diagnostic", "level": "WARNING"}
        assert uuid.UUID(response.pop("request_id")).version == 4
        assert response == {"event": "request.response", "transport": "http", "status_code": 503}


def test_api_factory_redacts_bundle_failure_during_uvicorn_load(root, tmp_path):
    completed = _launcher_process(root, "-c", dedent("""\
        from unittest.mock import patch
        import uvicorn
        from baloot_platform.service import container, http_server

        def load(app, **settings):
            uvicorn.Config(app, **settings).load()

        with patch.object(container, "build_bundle", side_effect=ValueError("synthetic API bundle")):
            with patch.object(uvicorn, "run", load):
                http_server.main()
        """), BALOOT_DATA_DIR=str(tmp_path), BALOOT_DATABASE_URL="")
    assert completed.returncode == 1
    assert completed.stdout == ""
    _assert_startup_failure(completed.stderr, "api", "ValueError")


@pytest.mark.parametrize("transport", ["streamable-http", "http"])
def test_mcp_http_entrypoint_emits_only_safe_request_events(monkeypatch, service_logs, transport):
    from baloot_platform.service import http_server, mcp_server

    monkeypatch.setenv("BALOOT_MCP_TRANSPORT", transport)
    monkeypatch.setenv("BALOOT_ENV", "test")
    monkeypatch.setenv("BALOOT_MCP_AUTH_TOKEN", "synthetic-mcp-auth")
    monkeypatch.setenv("BALOOT_LOG_LEVEL", "debug")
    monkeypatch.delenv("BALOOT_ACCESS_TOKEN_SECRET", raising=False)
    address = "192.0.2.22"
    expected_events = []

    def run(app, **settings):
        assert settings["access_log"] is False
        assert settings["log_config"]["loggers"]["uvicorn.access"]["propagate"] is False
        assert settings["log_level"] == "debug"
        headers = {"x-request-id": "synthetic-inbound-id", "MCP-Session-Id": "synthetic-session-id"}
        auth = {**headers, "Authorization": "Bearer synthetic-mcp-auth"}
        path = "/mcp?fixture=synthetic-query"
        with TestClient(app, client=(address, 41000)) as client:
            denied = client.post(path, headers=headers)
            accepted = client.post(path, headers=auth, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
            malformed = client.post(path, headers=auth, content=b"synthetic-request-body")

        for response, status in zip((denied, accepted, malformed), (401, 202, 400), strict=True):
            assert response.status_code == status
            request_id = response.headers["x-request-id"]
            assert uuid.UUID(request_id).version == 4
            if response is malformed:
                expected_events.append({
                    "event": "mcp.request_failed",
                    "request_id": malformed.json()["error"]["data"]["requestId"],
                    "operation": "parse",
                    "error_type": "JSONDecodeError",
                })
            expected_events.append({
                "event": "request.response", "request_id": request_id, "transport": "http", "status_code": status,
            })

    monkeypatch.setattr(http_server.uvicorn, "run", run)
    mcp_server.main()

    output = service_logs.readouterr()
    assert output.out == ""
    assert address not in output.err and "synthetic-" not in output.err
    assert [json.loads(line) for line in output.err.splitlines()] == expected_events


def test_mcp_unexpected_http_failure_correlates_response_and_log(monkeypatch, caplog):
    from baloot_platform.service import mcp_server

    def fail(_authorization):
        raise RuntimeError("synthetic MCP authorization failure")

    monkeypatch.setattr(mcp_server, "_authorization_context", fail)
    monkeypatch.setattr(EVENT_LOGGER, "propagate", True)
    caplog.set_level(logging.INFO, logger=EVENT_LOGGER.name)
    with TestClient(create_http_app(), raise_server_exceptions=False) as client:
        response = client.post("/mcp", headers={"x-request-id": "synthetic-inbound-id"})
    assert response.status_code == 500 and response.text == "Internal Server Error"
    request_id = response.headers["x-request-id"]
    assert uuid.UUID(request_id).version == 4
    assert _events(caplog) == [
        {"event": "request.response", "transport": "http", "request_id": request_id, "status_code": 500},
        {"event": "request.failed", "transport": "http", "request_id": request_id, "error_type": "RuntimeError"},
    ]


@pytest.mark.parametrize("transport", ["stdio", "streamable-http"])
def test_mcp_launcher_redacts_task_store_open_before_transport_start(root, tmp_path, transport):
    data = tmp_path / "synthetic-mcp-store"
    data.mkdir()
    (data / "mcp").write_text("fixture", encoding="utf-8")
    arguments = (
        ("-m", "baloot_platform.service.mcp_server") if transport == "stdio"
        else ("-c", "from baloot_platform.service.mcp_launcher import main; main()")
    )
    completed = _launcher_process(
        root, *arguments, BALOOT_DATA_DIR=str(data), BALOOT_MCP_TRANSPORT=transport,
    )
    assert completed.returncode == 1 and completed.stdout == ""
    _assert_startup_failure(completed.stderr, "mcp", "FileExistsError")


@pytest.mark.parametrize("transport", ["http", "streamable-http"])
def test_mcp_http_selector_redacts_invalid_bind(monkeypatch, service_logs, transport):
    from baloot_platform.service.mcp_launcher import main

    monkeypatch.setenv("BALOOT_MCP_TRANSPORT", transport)
    monkeypatch.setenv("BALOOT_MCP_BIND", "synthetic-host:synthetic-port")
    with pytest.raises(SystemExit) as stopped:
        main()
    assert stopped.value.code == 1
    output = service_logs.readouterr()
    assert output.out == ""
    _assert_startup_failure(output.err, "mcp", "ValueError")


def test_mcp_stdio_keeps_diagnostics_off_the_protocol_stream(root, tmp_path):
    completed = _launcher_process(root, "-c", dedent("""\
        import io
        import json
        import logging
        import sys
        from unittest.mock import patch

        upstream = logging.getLogger("httpx")
        events = logging.getLogger("baloot_platform.events")
        for logger in (upstream, events):
            logger.addHandler(logging.StreamHandler(sys.stdout))
            logger.propagate = False

        from baloot_platform.observability import log_event
        from baloot_platform.service import mcp_server

        messages = [
            {"jsonrpc": "2.0", "id": 0, "method": "initialize"},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_current_bundle"}},
        ]
        sys.stdin = io.StringIO("".join(json.dumps(message) + "\\n" for message in messages))

        def call(_name, _arguments):
            upstream.warning("upstream request failed: %s", "synthetic-upstream-request")
            log_event("fixture.completed")
            return {"ok": True}

        with patch.object(mcp_server, "_call_tool", call):
            mcp_server.main()
        """), BALOOT_MCP_TRANSPORT="stdio", BALOOT_DATA_DIR=str(tmp_path))

    assert completed.returncode == 0, completed.stderr
    initialized, result = map(json.loads, completed.stdout.splitlines())
    assert initialized["id"] == 0
    assert result["id"] == 1 and result["result"]["structuredContent"] == {"ok": True}
    assert "synthetic-upstream-request" not in completed.stderr
    diagnostic, event = map(json.loads, completed.stderr.splitlines())
    assert uuid.UUID(diagnostic.pop("trace_id")).version == 4
    assert diagnostic.pop("source").startswith("<string>.call:")
    assert diagnostic == {"event": "server.diagnostic", "level": "WARNING"}
    assert event == {"event": "fixture.completed"}


@pytest.mark.parametrize(("module_name", "prefix", "arguments"), [
    ("baloot_platform.cli", [], ["round", "--seed", "synthetic-value"]),
    ("baloot_platform.cli", [], ["round", "--synthetic-option"]),
    ("baloot_platform.cli", ["generate"], ["--spec", "fixture", "--out", "fixture", "--count", "synthetic-value"]),
    ("baloot_platform.cli", ["generate"], ["--spec", "fixture", "--out", "fixture", "--count", "1", "--synthetic-option"]),
    ("baloot_platform.security.oidc_migration", [], ["--actor", "fixture", "--reason", "fixture", "--r=synthetic-value"]),
    ("baloot_platform.security.oidc_migration", [], ["--actor", "fixture", "--reason", "fixture", "--synthetic-option"]),
])
def test_command_launcher_usage_errors_omit_supplied_arguments(root, module_name, prefix, arguments):
    completed = _launcher_process(root, "-c", f"from {module_name} import main; main()", *prefix, *arguments)
    assert completed.returncode == 2 and completed.stdout == ""
    assert completed.stderr.startswith("usage: baloot")
    assert completed.stderr.endswith("error: Invalid arguments. Use --help for valid options.\n")
    assert "synthetic-" not in completed.stderr


def test_oidc_usage_keeps_safe_help_and_configuration_guidance(root):
    launcher = "from baloot_platform.security.oidc_migration import main; main()"
    help_output = _launcher_process(root, "-c", launcher, "--help")
    assert help_output.returncode == 0 and help_output.stderr == ""
    assert "--actor" in help_output.stdout and "--rollback" in help_output.stdout
    incomplete = _launcher_process(
        root, "-c", launcher, "--actor", "fixture", "--reason", "fixture",
        BALOOT_DATABASE_URL="", BALOOT_OIDC_PROVIDERS_PROFILE="",
    )
    assert incomplete.returncode == 2 and incomplete.stdout == ""
    assert "BALOOT_DATABASE_URL, BALOOT_OIDC_PROVIDERS_PROFILE, actor and reason are required" in incomplete.stderr


@pytest.mark.parametrize(("module_name", "entrypoint"), [
    ("baloot_platform.cli", "main"),
    ("baloot_platform.research.outcome_cli", "launch"),
    ("baloot_platform.security.oidc_migration", "main"),
])
def test_command_launcher_redacts_library_diagnostics(monkeypatch, service_logs, module_name, entrypoint):
    launcher = getattr(import_module(module_name), entrypoint)
    monkeypatch.setattr(sys, "argv", ["baloot"])
    upstream = logging.getLogger("httpx")
    monkeypatch.setattr(upstream, "handlers", [logging.StreamHandler()])
    monkeypatch.setattr(upstream, "propagate", False)

    def parse(_parser, args=None):
        upstream.warning("upstream address: %s", "synthetic-command-address")
        raise SystemExit(0)

    monkeypatch.setattr(argparse.ArgumentParser, "parse_args", parse)
    with pytest.raises(SystemExit) as stopped:
        launcher()
    assert stopped.value.code == 0

    output = service_logs.readouterr()
    assert output.out == ""
    assert "synthetic-command-address" not in output.err
    event = json.loads(output.err)
    assert uuid.UUID(event.pop("trace_id")).version == 4
    assert event.pop("source").startswith("test_v20_protocol_ui_performance.parse:")
    assert event == {"event": "server.diagnostic", "level": "WARNING"}


@pytest.mark.parametrize("service", ["api", "cli"])
def test_command_launcher_redacts_configuration_failure(monkeypatch, service_logs, service):
    from baloot_platform import cli
    from baloot_platform.service import http_server

    def reject_bundle(_root):
        raise ValueError("synthetic bundle source")

    if service == "api":
        monkeypatch.setenv("BALOOT_PORT", "synthetic-api-port")
        launch = http_server.main
    else:
        monkeypatch.setattr(sys, "argv", ["baloot", "round"])
        monkeypatch.setattr(cli, "build_bundle", reject_bundle)
        launch = cli.main
    with pytest.raises(SystemExit) as stopped:
        launch()
    assert stopped.value.code == 1
    output = service_logs.readouterr()
    assert output.out == ""
    _assert_startup_failure(output.err, service, "ValueError")


def test_grpc_launcher_redacts_unreadable_tls_path(monkeypatch, service_logs, tmp_path):
    import grpc
    from baloot_platform.service import api, grpc_service

    monkeypatch.setattr(api, "require_verified_configuration", lambda: None)
    monkeypatch.setenv("GRPC_VERBOSITY", "ERROR")
    monkeypatch.setenv("BALOOT_GRPC_TLS_CERT", str(tmp_path / "synthetic-certificate.pem"))
    monkeypatch.setenv("BALOOT_GRPC_TLS_KEY", str(tmp_path / "synthetic-key.pem"))
    monkeypatch.setattr(grpc.aio, "server", lambda **_: pytest.fail("TLS failure reached server construction"))
    with pytest.raises(SystemExit) as stopped:
        grpc_service.main()
    assert stopped.value.code == 1
    output = service_logs.readouterr()
    assert output.out == ""
    _assert_startup_failure(output.err, "grpc", "FileNotFoundError")


def test_grpc_launcher_redacts_native_bind_failure(root, tmp_path):
    with socket.socket() as listener:
        if sys.platform == "win32":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        bind = f"127.0.0.1:{listener.getsockname()[1]}"
        completed = _launcher_process(
            root, "-m", "baloot_platform.service.grpc_service",
            BALOOT_GRPC_BIND=bind, GRPC_VERBOSITY="ERROR",
            BALOOT_GRPC_TLS_CERT="", BALOOT_GRPC_TLS_KEY="",
            BALOOT_DATA_DIR=str(tmp_path), BALOOT_RUNTIME=str(tmp_path), BALOOT_DATABASE_URL="",
            BALOOT_ENV="test", BALOOT_API_KEY="synthetic-grpc-service",
        )
    assert completed.returncode == 1 and completed.stdout == ""
    assert bind not in completed.stderr
    _assert_startup_failure(completed.stderr, "grpc", "RuntimeError")


@pytest.mark.parametrize("algorithm", ["synthetic-invalid", "RS256"])
def test_oidc_migration_launcher_redacts_provider_values(monkeypatch, service_logs, algorithm):
    from baloot_platform.security import oidc_migration
    from baloot_platform.security.oidc import OIDC_CREDENTIAL_BINDINGS_ENV

    class DatabaseError(Exception):
        pass

    driver = ModuleType("psycopg")
    driver.Error = DatabaseError
    driver.connect = lambda *_args, **_kwargs: pytest.fail("Database connection was reached")
    rows = ModuleType("psycopg.rows")
    rows.dict_row = object()
    monkeypatch.setitem(sys.modules, "psycopg", driver)
    monkeypatch.setitem(sys.modules, "psycopg.rows", rows)

    settings = {
        "BALOOT_DATABASE_URL": "postgresql://synthetic.invalid/fixture",
        "BALOOT_OIDC_PROVIDERS_PROFILE": "fixture",
        "BALOOT_OIDC_PROVIDER_ID": "synthetic-provider",
        "BALOOT_OIDC_ISSUER": "https://issuer.example",
        "BALOOT_OIDC_AUTHORIZATION_ENDPOINT": "https://issuer.example/authorize",
        "BALOOT_OIDC_TOKEN_ENDPOINT": "https://issuer.example/token",
        "BALOOT_OIDC_CLIENT_ID": "synthetic-client",
        "BALOOT_OIDC_REDIRECT_URI": "https://service.example/callback",
        "BALOOT_OIDC_CLIENT_SECRET": "synthetic-fixture",
        OIDC_CREDENTIAL_BINDINGS_ENV: "[]",
    }
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(sys, "argv", [
        "baloot-migrate-oidc", "--actor", "fixture", "--reason", "fixture",
        "--version", "1.0.0", "--algorithm", algorithm,
    ])
    monkeypatch.setattr(
        oidc_migration, "discover_oidc_issuer", lambda *_args, **_kwargs: pytest.fail("Discovery was reached"),
    )
    with pytest.raises(SystemExit) as stopped:
        oidc_migration.main()
    output = service_logs.readouterr()
    assert output.out == ""
    if algorithm == "RS256":
        assert "approve its confidential registration" in str(stopped.value.code)
        assert "synthetic-provider" not in str(stopped.value.code)
        assert output.err == ""
    else:
        assert stopped.value.code == 1
        _assert_startup_failure(output.err, "oidc_migration", "ValueError")


@pytest.mark.parametrize("module_name", [
    "worker", "foundry_simulation_worker", "foundry_simulation_fleet", "foundry_analysis_worker", "grpc_service",
])
def test_service_launcher_redacts_library_diagnostics(monkeypatch, service_logs, module_name):
    launcher = import_module(f"baloot_platform.service.{module_name}")
    upstream = logging.getLogger("psycopg.pool")
    monkeypatch.setattr(upstream, "handlers", [logging.StreamHandler()])
    monkeypatch.setattr(upstream, "propagate", False)

    def run():
        upstream.warning("connection to %s failed", "192.0.2.24")

    if module_name == "grpc_service":
        monkeypatch.setenv("GRPC_VERBOSITY", "ERROR")

        async def serve():
            run()

        monkeypatch.setattr(launcher, "serve", serve)
    else:
        monkeypatch.setattr(launcher, "_run", run)
    launcher.main()

    output = service_logs.readouterr()
    assert output.out == ""
    assert "192.0.2.24" not in output.err
    event = json.loads(output.err)
    assert uuid.UUID(event.pop("trace_id")).version == 4
    assert event.pop("source").startswith("test_v20_protocol_ui_performance.run:")
    assert event == {"event": "server.diagnostic", "level": "WARNING"}


def test_video_worker_logs_safe_result_and_exits_on_fatal_error(monkeypatch, service_logs):
    from baloot_platform.service import worker

    job_id = "0123456789abcdef"
    jobs = iter([{"jobId": job_id, "request": {"samples": "private-job-input"}}])
    updates = []

    def claim(*_args, **_kwargs):
        job = next(jobs, None)
        if job is None:
            logging.getLogger("psycopg.pool").warning("connection to %s failed", "192.0.2.23")
            raise OSError("private-storage-error")
        return job

    store = SimpleNamespace(
        claim=claim, cancelled=lambda _id: False,
        update=lambda _id, **fields: updates.append(fields),
    )
    monkeypatch.delenv("BALOOT_DATABASE_URL", raising=False)
    monkeypatch.setenv("BALOOT_WORKER_ID", "private-worker-host")
    monkeypatch.setattr(worker, "JobStore", lambda _path: store)
    with pytest.raises(SystemExit) as exit_error:
        worker.main()

    assert exit_error.value.code == 1
    assert updates[0]["status"] == "failed"
    assert "private-job-input" in updates[0]["error"]
    output = service_logs.readouterr()
    assert output.out == ""
    assert "192.0.2.23" not in output.err
    events = [json.loads(line) for line in output.err.splitlines()]
    assert all(uuid.UUID(event.pop("trace_id")).version == 4 for event in events)
    assert events[1].pop("source").startswith("test_v20_protocol_ui_performance.claim:")
    assert events == [
        {"event": "worker.job_result", "worker": "video", "job_id": job_id, "status": "failed"},
        {"event": "server.diagnostic", "level": "WARNING"},
        {"event": "worker.failed", "worker": "video", "error_type": "OSError"},
    ]


def test_foundry_fleet_fatal_log_excludes_worker_identities(monkeypatch, service_logs):
    from baloot_platform.service import foundry_simulation_fleet as fleet

    monkeypatch.setenv("BALOOT_FOUNDRY_CAMPAIGN_HASH", "a" * 64)
    monkeypatch.setenv("BALOOT_FOUNDRY_WORKER_COUNT", "1")
    monkeypatch.setenv("BALOOT_FOUNDRY_RUN_ID", "synthetic-run")
    monkeypatch.setenv("BALOOT_FOUNDRY_HOST_ID", "synthetic-host")
    monkeypatch.setenv("BALOOT_FOUNDRY_FLEET_TIMEOUT_SECONDS", "60")
    monkeypatch.setattr(
        fleet,
        "_campaign_snapshot",
        lambda _: ("running", ("private-worker-host",), ("organic",)),
    )
    with pytest.raises(SystemExit) as exit_error:
        fleet.main()

    assert exit_error.value.code == 1
    output = service_logs.readouterr()
    assert output.out == ""
    event = json.loads(output.err)
    assert uuid.UUID(event.pop("trace_id")).version == 4
    assert event == {
        "event": "worker.failed",
        "worker": "foundry_simulation_fleet",
        "error_type": "ValueError",
    }


def test_v20_configuration_studio_is_guided_and_scope_aware():
    root = Path(__file__).resolve().parents[1]
    text = (root / "src/baloot_platform/service/static/configuration/index.html").read_text(encoding="utf-8")
    for item in ("scopeKey", "environment", "effectiveFrom", "effectiveUntil", "rolloutPercentage", "user_experiment"):
        assert item in text
    assert "JSON يظهر فقط في الوضع المتقدم" in text


def test_v20_semantic_operation_registry_generation(tmp_path: Path):
    root = Path(__file__).resolve().parents[1]
    tracked_path = root / "generated/capability-parity-v20.json"
    tracked_before = tracked_path.read_bytes()
    output_path = tmp_path / "capability-parity-v20.json"
    env = os.environ.copy(); env.update({"PYTHONPATH": str(root / "src"), "BALOOT_ROOT": str(root), "BALOOT_ENV": "test", "BALOOT_DATA_DIR": str(tmp_path)})
    result = subprocess.run(
        [sys.executable, "scripts/generate_capability_parity_v20.py", "--output", str(output_path)],
        cwd=root,
        env=env,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(output_path.read_text(encoding="utf-8"))
    assert payload["status"] == "passed" and payload["semanticParity"] is True and payload["declaredOperations"] >= 14
    assert all(entry["passed"] is True for entry in payload["operations"].values())
    assert tracked_path.read_bytes() == tracked_before


def test_v20_player_shell_uses_guided_summaries_instead_of_raw_json():
    root = Path(__file__).resolve().parents[1]
    script = (root / "src/baloot_platform/service/static/app/app.js").read_text(encoding="utf-8")
    assert "sharedSummary(data)" in script and "roomSummary(data)" in script
    assert "replaySummary(data)" in script and "caseSummary(data)" in script
    assert "textContent=JSON.stringify(data,null,2)" not in script
