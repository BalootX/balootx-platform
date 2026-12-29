from __future__ import annotations

import io
import json
import logging
import os
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from baloot_platform.analysis.search_errors import SearchTimeBudgetExceeded
from baloot_platform.observability import EVENT_LOGGER
from baloot_platform.service import mcp_server as mcp
from baloot_platform.service.mcp_server import MCPProtocol, create_http_app


def test_mcp_protocol_lists_and_calls_local_tools():
    protocol = MCPProtocol()
    initialized = protocol.process({
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
    })
    assert initialized["result"]["protocolVersion"] == "2025-11-25"
    listed = protocol.process({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = [item["name"] for item in listed["result"]["tools"]]
    again = protocol.process({"jsonrpc": "2.0", "id": 22, "method": "tools/list"})
    assert names == [item["name"] for item in again["result"]["tools"]]
    assert "get_current_bundle" in names and "create_video" in names
    assert {"audit_game", "explain_decision", "record_decision_attempt", "get_video_timeline", "get_video_audit_map", "render_game_replay", "fork_decision", "adaptive_next_challenge"} <= set(names)
    assert {
        "start_challenge_publication_review",
        "get_challenge_publication_reviews",
        "submit_challenge_publication_review",
        "approve_challenge_publication",
        "publish_challenge",
        "retire_challenge",
    } <= set(names)
    assert {"list_sakka_boards", "create_sakka_board", "create_sakka_room", "start_sakka_run", "play_sakka_action", "audit_sakka_run", "share_sakka_decision"} <= set(names)
    assert {"create_render_batch", "get_render_batch", "cancel_render_batch"} <= set(names)
    assert {"create_context_search", "get_context_search", "cancel_context_search"} <= set(names)
    assert {
        "create_natural_sakka_generation",
        "get_natural_sakka_generation",
        "cancel_natural_sakka_generation",
    } <= set(names)
    assert {
        "list_foundry_sakkas",
        "create_natural_sakka",
        "create_curated_sakka",
        "get_foundry_sakka",
    } <= set(names)
    called = protocol.process({
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "get_current_bundle", "arguments": {}},
    })
    assert called["result"]["isError"] is False
    assert len(called["result"]["structuredContent"]["sha256"]) == 64
    resources = protocol.process({"jsonrpc": "2.0", "id": 4, "method": "resources/list"})
    assert {item["uri"] for item in resources["result"]["resources"]} == {
        "baloot://bundle/current",
        "baloot://rules/current",
        "baloot://agents/profiles",
        "baloot://learning/status",
        "baloot://audit/profile",
        "baloot://difficulty/profile",
        "baloot://sakka/profile",
        "baloot://shared/profile",
        "baloot://live/profile",
        "baloot://adjudication/profile",
        "baloot://security/capabilities",
        "baloot://history/canonical",
        "baloot://hitl/profile",
        "baloot://configuration/registry",
        "baloot://plugins/policy",
        "baloot://performance/profile",
    }


def test_mcp_render_batch_uses_governed_api_and_idempotency_header(monkeypatch):
    from baloot_platform.security import Scope
    from baloot_platform.service import mcp_server

    calls = []

    def fake_api(method, path, payload=None, *, extra_headers=None):
        calls.append((method, path, payload, extra_headers))
        return {"jobId": "RB-1", "status": "queued"}

    monkeypatch.setenv("BALOOT_MCP_ALLOW_MUTATIONS", "true")
    monkeypatch.setattr(mcp_server, "_api", fake_api)
    scope_token = mcp_server._REQUEST_SCOPES.set(
        frozenset({Scope.PLAY.value, Scope.HIDDEN_READ.value})
    )
    try:
        result = mcp_server._call_tool(
            "create_render_batch",
            {
                "idempotency_key": "same-request",
                "items": [{"basename": "decision", "bundleArtifact": {}}],
            },
        )
    finally:
        mcp_server._REQUEST_SCOPES.reset(scope_token)

    assert result["jobId"] == "RB-1"
    assert calls == [(
        "POST",
        "/api/v2/render-batches",
        {"items": [{"basename": "decision", "bundleArtifact": {}}]},
        {"idempotency-key": "same-request"},
    )]


def test_mcp_legacy_video_uses_v4_adapter_and_idempotency_header(monkeypatch):
    from baloot_platform.security import Scope
    from baloot_platform.service import mcp_server

    calls = []

    def fake_api(method, path, payload=None, *, extra_headers=None):
        calls.append((method, path, payload, extra_headers))
        return {
            "jobId": "RUN-ABCDEF123456",
            "status": "queued",
            "authority": "research_v4",
            "rendersAutomatically": False,
        }

    monkeypatch.setenv("BALOOT_MCP_ALLOW_MUTATIONS", "true")
    monkeypatch.setenv("BALOOT_MCP_ALLOW_TRUSTED_CONTEXT", "true")
    monkeypatch.setattr(mcp_server, "_api", fake_api)
    scope_token = mcp_server._REQUEST_SCOPES.set(
        frozenset({Scope.PLAY.value, Scope.HIDDEN_READ.value})
    )
    request = {
        "bundleRevisionId": "CBR-FROZEN-TEST",
        "contract": "sun",
    }
    try:
        result = mcp_server._call_tool(
            "create_video",
            {
                "idempotency_key": "same-video-research",
                "request": request,
            },
        )
    finally:
        mcp_server._REQUEST_SCOPES.reset(scope_token)

    assert result["authority"] == "research_v4"
    assert result["rendersAutomatically"] is False
    assert calls == [
        (
            "POST",
            "/api/v1/video-jobs",
            request,
            {"idempotency-key": "same-video-research"},
        )
    ]


def test_mcp_context_search_uses_governed_api_and_idempotency_header(monkeypatch):
    from baloot_platform.security import Scope
    from baloot_platform.service import mcp_server

    calls = []

    def fake_api(method, path, payload=None, *, extra_headers=None):
        calls.append((method, path, payload, extra_headers))
        return {"jobId": "CTX-1", "status": "queued"}

    monkeypatch.setenv("BALOOT_MCP_ALLOW_MUTATIONS", "true")
    monkeypatch.setattr(mcp_server, "_api", fake_api)
    scope_token = mcp_server._REQUEST_SCOPES.set(
        frozenset({Scope.PLAY.value, Scope.HIDDEN_READ.value})
    )
    try:
        result = mcp_server._call_tool(
            "create_context_search",
            {
                "idempotency_key": "same-context",
                "parent_trace_reference": {"ownerHash": "a" * 64},
                "decision_id": "DEC-1",
                "context_proof_hashes": ["b" * 64],
            },
        )
    finally:
        mcp_server._REQUEST_SCOPES.reset(scope_token)

    assert result["jobId"] == "CTX-1"
    assert calls == [(
        "POST",
        "/api/v2/context-searches",
        {
            "parentTraceReference": {"ownerHash": "a" * 64},
            "decisionId": "DEC-1",
            "contextProofHashes": ["b" * 64],
        },
        {"idempotency-key": "same-context"},
    )]


def test_mcp_natural_sakka_generation_uses_governed_api(monkeypatch):
    from baloot_platform.security import Scope
    from baloot_platform.service import mcp_server

    calls = []

    def fake_api(method, path, payload=None, *, extra_headers=None):
        calls.append((method, path, payload, extra_headers))
        return {"jobId": "SAKKA-GEN-1", "status": "queued"}

    monkeypatch.setenv("BALOOT_MCP_ALLOW_MUTATIONS", "true")
    monkeypatch.setattr(mcp_server, "_api", fake_api)
    scope_token = mcp_server._REQUEST_SCOPES.set(
        frozenset({Scope.PLAY.value, Scope.HIDDEN_READ.value})
    )
    try:
        result = mcp_server._call_tool(
            "create_natural_sakka_generation",
            {
                "root_seed": 20260803,
                "initial_dealer": "east",
                "idempotency_key": "same-sakka",
            },
        )
    finally:
        mcp_server._REQUEST_SCOPES.reset(scope_token)

    assert result["jobId"] == "SAKKA-GEN-1"
    assert calls == [(
        "POST",
        "/api/v2/sakka-generations",
        {"rootSeed": 20260803, "initialDealer": "east"},
        {"idempotency-key": "same-sakka"},
    )]


def test_mcp_stdio_process(root: Path):
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_current_rules", "arguments": {}}},
    ]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root / "src")
    env["BALOOT_ROOT"] = str(root)
    completed = subprocess.run(
        [sys.executable, "-m", "baloot_platform.service.mcp_server"],
        input="".join(json.dumps(item) + "\n" for item in messages),
        text=True,
        capture_output=True,
        cwd=root,
        env=env,
        timeout=30,
        check=True,
    )
    responses = [json.loads(line) for line in completed.stdout.splitlines() if line.strip()]
    assert [item["id"] for item in responses] == [1, 2]
    assert responses[1]["result"]["structuredContent"]["profile"]["status"] == "researched_default_unratified"


