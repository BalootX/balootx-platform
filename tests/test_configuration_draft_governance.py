from __future__ import annotations

import asyncio
import copy
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
import yaml
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from tzdata import IANA_VERSION

from baloot_platform.config import build_bundle
from baloot_platform.configuration import (
    ConfigurationCompileBudgetExceeded,
    PostgresConfigurationStore,
    SQLiteConfigurationStore,
    VersionedConfigurationService,
    store as configuration_store,
)
from baloot_platform.configuration.models import (
    BundleRevision,
    ProfileRevision,
    digest,
)
from baloot_platform.configuration.store import BundleHistory
from baloot_platform.identity import IdentityService, SQLiteIdentityStore
from baloot_platform.security import AuthorizationPolicy
import baloot_platform.service.container as container_module
from baloot_platform.service.container import build_container
from baloot_platform.service.routes.configuration import (
    build_configuration_router,
    configuration_integrity_response,
    configuration_schedule_conflict_response,
)
from baloot_platform.configuration.schedule import (
    ConfigurationIntegrityError,
    ConfigurationScheduleConflict,
)
from baloot_platform.storage.request_context import (
    CURRENT_DATABASE_IDENTITY,
    DatabaseIdentityContext,
)


def _service(root: Path, tmp_path: Path) -> VersionedConfigurationService:
    governance = yaml.safe_load(
        (root / "configs/configuration/control_plane_v19.yaml").read_text(
            encoding="utf-8"
        )
    )
    service = VersionedConfigurationService(
        SQLiteConfigurationStore(tmp_path / "configuration.sqlite3"),
        root=root,
        profile=governance,
    )
    service.bootstrap_packaged_bundle(actor_id="TEST")
    return service


def _draft_performance(service: VersionedConfigurationService) -> dict[str, Any]:
    payload = copy.deepcopy(service.resolve()["profiles"]["performance"])
    payload["profile"] = dict(payload["profile"])
    payload["profile"].update(
        {"id": "draft_governance_test", "version": "99.0.0", "status": "draft"}
    )
    return service.create_profile(
        family="performance", payload=payload, created_by="TEST"
    )


def test_current_profile_cache_follows_scoped_schedule_boundaries(root, tmp_path, monkeypatch):
    from datetime import datetime

    import baloot_platform.configuration.service as configuration_service

    service = _service(root, tmp_path)
    baseline = service.resolve()
    profile = baseline["profileRevisions"]["performance"]
    payload = copy.deepcopy(baseline["profiles"]["performance"])
    payload["profile"]["version"] = "99.0.6"
    tenant = "TEST-SCHEDULE"
    scheduled = service.create_profile(
        family="performance", payload=payload, created_by="TEST", publish=True,
        scope="tenant", tenant_id=tenant,
        local_schedule={"timeZone": "America/New_York", "effectiveFrom": "2026-07-01T12:00",
                        "effectiveUntil": "2026-07-01T13:00"},
    )
    lookup = {"family": "performance", "profile_id": profile["profileId"], "tenant_id": tenant}
    instant = "2026-07-01T15:59:59+00:00"

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(instant).astimezone(tz)

    monkeypatch.setattr(configuration_service, "datetime", Clock)
    assert service.resolve_profile(**lookup)["revisionId"] == profile["revisionId"]
    instant = "2026-07-01T16:00:00+00:00"
    assert service.resolve_profile(**lookup)["revisionId"] == scheduled["revisionId"]
    instant = "2026-07-01T16:59:59+00:00"
    assert service.resolve_profile(**lookup)["revisionId"] == scheduled["revisionId"]
    instant = "2026-07-01T17:00:00+00:00"
    assert service.resolve_profile(**lookup)["revisionId"] == profile["revisionId"]
    assert service.resolve_profile(**lookup, at_time="2026-07-01T16:00:00Z")["revisionId"] == scheduled["revisionId"]
    assert service.resolve_profile(**lookup, at_time=instant)["revisionId"] == profile["revisionId"]


def test_native_challenge_clone_retains_supported_version(root: Path, tmp_path: Path) -> None:
    service = _service(root, tmp_path)
    payload = yaml.safe_load((root / "configs/challenge/intelligent_research.yaml").read_text(encoding="utf-8"))
    original = service.create_profile(family="challenge", payload=payload, created_by="TEST", publish=True)
    draft_payload = copy.deepcopy(payload)
    draft_payload["profile"]["status"] = "draft"
    draft = service.create_profile(family="challenge", payload=draft_payload, created_by="TEST", supersedes_revision_id=original["revisionId"])
    assert draft["version"] == original["version"]
    assert draft["revisionId"] != original["revisionId"]
    assert draft["payloadSha256"] != original["payloadSha256"]
    assert service.validate_profile_revision(draft["revisionId"])["valid"] is True
    source = (root / "src/baloot_platform/service/foundry_dashboard/src/main.tsx").read_text(encoding="utf-8")
    clone = source.split("const cloneDraft = async () => {", 1)[1].split("const validateDraft", 1)[0]
    assert "nextPatchVersion" not in clone


def test_validation_budget_successor_keeps_published_revision_replayable(root, tmp_path):
    service = _service(root, tmp_path)
    selections = []
    for name in ("intelligent", "intelligent_validation_5s"):
        selections.append(service.bootstrap_packaged_bundle(
            actor_id="TEST-VALIDATION-BUDGET", scope="environment",
            environment="validation-budget-test",
            bundle_path=f"configs/bundle_ortools_research_native_v3_{name}.yaml",
        ))
    old, new = selections
    assert old["bundle"]["revisionId"] != new["bundle"]["revisionId"]
    assert old["profileRevisions"]["challenge"]["payloadSha256"] != new["profileRevisions"]["challenge"]["payloadSha256"]
    restored = service.resolve(revision_id=old["bundle"]["revisionId"])
    assert restored["profiles"] == old["profiles"]
    for selected, seconds in ((restored, 1.0), (new, 5.0)):
        block = selected["profiles"]["challenge"]["scenarioResearchV4"]
        assert block["searchBudgets"]["profiles"]["interactive_validation_v1"]["maximumWallSeconds"] == seconds
        assert block["proofBudgets"] == old["profiles"]["challenge"]["scenarioResearchV4"]["proofBudgets"]


def test_native_delayed_draft_roundtrips_without_runtime_activation(root, tmp_path):
    service = _service(root, tmp_path)
    before = service.resolve()
    payload = yaml.safe_load(
        (root / "configs/challenge/native_delayed_payoff_v3.yaml").read_text(encoding="utf-8")
    )
    draft = service.create_profile(
        family="challenge", payload=payload, created_by="TEST-DELAYED-DRAFT",
    )
    assert draft["status"] == "draft" and draft["publishedAt"] is None
    assert draft["payload"]["tactical_detectors"]["nativeDelayedPayoff"] == {
        "gainMetric": "raw_card_points", "minimumGain": 8,
    }
    cold = VersionedConfigurationService(
        SQLiteConfigurationStore(tmp_path / "configuration.sqlite3"),
        root=root, profile=service.profile,
    )
    saved = cold.store.get_profile(draft["revisionId"])
    assert saved is not None and saved.to_dict() == draft
    validation = cold.validate_profile_revision(draft["revisionId"])
    assert validation["valid"] is True
    assert validation["automaticProductionApply"] is False
    with pytest.raises(PermissionError, match="requires a published revision"):
        cold.resolve_profile(
            family="challenge", profile_id=draft["profileId"],
            revision_id=draft["revisionId"],
        )
    after = cold.resolve()
    assert after["bundle"]["revisionId"] == before["bundle"]["revisionId"]
    assert after["profiles"] == before["profiles"]


def test_sqlite_draft_patch_uses_etag_and_keeps_published_immutable(
    root: Path, tmp_path: Path
) -> None:
    service = _service(root, tmp_path)
    draft = _draft_performance(service)
    payload = copy.deepcopy(draft["payload"])
    payload["budgets"] = dict(payload["budgets"])
    payload["budgets"]["configuration_resolve_p95_ms"] += 1

    updated = service.update_profile(
        draft["revisionId"],
        payload=payload,
        expected_etag=draft["etag"],
        actor_id="TEST",
    )
    assert updated["etag"] == 2
    assert updated["payloadSha256"] != draft["payloadSha256"]
    assert service.validate_profile_revision(draft["revisionId"])["valid"] is True
    with pytest.raises(RuntimeError, match="etag conflict"):
        service.update_profile(
            draft["revisionId"],
            payload=payload,
            expected_etag=1,
            actor_id="TEST",
        )

    published = service.publish_profile(
        draft["revisionId"], expected_etag=2, actor_id="TEST"
    )
    with pytest.raises(ValueError, match="only draft"):
        service.update_profile(
            published["revisionId"],
            payload=payload,
            expected_etag=published["etag"],
            actor_id="TEST",
        )
    events = service.store.events("profile", draft["revisionId"])
    assert any(event["eventType"] == "draft_updated" for event in events)


class _FakeResult:
    def __init__(
        self,
        row: dict[str, Any] | None = None,
        rows: list[dict[str, Any]] | None = None,
    ):
        self.row = row
        self.rows = rows or []

    def fetchone(self) -> dict[str, Any] | None:
        return self.row

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self.rows)