def test_mcp_streamable_http_json_mode(monkeypatch):
    monkeypatch.setenv("BALOOT_MCP_AUTH_TOKEN", "secret")
    client = TestClient(create_http_app())
    request = {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
    }
    assert client.post("/mcp", json=request).status_code == 401
    response = client.post(
        "/mcp", json=request,
        headers={"Authorization": "Bearer secret", "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25"},
    )
    assert response.status_code == 200
    from baloot_platform.version import __version__
    assert response.json()["result"]["serverInfo"]["version"] == __version__
    stream = client.get("/mcp", headers={"Authorization": "Bearer secret", "Accept": "text/event-stream"})
    assert stream.status_code == 200
    assert "text/event-stream" in stream.headers.get("content-type", "")


def test_mcp_starts_without_oidc_provider_secrets(monkeypatch):
    monkeypatch.setenv("BALOOT_OIDC_PROVIDERS_PROFILE", "signin")
    monkeypatch.setenv("BALOOT_OIDC_ISSUER", "https://signin.example")
    monkeypatch.delenv("BALOOT_OIDC_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("BALOOT_OIDC_CLIENT_SECRET_EXAMPLE", raising=False)
    monkeypatch.delenv("BALOOT_MCP_AUTHORIZATION_SERVERS", raising=False)
    metadata_path = "/.well-known/oauth-protected-resource"

    with TestClient(create_http_app()) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get(metadata_path).json()["authorization_servers"] == []

    monkeypatch.setenv("BALOOT_MCP_AUTHORIZATION_SERVERS", "https://mcp.example")
    with TestClient(create_http_app()) as client:
        assert client.get(metadata_path).json()["authorization_servers"] == ["https://mcp.example"]
        assert client.get(metadata_path + "/mcp").json()["authorization_servers"] == ["https://mcp.example"]


@pytest.mark.parametrize("transport", ["http", "stdio"])
def test_mcp_protocol_errors_have_safe_diagnostics(monkeypatch, caplog, transport):
    monkeypatch.setenv("BALOOT_MCP_AUTH_TOKEN", "synthetic-mcp-key")
    monkeypatch.setattr(EVENT_LOGGER, "propagate", True)
    caplog.set_level(logging.ERROR, logger=EVENT_LOGGER.name)
    client = TestClient(create_http_app())
    caller_id = "synthetic-caller-id"
    request = {"jsonrpc": "2.0", "id": caller_id, "method": "resources/read"}

    def send(body, expected_status=200):
        if transport == "http":
            response = client.post("/mcp", content=body, headers={"Authorization": "Bearer synthetic-mcp-key"})
            assert response.status_code == expected_status
            return response.json()
        output = io.StringIO()
        with monkeypatch.context() as streams:
            streams.setattr(sys, "stdin", io.StringIO('{"jsonrpc":"2.0","id":0,"method":"initialize"}\n' + body + "\n"))
            streams.setattr(sys, "stdout", output)
            mcp.run_stdio()
        initialized, response = map(json.loads, output.getvalue().splitlines())
        assert initialized["id"] == 0
        return response

    parsed = send("{", 400)
    assert parsed["id"] is None
    assert parsed["error"]["code"] == -32700
    assert parsed["error"]["message"] == "parse error"

    document = '{"synthetic_decoder_rejection": true}'
    loads = json.loads

    def reject_document(data, *args, **kwargs):
        if data in (document, document.encode()):
            raise ValueError("synthetic decoder rejection")
        return loads(data, *args, **kwargs)

    with monkeypatch.context() as decoder:
        decoder.setattr(json, "loads", reject_document)
        rejected = send(document, 400)
    assert rejected["id"] is None
    assert rejected["error"]["code"] == -32700
    assert rejected["error"]["message"] == "parse error"

    validation = send(json.dumps(request))
    assert validation["error"] == {"code": -32602, "message": "resources/read requires uri"}
    request["params"] = {"uri": "baloot://bundle/current"}

    def budget_exhausted(_uri):
        raise SearchTimeBudgetExceeded("synthetic budget exhausted")

    monkeypatch.setattr(mcp, "_read_resource", budget_exhausted)
    censored = send(json.dumps(request))
    assert censored["error"] == {
        "code": -32000, "message": "time-censored evidence",
        "data": {"reason": "time_censored", "message": "synthetic budget exhausted"},
    }

    def unexpected(_uri):
        raise RuntimeError("synthetic internal detail")

    monkeypatch.setattr(mcp, "_read_resource", unexpected)
    failed = send(json.dumps(request))
    assert failed["id"] == caller_id
    assert failed["error"]["code"] == -32603
    assert failed["error"]["message"] == "internal error"

    records = [record for record in caplog.records if record.name == EVENT_LOGGER.name]
    assert len(records) == 3
    references = []
    for response, record, operation, error_type in zip(
        (parsed, rejected, failed), records,
        ("parse", "parse", "process"), ("JSONDecodeError", "ValueError", "RuntimeError"), strict=True,
    ):
        reference = response["error"]["data"]["requestId"]
        assert response["error"]["data"] == {"requestId": reference}
        assert uuid.UUID(reference).version == 4
        assert json.loads(record.getMessage()) == {
            "event": "mcp.request_failed", "operation": operation, "request_id": reference, "error_type": error_type,
        }
        assert record.exc_info is None
        references.append(reference)
    assert len(set(references)) == len(references)


def test_mcp_task_rejected_by_tool_validation_reaches_failed_state(monkeypatch, tmp_path):
    tasks = mcp.MCPTaskStore(tmp_path / "tasks.sqlite3")
    monkeypatch.setattr(mcp, "_MCP_TASKS", tasks)
    protocol = MCPProtocol(initialized=True)
    response = mcp._process_request(protocol, {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "get_game", "task": True},
    })
    assert response["id"] == 1
    assert response["error"] == {"code": -32602, "message": "missing required argument: game_id"}
    task, = tasks.list()
    assert task["status"] == "failed"
    assert task["result"] is None
    assert task["error"] == "The tool could not complete the request."


@pytest.mark.parametrize(("status", "message"), [(404, "404 Not Found"), (409, "409 Conflict")])
def test_mcp_tool_upstream_refusal_exposes_only_standard_status(monkeypatch, status, message):
    base = "https://mcp-upstream.example"
    monkeypatch.setenv("BALOOT_API_URL", base)
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(status, text="synthetic upstream details")
    )
    with httpx.Client(base_url=base, transport=transport) as client:
        monkeypatch.setitem(mcp._API_CLIENTS, base, client)
        with pytest.raises(httpx.HTTPStatusError) as direct:
            mcp._api("GET", "/api/v1/games/fixture")
        assert direct.value.response.status_code == status
        protocol = MCPProtocol(initialized=True)
        response = protocol.process({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "get_game", "arguments": {"game_id": "fixture"}},
        })
    assert response["result"] == {
        "isError": True,
        "content": [{"type": "text", "text": message}],
    }


def test_mcp_tool_failures_keep_safe_refusals_and_task_errors(monkeypatch, caplog, tmp_path):
    monkeypatch.setenv("BALOOT_MCP_ALLOW_MUTATIONS", "false")
    monkeypatch.setattr(EVENT_LOGGER, "propagate", True)
    tasks = mcp.MCPTaskStore(tmp_path / "tasks.sqlite3")
    monkeypatch.setattr(mcp, "_MCP_TASKS", tasks)
    protocol = MCPProtocol(initialized=True)
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "create_video"}}
    refused = protocol.process(request)["result"]
    assert refused == {"isError": True, "content": [{"type": "text", "text": "MCP mutation tools are disabled"}]}

    def unexpected(_name, _arguments):
        raise RuntimeError("synthetic internal detail")

    monkeypatch.setattr(mcp, "_call_tool", unexpected)
    request["params"] = {"name": "get_current_bundle", "task": True}
    failed = protocol.process(request)["result"]
    safe_message = "The tool could not complete the request."
    assert failed["isError"] is True
    assert failed["content"] == [{"type": "text", "text": safe_message}]
    reference = failed["_meta"]["requestId"]
    assert uuid.UUID(reference).version == 4
    records = [record for record in caplog.records if record.name == EVENT_LOGGER.name]
    assert [json.loads(record.getMessage()) for record in records] == [{
        "event": "mcp.request_failed", "operation": "tools/call", "request_id": reference, "error_type": "RuntimeError",
    }]
    assert records[0].exc_info is None
    assert failed["task"]["status"] == "failed"
    assert failed["task"]["error"] == safe_message
    with sqlite3.connect(tasks.path) as conn:
        assert conn.execute("SELECT error FROM mcp_tasks").fetchone() == (safe_message,)
        conn.execute("UPDATE mcp_tasks SET error = ?", ("synthetic older error",))
    listed = protocol.process({"jsonrpc": "2.0", "id": 2, "method": "tasks/list"})
    assert listed["result"]["tasks"][0]["error"] == safe_message