class _FakeConnection:
    def __init__(self, current: dict[str, Any]):
        self.current = current
        self.heads: dict[tuple[str, str], dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.epoch = 1
        self.statements: list[str] = []

    def execute(self, sql: str, args: Any = None) -> _FakeResult:
        self.statements.append(" ".join(sql.split()))
        if sql.startswith("SELECT set_config"):
            return _FakeResult()
        if sql.startswith("INSERT INTO configuration.aggregate_heads"):
            aggregate_type, aggregate_id, *_ = args
            self.heads.setdefault(
                (aggregate_type, aggregate_id),
                {
                    "next_sequence": 1,
                    "etag": 1,
                    "updated_at": "2026-01-01T00:00:00+00:00",
                },
            )
            return _FakeResult()
        if "FROM configuration.aggregate_heads" in sql and "FOR UPDATE" in sql:
            return _FakeResult(dict(self.heads[(args[0], args[1])]))
        if sql.startswith("UPDATE configuration.aggregate_heads"):
            next_sequence, updated_at, aggregate_type, aggregate_id, expected_etag = (
                args
            )
            head = self.heads[(aggregate_type, aggregate_id)]
            assert head["etag"] == expected_etag
            head.update(
                {
                    "next_sequence": next_sequence,
                    "etag": expected_etag + 1,
                    "updated_at": updated_at,
                }
            )
            return _FakeResult(dict(head))
        if "COALESCE(MAX(sequence),0) AS max_sequence" in sql:
            return _FakeResult({"max_sequence": self.current["sequence"]})
        if "FROM configuration.profile_revisions" in sql and "FOR UPDATE" in sql:
            return _FakeResult(dict(self.current))
        if "UPDATE configuration.profile_revisions" in sql:
            profile_id, version, payload_json, payload_hash, updated_at, _, _ = args
            self.current.update(
                {
                    "profile_id": profile_id,
                    "version": version,
                    "payload": payload_json,
                    "payload_sha256": payload_hash,
                    "updated_at": updated_at,
                    "etag": self.current["etag"] + 1,
                }
            )
            return _FakeResult(dict(self.current))
        if "SELECT sequence,event_hash FROM configuration.events" in sql:
            matching = [
                event
                for event in self.events
                if event["aggregate_type"] == args[0]
                and event["aggregate_id"] == args[1]
            ]
            return _FakeResult(dict(matching[-1]) if matching else None)
        if sql.startswith("INSERT INTO configuration.events"):
            (
                event_id,
                aggregate_type,
                aggregate_id,
                sequence,
                event_type,
                actor_id,
                payload,
                previous_hash,
                event_hash,
                created_at,
            ) = args
            self.events.append(
                {
                    "event_id": event_id,
                    "aggregate_type": aggregate_type,
                    "aggregate_id": aggregate_id,
                    "sequence": sequence,
                    "event_type": event_type,
                    "actor_id": actor_id,
                    "payload": payload,
                    "previous_hash": previous_hash,
                    "event_hash": event_hash,
                    "created_at": created_at,
                }
            )
            return _FakeResult()
        if sql.startswith("INSERT INTO configuration.invalidation_epochs"):
            self.epoch += 1
            return _FakeResult({"epoch": self.epoch, "updated_at": args[-1]})
        raise AssertionError(sql)


class _FakePool:
    def __init__(self, connection: _FakeConnection):
        self._connection = connection

    @contextmanager
    def connection(self):
        yield self._connection


def test_postgres_draft_patch_uses_same_optimistic_contract() -> None:
    row = {
        "revision_id": "CPR-TEST",
        "family": "performance",
        "profile_id": "before",
        "version": "1.0.0",
        "scope": "global",
        "scope_key": "*",
        "tenant_id": None,
        "environment": None,
        "status": "draft",
        "payload": {"profile": {"id": "before", "version": "1.0.0"}},
        "payload_sha256": "0" * 64,
        "sequence": 1,
        "effective_from": None,
        "effective_until": None,
        "rollout_percentage": 100,
        "rollout_seed": "default",
        "created_by": "TEST",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
        "published_by": None,
        "published_at": None,
        "supersedes_revision_id": None,
        "etag": 1,
    }
    store = PostgresConfigurationStore.__new__(PostgresConfigurationStore)
    connection = _FakeConnection(row)
    store.pool = _FakePool(connection)
    result = store.update_profile_draft(
        "CPR-TEST",
        expected_etag=1,
        profile_id="after",
        version="2.0.0",
        payload={"profile": {"id": "after", "version": "2.0.0"}},
        actor_id="TEST",
    )
    assert result.profile_id == "after"
    assert result.version == "2.0.0"
    assert result.etag == 2
    assert [event["event_type"] for event in connection.events] == ["draft_updated"]
    assert connection.epoch == 2
    assert any("payload=%s::jsonb" in sql for sql in connection.statements)
    assert all("payload_json" not in sql for sql in connection.statements)


class _Compiled:
    def __init__(self, publishable: bool):
        self.publishable = publishable

    def to_dict(self, *, include_payloads: bool = False) -> dict[str, Any]:
        return {
            "sha256": "a" * 64,
            "compiledDomain": {
                "compilerVersion": "test_compiler_v1",
                "coverage": {
                    "covered": 3 if self.publishable else 2,
                    "total": 3,
                    "complete": self.publishable,
                },
                "publishable": self.publishable,
                "sha256": "b" * 64,
            },
        }


def test_draft_bundle_compile_is_preview_only_and_publication_is_gated(
    root: Path, tmp_path: Path
) -> None:
    service = _service(root, tmp_path)
    current = service.resolve()
    service.set_bundle_compiler(lambda _: _Compiled(False))
    draft = service.create_bundle(
        bundle_id="draft_domain_test",
        version="1.0.0",
        mode="full",
        component_revisions={
            family: item["revisionId"]
            for family, item in current["profileRevisions"].items()
        },
        created_by="TEST",
        force_new_revision=True,
    )
    preview = service.compile_bundle(draft["revisionId"])
    assert preview["previewOnly"] is True
    assert preview["automaticProductionApply"] is False
    assert preview["publishable"] is False
    assert service.resolve()["bundle"]["revisionId"] == current["bundle"]["revisionId"]
    with pytest.raises(ValueError, match="coverage is incomplete"):
        service.publish_bundle(draft["revisionId"], expected_etag=1, actor_id="TEST")
    assert service.store.get_bundle(draft["revisionId"]).status == "draft"

    service.set_bundle_compiler(lambda _: _Compiled(True))
    published = service.publish_bundle(
        draft["revisionId"], expected_etag=1, actor_id="TEST"
    )
    assert published["status"] == "published"


def test_bundle_compile_cache_reuses_immutable_revision(root: Path, tmp_path: Path) -> None:
    service = _service(root, tmp_path)
    current = service.resolve()
    calls = 0

    def compiler(_resolved: dict[str, Any]) -> _Compiled:
        nonlocal calls
        calls += 1
        return _Compiled(True)

    service.set_bundle_compiler(compiler)
    draft = service.create_bundle(
        bundle_id="compile_cache_test",
        version="1.0.0",
        mode="full",
        component_revisions={
            family: item["revisionId"]
            for family, item in current["profileRevisions"].items()
        },
        created_by="TEST",
        force_new_revision=True,
    )
    first = service.compile_bundle(draft["revisionId"])
    second = service.compile_bundle(draft["revisionId"])
    assert calls == 1
    assert first == second


def test_bundle_compile_budget_fails_closed(root: Path, tmp_path: Path) -> None:
    service = _service(root, tmp_path)
    current = service.resolve()
    service.maximum_compile_seconds = 0.01
    service.set_bundle_compiler(lambda _: (time.sleep(0.03), _Compiled(True))[1])
    draft = service.create_bundle(
        bundle_id="compile_budget_test",
        version="1.0.0",
        mode="full",
        component_revisions={
            family: item["revisionId"]
            for family, item in current["profileRevisions"].items()
        },
        created_by="TEST",
        force_new_revision=True,
    )
    with pytest.raises(ConfigurationCompileBudgetExceeded, match="server budget"):
        service.compile_bundle(draft["revisionId"])


def test_bundle_compile_route_returns_safe_budget_next_step(root: Path, tmp_path: Path) -> None:
    service = _service(root, tmp_path)
    current = service.resolve()
    service.maximum_compile_seconds = 0.01
    service.set_bundle_compiler(lambda _: (time.sleep(0.03), _Compiled(True))[1])
    draft = service.create_bundle(
        bundle_id="compile_route_budget_test",
        version="1.0.0",
        mode="full",
        component_revisions={
            family: item["revisionId"]
            for family, item in current["profileRevisions"].items()
        },
        created_by="TEST",
        force_new_revision=True,
    )
    headers = {"x-api-key": "test", "x-baloot-role": "admin"}
    with _configuration_client(service, tmp_path) as client:
        response = client.post(
            f"/api/v2/configuration/bundles/{draft['revisionId']}:compile",
            headers=headers,
        )
    assert response.status_code == 504
    assert response.json()["detail"].endswith("refresh and retry the preview")


def _configuration_client(service: VersionedConfigurationService, tmp_path: Path) -> TestClient:
    identities = IdentityService(SQLiteIdentityStore(tmp_path / "identity.sqlite3"))
    app = FastAPI()
    app.state.authorization_policy = AuthorizationPolicy()
    app.add_exception_handler(ConfigurationIntegrityError, configuration_integrity_response)
    app.add_exception_handler(ConfigurationScheduleConflict, configuration_schedule_conflict_response)

    @app.middleware("http")
    async def mark_api_key(request: Request, call_next):
        request.state.api_key_valid = request.headers.get("x-api-key") == "test"
        return await call_next(request)

    app.include_router(
        build_configuration_router(
            service,
            identities,
            app.state.authorization_policy,
            {"id": "test"},
            {"id": "test"},
        )
    )
    return TestClient(app)


@pytest.mark.parametrize("prefix", ["/api/v1/configuration-registry", "/api/v2/configuration"])
def test_profile_audit_records_the_reason_for_each_operation(root, tmp_path, monkeypatch, prefix):
    service = _service(root, tmp_path)
    payload = copy.deepcopy(service.resolve()["profiles"]["performance"])
    payload["profile"].update(id="audit_reason_test", version="99.0.1")
    registry = "/api/v1/configuration-registry"
    headers = {"x-api-key": "test", "x-baloot-role": "admin", "x-baloot-subject-id": "FIXTURE-CREATOR"}
    publisher = {**headers, "x-baloot-subject-id": "FIXTURE-PUBLISHER"}
    create_time = "2026-07-01T12:00:00+00:00"
    publish_time = "2026-07-02T12:00:00+00:00"
    monkeypatch.setattr(configuration_store, "utc_now", lambda: create_time)

    with _configuration_client(service, tmp_path) as client:
        body = {"family": "performance", "payload": payload}
        for invalid in (" ", "  ", "x" * 2001, "bad\0value", 123):
            denied = client.post(f"{prefix}/profiles", headers=headers, json={**body, "reason": invalid})
            assert denied.status_code == 422
        assert service.store.list_profiles(profile_id="audit_reason_test") == []

        created = client.post(f"{prefix}/profiles", headers=headers, json={**body, "reason": "  Evaluate candidate  "})
        assert created.status_code == 201, created.text
        revision_id = created.json()["revisionId"]
        history_url = f"{registry}/profiles/{revision_id}/events"
        before = client.get(history_url, headers=headers).json()
        assert before["verification"]["valid"]
        assert len(before["items"]) == 1

        publish_url = f"{prefix}/profiles/{revision_id}:publish"
        monkeypatch.setattr(configuration_store, "utc_now", lambda: publish_time)
        denied = client.post(publish_url, headers=publisher, json={"expectedEtag": 1, "reason": "  "})
        assert denied.status_code == 422
        assert client.get(history_url, headers=headers).json() == before
        published = client.post(
            publish_url, headers=publisher, json={"expectedEtag": 1, "reason": "Approve measured result"},
        )
        assert published.status_code == 200, published.text
        history = client.get(history_url, headers=headers).json()

        payload["profile"]["version"] = "99.0.2"
        immediate = client.post(
            f"{prefix}/profiles", headers=headers,
            json={**body, "publish": True, "reason": "Initialize synthetic configuration"},
        )
        assert immediate.status_code == 201, immediate.text
        immediate_history = service.store.events_with_verification("profile", immediate.json()["revisionId"])
        assert immediate_history["verification"]["valid"]
        assert [
            (event["eventType"], event["actorId"], event["createdAt"], event["payload"]["reason"])
            for event in immediate_history["items"]
        ] == [
            (kind, "FIXTURE-CREATOR", publish_time, "Initialize synthetic configuration")
            for kind in ("created", "published")
        ]

    created_event, published_event = history["items"]
    assert created_event == before["items"][0]
    assert [
        (event["eventType"], event["actorId"], event["createdAt"], event["payload"]["reason"])
        for event in history["items"]
    ] == [
        ("created", "FIXTURE-CREATOR", create_time, "Evaluate candidate"),
        ("published", "FIXTURE-PUBLISHER", publish_time, "Approve measured result"),
    ]
    assert published_event["previousHash"] == created_event["eventHash"]
    assert history["verification"]["valid"]


def test_mcp_profile_tools_forward_optional_audit_reasons(root, tmp_path, monkeypatch):
    from baloot_platform.security import Scope
    from baloot_platform.service import mcp_server

    service = _service(root, tmp_path)
    payload = copy.deepcopy(service.resolve()["profiles"]["performance"])
    payload["profile"].update(id="mcp_audit_reason_test", version="99.0.1")
    headers = {"x-api-key": "test", "x-baloot-role": "admin", "x-baloot-subject-id": "FIXTURE-MCP"}
    create_tool, publish_tool = "create_configuration_profile", "publish_configuration_profile"
    for tool in mcp_server.V19_TOOL_DEFINITIONS:
        if tool["name"] in (create_tool, publish_tool):
            assert "reason" in tool["inputSchema"]["properties"]
            assert "reason" not in tool["inputSchema"]["required"]

    with _configuration_client(service, tmp_path) as client:
        def api(method, url, data):
            response = client.request(method, url, headers=headers, json=data)
            assert response.is_success, response.text
            return response.json()

        monkeypatch.setattr(mcp_server, "_api", api)
        monkeypatch.setenv("BALOOT_MCP_ALLOW_MUTATIONS", "true")
        token = mcp_server._REQUEST_SCOPES.set(frozenset({Scope.CONFIG_ADMIN.value}))
        try:
            revision = mcp_server._call_tool(create_tool, {
                "family": "performance", "payload": payload, "reason": "Compare synthetic cases",
            })
            mcp_server._call_tool(publish_tool, {
                "row_id": revision["revisionId"], "expected_etag": revision["etag"],
                "reason": "Accept the comparison",
            })
        finally:
            mcp_server._REQUEST_SCOPES.reset(token)
    history = service.store.events_with_verification("profile", revision["revisionId"])
    created, published = history["items"]
    assert created["payload"]["reason"] == "Compare synthetic cases"
    assert published["payload"]["reason"] == "Accept the comparison"
    assert history["verification"]["valid"]


def test_v1_and_v2_profile_routes_share_the_draft_update_contract(
    root: Path, tmp_path: Path
) -> None:
    service = _service(root, tmp_path)
    client = _configuration_client(service, tmp_path)
    headers = {
        "x-api-key": "test",
        "x-baloot-role": "admin",
        "x-baloot-subject-id": "TEST",
    }
    draft = _draft_performance(service)
    payload = copy.deepcopy(draft["payload"])
    payload["profile"]["version"] = "99.0.1"
    response = client.patch(
        f"/api/v2/configuration/profiles/{draft['revisionId']}",
        headers=headers,
        json={"expectedEtag": 1, "payload": payload},
    )
    assert response.status_code == 200
    assert response.json()["etag"] == 2
    validated = client.post(
        f"/api/v2/configuration/profiles/{draft['revisionId']}:validate",
        headers=headers,
    )
    assert validated.status_code == 200
    assert validated.json()["valid"] is True
    legacy = client.get(
        f"/api/v1/configuration-registry/profiles/{draft['revisionId']}",
        headers=headers,
    )
    assert legacy.status_code == 200
    assert legacy.json()["etag"] == 2
    conflict = client.patch(
        f"/api/v1/configuration-registry/profiles/{draft['revisionId']}",
        headers=headers,
        json={"expectedEtag": 1, "payload": payload},
    )
    assert conflict.status_code == 409

    endpoint = "/api/v1/configuration-registry/profiles"
    payload["profile"]["version"] = "99.0.2"
    create = {"family": "performance", "payload": payload, "publish": True}
    invalid = client.post(
        "/api/v2/configuration/profiles", headers=headers,
        json={**create, "effectiveFrom": "2026-07-01T12:00"},
    )
    assert invalid.status_code == 422
    assert invalid.json()["detail"].startswith("effectiveFrom requires")
    explicit_null = client.post(
        endpoint, headers=headers, json={**create, "localSchedule": None}
    )
    assert explicit_null.status_code == 422
    assert explicit_null.json()["detail"][0]["loc"] == ["body", "localSchedule"]
    local = {
        "timeZone": "America/New_York",
        "effectiveFrom": "2026-07-01T12:00:00",
        "effectiveUntil": "2026-07-01T13:00:00",
    }
    missing_zone = client.post(
        endpoint, headers=headers, json={**create, "localSchedule": {"effectiveFrom": local["effectiveFrom"]}}
    )
    assert missing_zone.status_code == 422
    assert missing_zone.json()["detail"][0]["loc"] == ["body", "localSchedule", "timeZone"]
    bad_zone = client.post(
        endpoint, headers=headers,
        json={**create, "localSchedule": {**local, "timeZone": "Mars/Olympus"}},
    )
    assert bad_zone.status_code == 422
    assert bad_zone.json()["detail"].startswith("localSchedule.timeZone")
    scheduled = client.post(endpoint, headers=headers, json={**create, "localSchedule": local})
    assert scheduled.status_code == 201, scheduled.text
    profile = scheduled.json()
    assert profile["localSchedule"] == {**local, "zoneDataVersion": IANA_VERSION}
    assert profile["effectiveFrom"] == "2026-07-01T16:00:00+00:00"
    assert profile["effectiveUntil"] == "2026-07-01T17:00:00+00:00"
    different_schedule = client.post(
        endpoint, headers=headers,
        json={**create, "localSchedule": {**local, "effectiveFrom": "2026-07-01T11:00:00"}},
    )
    assert different_schedule.status_code == 409, different_schedule.text
    assert profile["revisionId"] in different_schedule.json()["detail"]
    assert "Reuse its schedule" in different_schedule.json()["detail"]
    legacy_resolution = f"{endpoint}:resolve"
    for at_time, expected in (
        ("2026-07-01T16:00:00", 200),
        ("2026-07-01T16:00:00Z", 200),
        ("2026-07-01T17:00:00Z", 404),
    ):
        resolved = client.get(
            legacy_resolution,
            headers=headers,
            params={"family": "performance", "profileId": profile["profileId"], "atTime": at_time},
        )
        assert resolved.status_code == expected, resolved.text
        if expected == 200:
            assert resolved.json()["revisionId"] == profile["revisionId"]

    bundles = "/api/v2/configuration/bundles"
    components = dict(service.resolve()["bundle"]["componentRevisions"])
    bundle_request = {
        "bundleId": "schedule-test", "version": "1.0.0",
        "componentRevisions": components, "effectiveUntil": "2026-07-01T17:00:00Z",
        "localSchedule": {"timeZone": local["timeZone"], "effectiveFrom": local["effectiveFrom"]},
    }
    bundle_response = client.post(bundles, headers=headers, json=bundle_request)
    assert bundle_response.status_code == 201, bundle_response.text
    alternate = client.post(
        bundles, headers=headers,
        json={**bundle_request, "effectiveUntil": "2026-07-01T18:00:00Z"},
    )
    assert alternate.status_code == 409, alternate.text
    assert bundle_response.json()["revisionId"] in alternate.json()["detail"]
    listed = client.get(bundles, headers=headers, params={"bundleId": "schedule-test"})
    assert listed.status_code == 200, listed.text
    assert listed.json()["items"] == [bundle_response.json()]

    # Simulate a saved instant from older zone rules.
    with service.store._connect() as connection:
        connection.execute(
            "UPDATE configuration_profile_revisions SET effective_from=? WHERE revision_id=?",
            ("2026-07-01T15:00:00+00:00", profile["revisionId"]),
        )
    fault = client.get(
        legacy_resolution,
        headers=headers,
        params={"family": "performance", "profileId": profile["profileId"],
                "atTime": "2026-07-01T16:01:00Z"},
    )
    assert fault.status_code == 503, fault.text
    assert profile["revisionId"] in fault.json()["detail"]
    assert "localSchedule.effectiveFrom maps to a different UTC instant" in fault.json()["detail"]

    bundle = bundle_response.json()
    with service.store._connect() as connection:
        connection.execute(
            "UPDATE configuration_bundle_revisions SET effective_from=? WHERE revision_id=?",
            ("2026-07-01T15:00:00+00:00", bundle["revisionId"]),
        )
    fault = client.get(
        f"/api/v1/configuration-registry/bundles/{bundle['revisionId']}:resolve",
        headers=headers, params={"allowDraft": "true"},
    )
    assert fault.status_code == 503, fault.text
    assert bundle["revisionId"] in fault.json()["detail"]


def test_v1_offsetless_schedule_and_resolution_keep_legacy_utc(
    root: Path, tmp_path: Path,
) -> None:
    service = _service(root, tmp_path)
    client = _configuration_client(service, tmp_path)
    headers = {"x-api-key": "test", "x-baloot-role": "admin"}
    registry = "/api/v1/configuration-registry"
    bounds = {"effectiveFrom": "2026-07-01 12:00", "effectiveUntil": "2026-07-01T13:00"}
    baseline = service.resolve()
    payload = copy.deepcopy(baseline["profiles"]["performance"])
    payload["profile"].update(id="legacy_utc_test", version="99.0.4")
    profile_result = client.post(f"{registry}/profiles", headers=headers, json={
        "family": "performance", "payload": payload, "publish": True, **bounds,
    })
    assert profile_result.status_code == 201, profile_result.text
    profile = profile_result.json()
    components = {**baseline["bundle"]["componentRevisions"], "performance": profile["revisionId"]}
    bundle_result = client.post(f"{registry}/bundles", headers=headers, json={
        "bundleId": "legacy-utc-test", "version": "1.0.0",
        "componentRevisions": components, "publish": True, **bounds,
    })
    assert bundle_result.status_code == 201, bundle_result.text
    bundle = bundle_result.json()
    for revision in (profile, bundle):
        assert revision["effectiveFrom"] == "2026-07-01T12:00:00+00:00"
        assert revision["effectiveUntil"] == "2026-07-01T13:00:00+00:00"
    assert service.store.get_profile(profile["revisionId"]).effective_from == profile["effectiveFrom"]
    assert service.store.get_bundle(bundle["revisionId"]).effective_until == bundle["effectiveUntil"]
    with service.store._connect() as connection:
        connection.execute(
            "UPDATE configuration_profile_revisions SET effective_from=? WHERE revision_id=?",
            (bounds["effectiveFrom"], profile["revisionId"]),
        )
        connection.execute(
            "UPDATE configuration_bundle_revisions SET effective_until=? WHERE revision_id=?",
            (bounds["effectiveUntil"], bundle["revisionId"]),
        )
    for path, query in (
        ("profiles:resolve", {"family": "performance", "profileId": profile["profileId"]}),
        ("resolve", {"bundleId": bundle["bundleId"]}),
        ("resolve-v2", {"bundleId": bundle["bundleId"]}),
    ):
        offsetless = client.get(f"{registry}/{path}", headers=headers, params={**query, "atTime": "2026-07-01 12:30"})
        explicit = client.get(f"{registry}/{path}", headers=headers, params={**query, "atTime": "2026-07-01T12:30:00Z"})
        assert offsetless.status_code == explicit.status_code == 200, offsetless.text
        assert offsetless.json() == explicit.json()


@pytest.mark.parametrize("headers, status", [
    ({}, 401),
    ({"x-api-key": "test", "x-baloot-role": "player"}, 403),
])
@pytest.mark.parametrize("operation", ["preview", "freeze", "create-profile", "create-bundle", "rollback"])
def test_configuration_schedule_routes_refuse_unauthorized_operations_without_writes(
    root: Path, tmp_path: Path, headers: dict[str, str], status: int, operation: str,
) -> None:
    service = _service(root, tmp_path)
    baseline = service.resolve()
    published = baseline["bundle"]
    components = published["componentRevisions"]
    registry = "/api/v1/configuration-registry"
    local = {"timeZone": "America/New_York", "effectiveFrom": "2026-07-01T12:00"}
    draft = service.create_bundle(
        bundle_id="restricted-draft", version="1.0.0", mode="full",
        component_revisions=components, created_by="TEST",
    )
    draft_path = f"{registry}/bundles/{draft['revisionId']}"
    payload = copy.deepcopy(baseline["profiles"]["performance"])
    payload["profile"].update(id="restricted_profile", version="99.0.4")
    routes = {
        "preview": ("GET", f"{draft_path}:resolve?allowDraft=true", None),
        "freeze": ("GET", f"{draft_path}:resolve-v2", None),
        "create-profile": ("POST", f"{registry}/profiles", {
            "family": "performance", "payload": payload, "localSchedule": local,
        }),
        "create-bundle": ("POST", "/api/v2/configuration/bundles", {
            "bundleId": "restricted-bundle", "version": "1.0.0",
            "componentRevisions": components, "localSchedule": local,
        }),
        "rollback": ("POST", f"{registry}/bundles/{published['revisionId']}:rollback", {"newVersion": "99.0.4"}),
    }
    method, path, body = routes[operation]
    with service.store._connect() as connection, _configuration_client(service, tmp_path) as client:
        def snapshot():
            tables = ("configuration_profile_revisions", "configuration_bundle_revisions", "configuration_events")
            return tuple(connection.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall() for table in tables)

        before = snapshot()
        response = client.request(method, path, headers=headers, json=body)
        assert response.status_code == status, response.text
        assert snapshot() == before


@pytest.mark.real_clock
def test_grpc_keeps_existing_scheduled_content_and_maps_schedule_errors(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import grpc

    from baloot_platform.generated import configuration_pb2 as proto
    from baloot_platform.generated.configuration_pb2_grpc import ConfigurationControlStub
    from baloot_platform.service import api, grpc_service

    service = _service(root, tmp_path)
    monkeypatch.setattr(api, "CONFIGURATION", service)
    monkeypatch.setenv("BALOOT_RUNTIME", str(tmp_path))
    monkeypatch.setenv("BALOOT_API_KEY", "test")
    monkeypatch.setenv("BALOOT_GRPC_BIND", "127.0.0.1:0")
    monkeypatch.delenv("BALOOT_GRPC_TLS_CERT", raising=False)
    monkeypatch.delenv("BALOOT_GRPC_TLS_KEY", raising=False)

    baseline = service.resolve()
    payload = copy.deepcopy(baseline["profiles"]["performance"])
    payload["profile"].update(id="grpc_schedule_test", version="99.0.4")
    schedule = {"timeZone": "America/New_York", "effectiveFrom": "2026-07-01T12:00"}
    profile = service.create_profile(
        family="performance", payload=payload, created_by="TEST", publish=True, local_schedule=schedule,
    )
    components = {**baseline["bundle"]["componentRevisions"], "performance": profile["revisionId"]}
    bundle = service.create_bundle(
        bundle_id="grpc-schedule-test", version="1.0.0", mode="full", component_revisions=components,
        created_by="TEST", publish=True, local_schedule=schedule,
    )
    create_profile = proto.ProfileDraft(family="performance", canonical_json=json.dumps(payload).encode(), publish=True)
    create_bundle = proto.BundleDraft(bundle_id=bundle["bundleId"], version="1.0.1", components=components, publish=True)
    profile_resolution = proto.ProfileResolution(family="performance", profile_id=profile["profileId"])
    bundle_resolution = proto.BundleResolution(revision_id=bundle["revisionId"])
    rollback = proto.BundleRollback(revision_id=bundle["revisionId"], new_version="1.0.1")
    metadata = (("x-api-key", "test"),)
    original_server = grpc.aio.server

    def with_client(*args, **kwargs):
        server = original_server(*args, **kwargs)
        bind = server.add_insecure_port
        port = None

        def bind_ephemeral(address):
            nonlocal port
            port = bind(address)
            return port

        async def exercise():
            try:
                assert port
                async with grpc.aio.insecure_channel(f"127.0.0.1:{port}") as channel:
                    client = ConfigurationControlStub(channel)
                    audit_payload = copy.deepcopy(payload)
                    audit_payload["profile"].update(id="grpc_audit_reason_test")
                    audit_request = proto.ProfileDraft(
                        family="performance", canonical_json=json.dumps(audit_payload).encode(),
                        reason="Try a synthetic profile",
                    )
                    created = await client.CreateProfile(audit_request, metadata=metadata, timeout=5)
                    revision_id = json.loads(created.canonical_json)["revisionId"]
                    empty_reason = proto.Identifier(value=revision_id, expected_etag=1, reason="")
                    with pytest.raises(grpc.aio.AioRpcError) as failure:
                        await client.PublishProfile(empty_reason, metadata=metadata, timeout=5)
                    assert failure.value.code() == grpc.StatusCode.FAILED_PRECONDITION
                    legacy = proto.Identifier(value=revision_id, expected_etag=1)
                    await client.PublishProfile(legacy, metadata=metadata, timeout=5)
                    history = service.store.events_with_verification("profile", revision_id)
                    assert history["verification"]["valid"]
                    assert [event["payload"].get("reason") for event in history["items"]] == [
                        "Try a synthetic profile", None,
                    ]

                    audit_payload["profile"]["version"] = "99.0.5"
                    audit_request.canonical_json = json.dumps(audit_payload).encode()
                    audit_request.ClearField("reason")
                    legacy_create = await client.CreateProfile(audit_request, metadata=metadata, timeout=5)
                    revision_id = json.loads(legacy_create.canonical_json)["revisionId"]
                    with_reason = proto.Identifier(value=revision_id, expected_etag=1, reason="Accept the result")
                    await client.PublishProfile(with_reason, metadata=metadata, timeout=5)
                    history = service.store.events_with_verification("profile", revision_id)
                    assert history["verification"]["valid"]
                    assert [event["payload"].get("reason") for event in history["items"]] == [
                        None, "Accept the result",
                    ]

                    for call, request, revision in (
                        (client.CreateProfile, create_profile, profile),
                        (client.CreateBundle, create_bundle, bundle),
                    ):
                        result = await call(request, metadata=metadata, timeout=5)
                        assert json.loads(result.canonical_json)["revisionId"] == revision["revisionId"]
                    for name, call, request in (
                        ("create_profile", client.CreateProfile, create_profile),
                        ("create_bundle", client.CreateBundle, create_bundle),
                        ("resolve_profile", client.ResolveProfile, profile_resolution),
                        ("resolve", client.ResolveBundle, bundle_resolution),
                        ("freeze_v2", client.ResolveEffectiveRuntimeConfigV2, bundle_resolution),
                        ("rollback_bundle", client.RollbackBundle, rollback),
                    ):
                        for error, code, next_step in (
                            (ConfigurationScheduleConflict("Reuse the schedule or submit different content."),
                             grpc.StatusCode.ALREADY_EXISTS, "Reuse the schedule"),
                            (ConfigurationIntegrityError("TEST-REVISION", "invalid saved schedule"),
                             grpc.StatusCode.UNAVAILABLE, "restore a verified revision"),
                        ):
                            with monkeypatch.context() as operation, pytest.raises(grpc.aio.AioRpcError) as failure:
                                operation.setattr(service, name, Mock(side_effect=error))
                                await call(request, metadata=metadata, timeout=5)
                            assert failure.value.code() == code
                            assert next_step in failure.value.details()
            finally:
                await server.stop(None)

        server.add_insecure_port = bind_ephemeral
        server.wait_for_termination = exercise
        return server

    monkeypatch.setattr(grpc.aio, "server", with_client)
    asyncio.run(grpc_service.serve())


@pytest.mark.parametrize("environment", [None, "research-native-v3"])
@pytest.mark.parametrize("entry_point", ["http", "grpc", "worker"])
def test_api_reports_schedule_integrity_failures_at_boot(
    root: Path, tmp_path: Path, environment: str | None, entry_point: str,
) -> None:
    service = VersionedConfigurationService(
        SQLiteConfigurationStore(tmp_path / "configuration.sqlite3"),
        root=root,
        profile=build_bundle(root).component("configuration"),
    )
    container_module._bootstrap_packaged_configuration(service)
    resolved = service.resolve(environment=environment)
    original = resolved["bundle"]
    assert original["environment"] == environment
    payload = copy.deepcopy(resolved["profiles"]["performance"])
    payload["profile"]["version"] = "99.0.3"
    profile = service.create_profile(
        family="performance", payload=payload, created_by="TEST", publish=True,
        scope=original["scope"], environment=environment,
    )
    scheduled = service.create_bundle(
        bundle_id=original["bundleId"], version=original["version"], mode=original["mode"],
        component_revisions={**original["componentRevisions"], "performance": profile["revisionId"]},
        created_by="TEST", publish=True, scope=original["scope"], environment=environment,
        local_schedule={"timeZone": "America/New_York", "effectiveFrom": "2026-07-01T12:00:00"},
    )
    with service.store._connect() as connection:
        connection.execute(
            "UPDATE configuration_bundle_revisions SET effective_from=? WHERE revision_id=?",
            ("2026-07-01T15:00:00+00:00", scheduled["revisionId"]),
        )

    probe = subprocess.run(
        [sys.executable, "-c", """
import json
import sys
from unittest.mock import patch
from uuid import UUID

from baloot_platform.observability import configure_event_logging

entry_point, environment, revision_id, baseline_json = sys.argv[1:]
configure_event_logging()
if entry_point == 'grpc':
    import grpc
    from baloot_platform.service.grpc_service import main

    with patch.object(grpc.aio, 'server', side_effect=AssertionError('gRPC server constructed')):
        main()
    raise AssertionError('gRPC returned without refusing startup')
if entry_point == 'worker':
    from baloot_platform.service.worker import JobStore, main

    with patch.object(JobStore, 'claim', side_effect=AssertionError('video job claimed')):
        main()
    raise AssertionError('Worker returned without refusing startup')

from fastapi.testclient import TestClient
from baloot_platform.service.api import ACCESS_TOKENS, CONFIGURATION, app
from baloot_platform.service.container import build_container

baseline = json.loads(baseline_json)
registry = '/api/v1/configuration-registry'
admin = {'x-api-key': 'test', 'x-baloot-role': 'admin'}
player = {**admin, 'x-baloot-role': 'player'}
with TestClient(app) as client:
    assert client.get('/healthz').status_code == 200
    readiness = client.get('/readyz')
    assert readiness.status_code == 503, readiness.text
    assert UUID(hex=readiness.headers['x-request-id']).version == 4
    assert readiness.json() == {
        'detail': 'Configuration is unavailable. Contact a configuration administrator.',
        'requestId': readiness.headers['x-request-id'],
    }
    assert revision_id not in readiness.text
    assert not environment or environment not in readiness.text
    assert client.get('/readyz', headers=player).json()['detail'] == readiness.json()['detail']
    tenant_admin_token = ACCESS_TOKENS.issue(
        subject_id='TEST-TENANT-ADMIN', role='admin', scopes=['baloot.config.admin'], tenant_id='fixture-tenant',
    )
    tenant_readiness = client.get('/readyz', headers={'authorization': f'Bearer {tenant_admin_token}'})
    assert tenant_readiness.status_code == 503
    assert tenant_readiness.json()['detail'] == readiness.json()['detail']
    admin_readiness = client.get('/readyz', headers=admin)
    assert admin_readiness.status_code == 503
    detail = admin_readiness.json()['detail']
    if environment:
        assert set(detail) == {environment}
        detail = detail[environment]
    assert revision_id in detail
    assert 'the saved schedule cannot be verified' in detail
    assert client.get('/api/v1/options').status_code == (200 if environment else 503)
    gauge = f'baloot_research_configuration_unavailable {int(bool(environment))}'
    metrics = client.get('/metrics', headers=admin)
    assert metrics.status_code == 200, metrics.text
    assert gauge in metrics.text.splitlines()
    if not environment:
        assert client.get('/api/v1/options', headers=admin).status_code == 503
        listing = client.get(f'{registry}/bundles', headers=admin)
        assert listing.status_code == 200, listing.text
        assert revision_id in {bundle['revisionId'] for bundle in listing.json()['items']}
        request = {
            'bundleId': baseline['bundleId'], 'version': '99.0.4',
            'componentRevisions': CONFIGURATION.store.get_bundle(revision_id).component_revisions,
            'publish': True,
        }
        assert client.post(f'{registry}/bundles', headers=player, json=request).status_code == 403
        # Different verified component content yields a replacement revision.
        payload = CONFIGURATION.store.get_profile(request['componentRevisions']['performance']).to_dict()['payload']
        payload['profile']['version'] = '99.0.5'
        profile = client.post(f'{registry}/profiles', headers=admin, json={
            'family': 'performance', 'payload': payload, 'publish': True,
        })
        assert profile.status_code == 201, profile.text
        request['componentRevisions']['performance'] = profile.json()['revisionId']
        replacement = client.post(f'{registry}/bundles', headers=admin, json=request)
        assert replacement.status_code == 201, replacement.text
        assert CONFIGURATION.resolve(bundle_id=baseline['bundleId'])['bundle']['revisionId'] == replacement.json()['revisionId']
        rollback = client.post(
            f"{registry}/bundles/{baseline['revisionId']}:rollback", headers=admin,
            json={'newVersion': '99.0.6'},
        )
        assert rollback.status_code == 201, rollback.text
        assert client.get('/api/v1/options', headers=admin).status_code == 503
        assert baseline['revisionId'] not in client.get('/metrics', headers=admin).text

if not environment:
    restarted = build_container()
    try:
        assert restarted.configuration_error is None
        assert restarted.configuration.resolve(bundle_id=baseline['bundleId'])['bundle']['revisionId'] == rollback.json()['revisionId']
    finally:
        restarted.shutdown()
""", entry_point, environment or "", scheduled["revisionId"], json.dumps(original)],
        env={**os.environ, "BALOOT_ROOT": str(root), "BALOOT_DATA_DIR": str(tmp_path),
             "BALOOT_RUNTIME": str(tmp_path), "BALOOT_OUTPUTS": str(tmp_path / "outputs"),
             "BALOOT_DATABASE_URL": "", "BALOOT_API_KEY": "test",
             "BALOOT_SHUTDOWN_CONTAINER_ON_APP_EXIT": "true"},
        capture_output=True, text=True, check=False,
    )
    assert probe.returncode == (0 if entry_point == "http" else 1), probe.stderr
    events = [json.loads(line) for line in probe.stderr.splitlines() if line.startswith('{"event":')]
    failure = next(event for event in events if event["event"] == "configuration.schedule_unavailable")
    assert failure["revision_id"] == scheduled["revisionId"]
    assert failure["environment"] == environment
    assert failure["error_type"] == "ConfigurationIntegrityError"
    assert failure["trace_id"]
    assert "gRPC server constructed" not in probe.stderr
    if entry_point == "worker":
        assert any(
            event["event"] == "worker.failed" and event["error_type"] == "ConfigurationIntegrityError"
            for event in events
        )


def test_foundry_rules_operator_flow_is_api_backed_and_coverage_gated(
    root: Path, tmp_path: Path
) -> None:
    service = _service(root, tmp_path)
    service.set_bundle_compiler(lambda _: _Compiled(True))
    identities = IdentityService(
        SQLiteIdentityStore(tmp_path / "operator-identity.sqlite3")
    )
    app = FastAPI()

    @app.middleware("http")
    async def mark_api_key(request: Request, call_next):
        request.state.api_key_valid = True
        return await call_next(request)

    app.include_router(
        build_configuration_router(
            service,
            identities,
            AuthorizationPolicy(),
            {"id": "test"},
            {"id": "test"},
        )
    )
    client = TestClient(app)
    headers = {
        "x-api-key": "test",
        "x-baloot-role": "admin",
        "x-baloot-subject-id": "TEST",
    }
    current = service.resolve()
    source = current["profileRevisions"]["performance"]
    payload = copy.deepcopy(current["profiles"]["performance"])
    payload["profile"] = dict(payload["profile"])
    payload["profile"].update({"version": "98.0.0", "status": "draft"})

    schema = client.get(
        "/api/v2/configuration/profile-schemas/performance", headers=headers
    )
    assert schema.status_code == 200
    assert "properties" in schema.json()
    created = client.post(
        "/api/v2/configuration/profiles",
        headers=headers,
        json={
            "family": "performance",
            "payload": payload,
            "supersedesRevisionId": source["revisionId"],
            "publish": False,
        },
    )
    assert created.status_code == 201, created.text
    draft = created.json()
    payload["profile"]["version"] = "98.0.1"
    updated = client.patch(
        f"/api/v2/configuration/profiles/{draft['revisionId']}",
        headers=headers,
        json={"payload": payload, "expectedEtag": draft["etag"]},
    )
    assert updated.status_code == 200, updated.text
    draft = updated.json()
    validated = client.post(
        f"/api/v2/configuration/profiles/{draft['revisionId']}:validate",
        headers=headers,
    )
    assert validated.status_code == 200
    assert validated.json()["valid"] is True

    components = {
        family: revision["revisionId"]
        for family, revision in current["profileRevisions"].items()
    }
    components["performance"] = draft["revisionId"]
    bundle = client.post(
        "/api/v2/configuration/bundles",
        headers=headers,
        json={
            "bundleId": current["bundle"]["bundleId"],
            "version": "98.0.0",
            "componentRevisions": components,
            "supersedesRevisionId": current["bundle"]["revisionId"],
            "allowDraftComponents": True,
        },
    )
    assert bundle.status_code == 201, bundle.text
    preview = client.post(
        f"/api/v2/configuration/bundles/{bundle.json()['revisionId']}:compile",
        headers=headers,
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["previewOnly"] is True
    assert preview.json()["publishable"] is True
    assert preview.json()["coverage"]["complete"] is True

    published_profile = client.post(
        f"/api/v2/configuration/profiles/{draft['revisionId']}:publish",
        headers=headers,
        json={"expectedEtag": draft["etag"]},
    )
    assert published_profile.status_code == 200, published_profile.text
    published_bundle = client.post(
        f"/api/v2/configuration/bundles/{bundle.json()['revisionId']}:publish",
        headers=headers,
        json={"expectedEtag": bundle.json()["etag"]},
    )
    assert published_bundle.status_code == 200, published_bundle.text
    comparison = client.get(
        "/api/v1/configuration-registry/profiles:compare",
        headers=headers,
        params={"left": source["revisionId"], "right": draft["revisionId"]},
    )
    assert comparison.status_code == 200
    assert comparison.json()["changes"]
    rollback = client.post(
        f"/api/v1/configuration-registry/bundles/{current['bundle']['revisionId']}:rollback",
        headers=headers,
        json={"newVersion": "98.0.1"},
    )
    assert rollback.status_code == 201, rollback.text
    assert rollback.json()["status"] == "published"
    retired = client.post(
        f"/api/v2/configuration/profiles/{draft['revisionId']}:retire",
        headers=headers,
        json={
            "expectedEtag": published_profile.json()["etag"],
            "reason": "operator flow verified",
        },
    )
    assert retired.status_code == 200, retired.text
    assert retired.json()["status"] == "retired"


def test_real_container_compiles_draft_bundle_with_governed_conventions_family(
    root: Path, tmp_path: Path
) -> None:
    container = build_container(root=root, writable_root=tmp_path / "runtime")
    try:
        service = container.configuration
        current = service.resolve()
        rules = copy.deepcopy(current["profiles"]["rules"])
        rules["profile"] = dict(rules["profile"])
        rules["profile"].update({"version": "99.0.0", "status": "draft"})
        rules["dealing"] = dict(rules["dealing"])
        rules["dealing"]["allow_no_cut"] = not bool(rules["dealing"]["allow_no_cut"])
        revision = service.create_profile(
            family="rules",
            payload=rules,
            created_by="TEST",
            supersedes_revision_id=current["profileRevisions"]["rules"]["revisionId"],
        )
        components = dict(current["bundle"]["componentRevisions"])
        components["rules"] = revision["revisionId"]
        bundle = service.create_bundle(
            bundle_id=current["bundle"]["bundleId"],
            version="99.0.0",
            mode="full",
            component_revisions=components,
            created_by="TEST",
            supersedes_revision_id=current["bundle"]["revisionId"],
            allow_draft_components=True,
        )

        preview = service.compile_bundle(bundle["revisionId"])

        assert preview["previewOnly"] is True
        assert preview["automaticProductionApply"] is False
        assert preview["coverage"]["complete"] is True
    finally:
        container.shutdown()


def _minimal_control_plane(precedence: str) -> dict[str, Any]:
    return {
        "governance": {"maximum_payload_bytes": 1_048_576},
        "resolution": {
            "cache_entries": 0,
            "cache_ttl_seconds": 0,
            "precedence": [precedence],
        },
    }


@pytest.mark.parametrize(
    ("scope", "scope_key", "tenant_id", "environment", "message"),
    [
        ("global", "OTHER", None, None, "scope_key"),
        ("global", "*", "TEN-A", None, "tenant_id"),
        ("environment", "prod", "TEN-A", "prod", "tenant_id"),
        ("environment", "prod", None, "staging", "must match"),
        ("tenant", "TEN-A", "TEN-B", None, "must match"),
        ("room", "ROOM-A", "", None, "nonblank"),
        ("room", "ROOM-A", None, "", "nonblank"),
    ],
)
def test_scope_normalization_rejects_dimensions_it_would_otherwise_drop(
    scope: str,
    scope_key: str | None,
    tenant_id: str | None,
    environment: str | None,
    message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        VersionedConfigurationService._scope(
            scope,
            scope_key=scope_key,
            tenant_id=tenant_id,
            environment=environment,
        )


def _profile_revision(
    revision_id: str,
    *,
    scope: str,
    scope_key: str,
    tenant_id: str | None,
    environment: str | None,
    sequence: int,
) -> ProfileRevision:
    payload = {"profile": {"id": "isolation", "version": "1.0.0"}}
    return ProfileRevision(
        revision_id=revision_id,
        family="performance",
        profile_id="isolation",
        version="1.0.0",
        scope=scope,
        scope_key=scope_key,
        tenant_id=tenant_id,
        environment=environment,
        status="published",
        payload=payload,
        payload_sha256=digest(payload),
        sequence=sequence,
        created_by="TEST",
        created_at="2026-08-10T00:00:00+00:00",
        updated_at="2026-08-10T00:00:00+00:00",
    )


def _bundle_revision(
    revision_id: str,
    *,
    scope: str,
    scope_key: str,
    tenant_id: str | None,
    environment: str | None,
    sequence: int,
) -> BundleRevision:
    components: dict[str, str] = {}
    return BundleRevision(
        revision_id=revision_id,
        bundle_id="isolation-bundle",
        version="1.0.0",
        mode="full",
        scope=scope,
        scope_key=scope_key,
        tenant_id=tenant_id,
        environment=environment,
        status="published",
        component_revisions=components,
        content_sha256=digest({"mode": "full", "components": components}),
        sequence=sequence,
        created_by="TEST",
        created_at="2026-08-10T00:00:00+00:00",
        updated_at="2026-08-10T00:00:00+00:00",
    )


class _ExactDimensionResolutionStore:
    def __init__(
        self,
        profiles: list[ProfileRevision],
        bundles: list[BundleRevision],
    ) -> None:
        self.profiles = profiles
        self.bundles = bundles
        self.profile_calls: list[dict[str, Any]] = []
        self.bundle_calls: list[dict[str, Any]] = []

    def get_invalidation_epoch(self) -> int:
        return 1

    def get_profile(self, revision_id: str) -> ProfileRevision | None:
        return next(
            (item for item in self.profiles if item.revision_id == revision_id), None
        )

    def get_bundle(self, revision_id: str) -> BundleRevision | None:
        return next(
            (item for item in self.bundles if item.revision_id == revision_id), None
        )

    def list_profiles(self, **filters: Any) -> list[ProfileRevision]:
        self.profile_calls.append(dict(filters))
        assert filters["exact_dimensions"] is True
        values = [
            item
            for item in self.profiles
            if item.family == filters["family"]
            and item.profile_id == filters["profile_id"]
            and item.scope == filters["scope"]
            and item.scope_key == filters["scope_key"]
            and item.tenant_id == filters["tenant_id"]
            and item.environment == filters["environment"]
            and item.status == filters["status"]
        ]
        return sorted(values, key=lambda item: item.sequence, reverse=True)

    def list_bundle_histories(
        self, dimensions: tuple[str | None, str, str, str | None, str | None],
        *, include_unpublished: bool = False, limit: int = 100, visible_to_tenant: str | None = None,
    ) -> list[BundleHistory]:
        bundle_id, scope, scope_key, tenant_id, environment = dimensions
        self.bundle_calls.append({"tenant_id": tenant_id, "environment": environment})
        values = [
            item
            for item in self.bundles
            if (bundle_id is None or item.bundle_id == bundle_id)
            and (item.scope, item.scope_key, item.tenant_id, item.environment) == (scope, scope_key, tenant_id, environment)
            and (include_unpublished or item.status == "published")
        ]
        values.sort(key=lambda item: item.sequence, reverse=True)
        return [BundleHistory(item, {item.revision_id: item}, frozenset({item.revision_id})) for item in values[:limit]]

    def verify_events(self, aggregate_type: str, aggregate_id: str) -> dict[str, Any]:
        return {
            "valid": True,
            "issues": [],
            "eventCount": 1,
            "eventHead": f"{aggregate_type}:{aggregate_id}",
        }


@pytest.mark.parametrize(
    ("precedence", "scope", "scope_key", "context"),
    [
        (
            "shared_game_published",
            "shared_game",
            "SAME",
            {"shared_game_id": "SAME", "tenant_id": "TEN-A", "environment": "prod"},
        ),
        (
            "room_published",
            "room",
            "SAME",
            {"room_id": "SAME", "tenant_id": "TEN-A", "environment": "prod"},
        ),
        (
            "room_published",
            "room",
            "NULL-ENV",
            {"room_id": "NULL-ENV", "tenant_id": "TEN-A"},
        ),
        (
            "room_published",
            "room",
            "NULL-TENANT",
            {"room_id": "NULL-TENANT", "environment": "prod"},
        ),
        (
            "user_experiment_published",
            "user_experiment",
            "SAME",
            {
                "user_experiment_key": "SAME",
                "tenant_id": "TEN-A",
                "environment": "prod",
            },
        ),
        (
            "video_profile_published",
            "video_profile",
            "SAME",
            {"video_profile_id": "SAME", "tenant_id": "TEN-A", "environment": "prod"},
        ),
        (
            "tenant_published",
            "tenant",
            "TEN-A",
            {"tenant_id": "TEN-A", "environment": "prod"},
        ),
        ("environment_published", "environment", "prod", {"environment": "prod"}),
        (
            "global_published",
            "global",
            "*",
            {"tenant_id": "TEN-A", "environment": "prod"},
        ),
    ],
)
def test_profile_and_bundle_resolution_preserve_exact_tenant_environment_dimensions(
    root: Path,
    precedence: str,
    scope: str,
    scope_key: str,
    context: dict[str, str],
) -> None:
    expected_tenant = (
        None if scope in {"environment", "global"} else context.get("tenant_id")
    )
    expected_environment = context.get("environment")
    wrong_environment = "staging" if expected_environment is not None else "prod"
    profiles = [
        _profile_revision(
            "CPR-WRONG-ENVIRONMENT",
            scope=scope,
            scope_key=scope_key,
            tenant_id=expected_tenant,
            environment=wrong_environment,
            sequence=30,
        ),
        _profile_revision(
            "CPR-EXPECTED",
            scope=scope,
            scope_key=scope_key,
            tenant_id=expected_tenant,
            environment=expected_environment,
            sequence=10,
        ),
    ]
    bundles = [
        _bundle_revision(
            "CBR-WRONG-ENVIRONMENT",
            scope=scope,
            scope_key=scope_key,
            tenant_id=expected_tenant,
            environment=wrong_environment,
            sequence=30,
        ),
        _bundle_revision(
            "CBR-EXPECTED",
            scope=scope,
            scope_key=scope_key,
            tenant_id=expected_tenant,
            environment=expected_environment,
            sequence=10,
        ),
    ]
    if scope not in {"environment", "global"}:
        profiles.insert(
            0,
            _profile_revision(
                "CPR-WRONG-TENANT",
                scope=scope,
                scope_key=scope_key,
                tenant_id="TEN-B",
                environment=expected_environment,
                sequence=40,
            ),
        )
        bundles.insert(
            0,
            _bundle_revision(
                "CBR-WRONG-TENANT",
                scope=scope,
                scope_key=scope_key,
                tenant_id="TEN-B",
                environment=expected_environment,
                sequence=40,
            ),
        )
    store = _ExactDimensionResolutionStore(profiles, bundles)
    service = VersionedConfigurationService(
        store,
        root=root,
        profile=_minimal_control_plane(precedence),
    )

    profile = service.resolve_profile(
        family="performance", profile_id="isolation", **context
    )
    bundle = service.resolve(bundle_id="isolation-bundle", **context)

    assert profile["revisionId"] == "CPR-EXPECTED"
    assert bundle["bundle"]["revisionId"] == "CBR-EXPECTED"
    assert store.profile_calls[-1]["tenant_id"] == expected_tenant
    assert store.profile_calls[-1]["environment"] == expected_environment
    assert store.bundle_calls[-1]["tenant_id"] == expected_tenant
    assert store.bundle_calls[-1]["environment"] == expected_environment


def test_exact_bundle_revision_lookup_never_falls_through_to_context_resolution(
    root: Path,
) -> None:
    store = _ExactDimensionResolutionStore(
        [],
        [
            _bundle_revision(
                "CBR-OTHER",
                scope="global",
                scope_key="*",
                tenant_id=None,
                environment=None,
                sequence=1,
            )
        ],
    )
    service = VersionedConfigurationService(
        store,
        root=root,
        profile=_minimal_control_plane("global_published"),
    )

    with pytest.raises(KeyError, match="CBR-MISSING"):
        service.resolve(revision_id="CBR-MISSING", bundle_id="isolation-bundle")
    with pytest.raises(KeyError, match="CBR-OTHER"):
        service.resolve(revision_id="CBR-OTHER", bundle_id="different-bundle")

    assert store.bundle_calls == []


class _AtomicPublicationStore:
    def __init__(self) -> None:
        self.profile = _profile_revision(
            "CPR-DRAFT",
            scope="global",
            scope_key="*",
            tenant_id=None,
            environment=None,
            sequence=1,
        )
        object.__setattr__(self.profile, "status", "draft")
        self.bundle = _bundle_revision(
            "CBR-DRAFT",
            scope="global",
            scope_key="*",
            tenant_id=None,
            environment=None,
            sequence=1,
        )
        object.__setattr__(self.bundle, "status", "draft")
        self.calls: list[str] = []

    def get_invalidation_epoch(self) -> int:
        return len(self.calls)

    def get_profile(self, revision_id: str) -> ProfileRevision | None:
        return self.profile if revision_id == self.profile.revision_id else None

    def get_bundle(self, revision_id: str) -> BundleRevision | None:
        return self.bundle if revision_id == self.bundle.revision_id else None

    def publish_profile(self, revision_id: str, **_: Any) -> ProfileRevision:
        self.calls.append("publish_profile")
        object.__setattr__(self.profile, "status", "published")
        return self.profile

    def publish_bundle(self, revision_id: str, **_: Any) -> BundleRevision:
        self.calls.append("publish_bundle")
        object.__setattr__(self.bundle, "status", "published")
        return self.bundle

    def set_profile_status(self, *_: Any, **__: Any) -> None:
        raise AssertionError("profile publication must be one atomic store call")

    def set_bundle_status(self, *_: Any, **__: Any) -> None:
        raise AssertionError("bundle publication must be one atomic store call")

    def supersede_published_profiles(self, *_: Any, **__: Any) -> None:
        raise AssertionError("profile supersession must not be a second service call")

    def supersede_published_bundles(self, *_: Any, **__: Any) -> None:
        raise AssertionError("bundle supersession must not be a second service call")


def test_service_delegates_publication_and_supersession_to_one_store_call(
    root: Path,
) -> None:
    store = _AtomicPublicationStore()
    service = VersionedConfigurationService(
        store,
        root=root,
        profile=_minimal_control_plane("global_published"),
    )
    service.validate_profile = lambda *_: {}  # type: ignore[method-assign]
    service.compile_bundle = lambda *_: {  # type: ignore[method-assign]
        "publishable": True
    }

    assert (
        service.publish_profile("CPR-DRAFT", expected_etag=1, actor_id="TEST")["status"]
        == "published"
    )
    assert (
        service.publish_bundle("CBR-DRAFT", expected_etag=1, actor_id="TEST")["status"]
        == "published"
    )
    assert store.calls == ["publish_profile", "publish_bundle"]


class _ConcurrentEventSnapshotStore:
    def __init__(self) -> None:
        self.items = [{"sequence": 1, "eventHash": "one"}]

    def get_profile(self, revision_id: str) -> object:
        return SimpleNamespace(family="agents")

    def get_bundle(self, revision_id: str) -> object:
        return object()

    def events_with_verification(
        self, aggregate_type: str, aggregate_id: str
    ) -> dict[str, Any]:
        snapshot = copy.deepcopy(self.items)
        self.items.append({"sequence": 2, "eventHash": "two"})
        return {
            "items": snapshot,
            "verification": {
                "valid": True,
                "issues": [],
                "eventCount": len(snapshot),
                "eventHead": snapshot[-1]["eventHash"],
            },
        }

    def events(self, *_: Any, **__: Any) -> None:
        raise AssertionError("event route must not perform a separate item read")

    def verify_events(self, *_: Any, **__: Any) -> None:
        raise AssertionError("event route must not perform a second snapshot read")


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/configuration-registry/profiles/CPR-ONE/events",
        "/api/v1/configuration-registry/bundles/CBR-ONE/events",
    ],
)
def test_event_route_projects_items_and_verification_from_one_snapshot(
    root: Path, tmp_path: Path, path: str
) -> None:
    store = _ConcurrentEventSnapshotStore()
    service = VersionedConfigurationService(
        store,
        root=root,
        profile=_minimal_control_plane("global_published"),
    )
    identities = IdentityService(
        SQLiteIdentityStore(tmp_path / "events-identity.sqlite3")
    )
    app = FastAPI()

    @app.middleware("http")
    async def mark_api_key(request: Request, call_next):
        request.state.api_key_valid = True
        return await call_next(request)

    app.include_router(
        build_configuration_router(
            service,
            identities,
            AuthorizationPolicy(),
            {"id": "test"},
            {"id": "test"},
        )
    )
    response = TestClient(app).get(
        path,
        headers={
            "x-api-key": "test",
            "x-baloot-role": "admin",
            "x-baloot-subject-id": "TEST",
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["items"] == [{"sequence": 1, "eventHash": "one"}]
    assert response.json()["verification"] == {
        "valid": True,
        "issues": [],
        "eventCount": 1,
        "eventHead": "one",
    }
    assert len(store.items) == 2


class _BootstrapIdentityGuard:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.seen: list[DatabaseIdentityContext] = []
        self.bundle_paths: list[str | None] = []
        self.research_scopes: list[tuple[str, str]] = []

    def register_packaged_research_bundle(self, bundle_path: str, environment: str) -> None:
        assert CURRENT_DATABASE_IDENTITY.get().role == "service"
        self.research_scopes.append((bundle_path, environment))

    def bootstrap_packaged_bundle(
        self, *, actor_id: str, bundle_path: str | None = None, **_: Any
    ) -> dict[str, Any]:
        context = CURRENT_DATABASE_IDENTITY.get()
        self.seen.append(context)
        self.bundle_paths.append(bundle_path)
        if context.role != "service" or not context.subject_id.startswith("SVC-"):
            raise PermissionError("anonymous configuration bootstrap denied")
        assert actor_id == context.subject_id
        if self.fail:
            assert tuple(self.research_scopes) == container_module._PACKAGED_RESEARCH_BUNDLES
            raise RuntimeError("bootstrap failed")
        return {"bundle": {"revisionId": "CBR-BOOTSTRAP"}}


def test_configuration_bootstrap_uses_service_identity_and_restores_caller() -> None:
    guard = _BootstrapIdentityGuard()
    caller = DatabaseIdentityContext(subject_id="CALLER", role="admin")
    caller_token = CURRENT_DATABASE_IDENTITY.set(caller)
    try:
        anonymous_token = CURRENT_DATABASE_IDENTITY.set(DatabaseIdentityContext())
        try:
            with pytest.raises(PermissionError, match="anonymous"):
                guard.bootstrap_packaged_bundle(actor_id="ANONYMOUS")
        finally:
            CURRENT_DATABASE_IDENTITY.reset(anonymous_token)

        result = container_module._bootstrap_packaged_configuration(guard)  # type: ignore[arg-type]

        assert result["bundle"]["revisionId"] == "CBR-BOOTSTRAP"
        assert guard.bundle_paths == [
            None,  # The denied anonymous attempt is retained by the guard.
            None,
            container_module._NATIVE_RESEARCH_BUNDLE,
            container_module._INTELLIGENT_RESEARCH_BUNDLE,
        ]
        assert guard.seen[-1].role == "service"
        assert tuple(guard.research_scopes) == container_module._PACKAGED_RESEARCH_BUNDLES
        assert CURRENT_DATABASE_IDENTITY.get() == caller
    finally:
        CURRENT_DATABASE_IDENTITY.reset(caller_token)


def test_configuration_bootstrap_failure_also_restores_caller_identity() -> None:
    guard = _BootstrapIdentityGuard(fail=True)
    caller = DatabaseIdentityContext(subject_id="CALLER", role="admin")
    token = CURRENT_DATABASE_IDENTITY.set(caller)
    try:
        with pytest.raises(RuntimeError, match="bootstrap failed"):
            container_module._bootstrap_packaged_configuration(guard)  # type: ignore[arg-type]
        assert CURRENT_DATABASE_IDENTITY.get() == caller
    finally:
        CURRENT_DATABASE_IDENTITY.reset(token)


def test_build_container_failure_closes_store_and_worker_threads(monkeypatch) -> None:
    worker_threads: list[Any] = []

    class CloseProbe:
        def __init__(self) -> None:
            self.closed = 0

        def close(self) -> None:
            assert all(not thread.is_alive() for thread in worker_threads)
            self.closed += 1

    class PoolProbe:
        def __init__(self) -> None:
            self.closed = 0

        def close(self) -> None:
            assert all(not thread.is_alive() for thread in worker_threads)
            self.closed += 1

    store = CloseProbe()
    pool = PoolProbe()
    pool_store = SimpleNamespace(pool=pool)

    def fail_construction(*, owned_resources: list[Any], **_: Any) -> None:
        container_module._own(owned_resources, store)
        container_module._own(owned_resources, pool_store)
        executor = container_module._own(
            owned_resources,
            ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="config-build-failure"
            ),
        )
        executor.submit(lambda: None).result()
        worker_threads.extend(executor._threads)
        raise RuntimeError("construction failed")

    monkeypatch.setattr(container_module, "_build_container", fail_construction)

    with pytest.raises(RuntimeError, match="construction failed"):
        container_module.build_container()

    assert store.closed == 1
    assert pool.closed == 1
    assert worker_threads
    assert all(not thread.is_alive() for thread in worker_threads)