def test_mcp_tool_metadata_is_explicit_and_audits_are_mutations():
    names = {item["name"] for item in mcp.TOOL_DEFINITIONS}
    assert names == set(mcp._TOOL_DEFINITIONS_BY_NAME)
    assert mcp._MUTATING_TOOL_NAMES.isdisjoint(mcp._READ_ONLY_TOOL_NAMES)
    assert mcp._MUTATING_TOOL_NAMES | mcp._READ_ONLY_TOOL_NAMES == names
    assert all(set(item["annotations"]) == {
        "readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"
    } for item in mcp.TOOL_DEFINITIONS)
    for item in mcp.TOOL_DEFINITIONS:
        name = item["name"]
        annotations = item["annotations"]
        assert annotations["readOnlyHint"] is (name in mcp._READ_ONLY_TOOL_NAMES)
        assert annotations["idempotentHint"] is (name in mcp._READ_ONLY_TOOL_NAMES)
    assert all(not mcp._TOOL_DEFINITIONS_BY_NAME[name]["annotations"]["readOnlyHint"] for name in {
        "audit_game", "explain_decision", "continue_trusted_game", "run_performance_quick",
        "verify_certification_candidate", "evaluate_intelligence_benchmark",
    })


def test_mcp_mutation_validation_gates_and_schema_errors(monkeypatch):
    protocol = MCPProtocol(initialized=True)
    monkeypatch.setenv("BALOOT_MCP_ALLOW_MUTATIONS", "false")
    refused = mcp._process_request(protocol, {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "create_configuration_profile", "arguments": {}},
    })
    assert refused["result"] == {
        "isError": True,
        "content": [{"type": "text", "text": "MCP mutation tools are disabled"}],
    }

    monkeypatch.setenv("BALOOT_MCP_ALLOW_MUTATIONS", "true")
    scope = mcp._REQUEST_SCOPES.set(frozenset({"baloot.config.admin"}))
    try:
        missing = mcp._process_request(protocol, {
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "create_configuration_profile", "arguments": {}},
        })
        wrong_type = mcp._process_request(protocol, {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "create_configuration_profile", "arguments": {"family": "x", "payload": []}},
        })
    finally:
        mcp._REQUEST_SCOPES.reset(scope)
    assert missing["error"] == {"code": -32602, "message": "missing required argument: family"}
    assert wrong_type["error"]["code"] == -32602
    assert "payload" in wrong_type["error"]["message"]
    bad_enum = mcp._process_request(protocol, {
        "jsonrpc": "2.0", "id": 4, "method": "tools/call",
        "params": {"name": "submit_challenge_publication_review", "arguments": {
            "challenge_id": "x", "decision": "maybe", "evidence_sha256": "0" * 64,
        }},
    })
    assert bad_enum["error"]["code"] == -32602
    assert "decision" in bad_enum["error"]["message"]
    with pytest.raises(mcp.MCPError, match="payload"):
        mcp._validate_tool_arguments(
            "create_configuration_profile", {"payload": []}, check_required=False
        )


def test_mcp_invalid_params_and_urls_are_safe(monkeypatch):
    protocol = MCPProtocol(initialized=True)
    response = mcp._process_request(protocol, {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "get_game", "arguments": {}},
    })
    assert response["error"] == {"code": -32602, "message": "missing required argument: game_id"}
    malformed = mcp._process_request(protocol, {
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "get_game", "arguments": []},
    })
    assert malformed["error"] == {"code": -32602, "message": "tools/call requires name and object arguments"}
    assert "expanded" not in mcp._TOOL_DEFINITIONS_BY_NAME["resolve_configuration_bundle"]["inputSchema"]["properties"]

    calls = []
    monkeypatch.setattr(mcp, "_api", lambda method, path, payload=None, *, extra_headers=None: calls.append(path) or {})
    mcp._call_tool("get_game", {"game_id": "room/id?unsafe value"})
    mcp._call_tool("list_challenges", {"limit": 10, "status": "review&unsafe"})
    mcp._call_tool("adaptive_next_challenge", {
        "recent_ids": ["a,b", "x&y"], "player_id": "player/id?unsafe value",
    })
    assert calls == [
        "/api/v1/games/room%2Fid%3Funsafe%20value",
        "/api/v1/challenges?limit=10&status=review%26unsafe",
        "/api/v1/adaptive/challenges/next?recent=a%2Cb%2Cx%26y&playerId=player%2Fid%3Funsafe+value",
    ]
