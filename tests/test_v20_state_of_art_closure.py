from __future__ import annotations

import base64
import copy
import hashlib
import json
import logging
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from email.message import Message
from io import BytesIO
from pathlib import Path
from threading import Event
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPHandler, HTTPSHandler, OpenerDirector
from urllib.response import addinfourl

import httpx
import pytest
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from hypothesis import given, strategies as st
from security_probe_helpers import security_probe_app

from baloot_platform.config import build_bundle, platform_root
from baloot_platform.configuration import SQLiteConfigurationStore, VersionedConfigurationService
from baloot_platform.live import LiveRoom, LiveVersionConflict, SQLiteLiveStore
from baloot_platform.plugins.base import PluginDescriptor
from baloot_platform.plugins.registry import ExternalPluginManifest, PluginPolicy, PluginRegistry
from baloot_platform.security import (
    OidcCallbackService, OidcProviderConfig, PasskeyChallengeService, PkceTransactionStore,
    SQLiteSecurityStateStore, WebSocketTicketService,
)
from baloot_platform.security.oidc import (
    OIDC_CREDENTIAL_BINDINGS_ENV,
    OIDC_PROVIDER_FAMILY,
    http_oidc_runtime,
    load_oidc_providers,
    validate_oidc_provider_profile,
)
from baloot_platform.service.container import build_container
from baloot_platform.service.routes.configuration import build_configuration_router
from baloot_platform.service.routes.security import build_security_router


def test_v20_multi_scope_configuration_precedence_and_freeze(tmp_path: Path):
    root = platform_root()
    profile = yaml.safe_load((root / "configs/configuration/control-plane.yaml").read_text(encoding="utf-8"))
    store = SQLiteConfigurationStore(tmp_path / "configuration.sqlite3")
    service = VersionedConfigurationService(store, root=root, profile=profile)
    baseline = service.bootstrap_packaged_bundle()
    global_bundle = baseline["bundle"]
    components = dict(global_bundle["componentRevisions"])
    tenant = service.create_bundle(bundle_id=global_bundle["bundleId"], version="20.0.1", mode="full",
        component_revisions=components, created_by="ADMIN", scope="tenant", tenant_id="TEN-1", publish=True)
    room = service.create_bundle(bundle_id=global_bundle["bundleId"], version="20.0.2", mode="full",
        component_revisions=components, created_by="ADMIN", scope="room", scope_key="ROOM-1", tenant_id="TEN-1", publish=True)
    shared = service.create_bundle(bundle_id=global_bundle["bundleId"], version="20.0.3", mode="full",
        component_revisions=components, created_by="ADMIN", scope="shared_game", scope_key="BOARD-1", tenant_id="TEN-1", publish=True)
    assert service.resolve(bundle_id=global_bundle["bundleId"], tenant_id="TEN-1")["bundle"]["revisionId"] == tenant["revisionId"]
    assert service.resolve(bundle_id=global_bundle["bundleId"], tenant_id="TEN-1", room_id="ROOM-1")["bundle"]["revisionId"] == room["revisionId"]
    resolved = service.resolve(bundle_id=global_bundle["bundleId"], tenant_id="TEN-1", room_id="ROOM-1", shared_game_id="BOARD-1")
    assert resolved["bundle"]["revisionId"] == shared["revisionId"]
    frozen = service.freeze(bundle_id=global_bundle["bundleId"], tenant_id="TEN-1", shared_game_id="BOARD-1")
    assert frozen["bundleRevisionId"] == shared["revisionId"] and len(frozen["componentRevisionIds"]) == len(components)
    assert store.get_invalidation_epoch() >= 1


def test_v20_live_store_rejects_stale_writes_and_preserves_events(tmp_path: Path):
    store = SQLiteLiveStore(tmp_path / "live.sqlite3")
    assert store.synchronous == "FULL"
    write_connection = store._write_connection
    room = LiveRoom.create(game_id="G-1", owner_subject_id="U-1")
    room.append_event("room_created", subject_id="U-1")
    store.save(room)
    first = store.get(room.room_id); stale = copy.deepcopy(first)
    assert first is not None and stale is not None
    first.append_event("first", subject_id="U-1"); store.save(first, expected_version=first.version)
    stale.append_event("stale", subject_id="U-2")
    with pytest.raises(LiveVersionConflict): store.save(stale, expected_version=stale.version)
    stream = store.events_since(room.room_id, 0)
    assert [item["eventType"] for item in stream["events"]] == ["room_created", "first"]
    assert store.claim_outbox(limit=10)
    assert store._write_connection is write_connection
    store.close()


def test_v20_live_store_durability_mode_is_explicit_and_validated(tmp_path: Path):
    store = SQLiteLiveStore(tmp_path / "live-normal.sqlite3", synchronous="normal")
    try:
        assert store.synchronous == "NORMAL"
        assert store._write_connection.execute("PRAGMA synchronous").fetchone()[0] == 1
    finally:
        store.close()
    with pytest.raises(ValueError, match="synchronous mode"):
        SQLiteLiveStore(tmp_path / "live-invalid.sqlite3", synchronous="off")


def test_v20_websocket_ticket_is_room_bound_and_one_time(tmp_path: Path):
    state = SQLiteSecurityStateStore(tmp_path / "security.sqlite3")
    service = WebSocketTicketService(b"x" * 48, state, lifetime_seconds=30)
    value = service.issue(subject_id="USR-1", room_id="ROOM-1", tenant_id="TEN-1", now=100)
    claims = service.consume(value["ticket"], room_id="ROOM-1", now=101)
    assert claims.subject_id == "USR-1" and claims.tenant_id == "TEN-1"
    with pytest.raises(ValueError): service.consume(value["ticket"], room_id="ROOM-1", now=102)
    other = service.issue(subject_id="USR-1", room_id="ROOM-1", now=100)
    with pytest.raises(ValueError): service.consume(other["ticket"], room_id="ROOM-2", now=101)


def test_v20_oidc_callback_pkce_nonce_and_claim_validation(tmp_path: Path):
    state = SQLiteSecurityStateStore(tmp_path / "security.sqlite3")
    transactions = PkceTransactionStore(backend=state)
    provider = OidcProviderConfig("demo", "https://issuer.example", "https://issuer.example/auth",
        "https://issuer.example/token", "client-1", "https://app.example/callback",
        allowed_algorithms=("RS256",))
    transaction = transactions.create("demo", return_to="/app")
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"id_token": "signed", "access_token": "access"}))
    client = httpx.Client(transport=transport)
    service = OidcCallbackService({"demo": provider}, transactions, http_client=client,
        claims_verifier=lambda token, config, nonce: {"sub": "external-1", "iss": config.issuer, "aud": config.client_id, "nonce": nonce, "iat": 1, "exp": 9999999999})
    result = service.complete(provider_id="demo", state=transaction.state, code="code")
    assert result["externalSubject"] == "external-1" and result["returnTo"] == "/app"
    with pytest.raises(ValueError): service.complete(provider_id="demo", state=transaction.state, code="code")


def test_sqlite_oidc_sign_in_adopts_existing_ownership(tmp_path):
    from baloot_platform.identity import IdentityService
    from baloot_platform.identity.store import SQLiteIdentityStore
    from baloot_platform.security.state_v20 import complete_oidc_sign_in

    security_path = tmp_path / "security.sqlite3"
    identity_path = tmp_path / "identity.sqlite3"
    legacy = SQLiteSecurityStateStore(security_path)
    identities = IdentityService(SQLiteIdentityStore(identity_path))
    original = identities.create_external(kind="oidc", display_name="Fixture", subject_id="fixture-owner")
    issuer = "https://issuer.example"
    legacy.link_external_identity(
        provider_id="fixture", issuer=issuer, external_subject="subject",
        local_subject_id="fixture-owner", claims={}, linked_at="2026-01-01T00:00:00Z",
    )
    state = SQLiteSecurityStateStore(security_path)
    session = complete_oidc_sign_in(
        state, identities, {"providerId": "fixture", "issuer": issuer, "externalSubject": "subject", "claims": {}},
        display_name="Fixture", user_agent=None,
    )
    assert session["identity"] == original["identity"]
    assert session["session"]["sessionId"] != original["session"]["sessionId"]
    assert identities.resolve(session["session"]["token"])[0].subject_id == "fixture-owner"
    with pytest.raises(ValueError, match="already linked"):
        state.link_external_identity(
            provider_id="fixture", issuer=issuer, external_subject="subject",
            local_subject_id="other-owner", claims={}, linked_at="2026-01-01T00:00:00Z",
        )


def _oidc_row(key: str) -> dict:
    return {
        "issuer": f"https://{key}.example/oidc/",
        "authorization_endpoint": f"https://{key}.example/authorize?prompt=login",
        "token_endpoint": f"https://{key}.example/token",
        "client_id": f"{key}-client",
        "redirect_uri": "http://localhost:8080/callback",
        "allowed_algorithms": ["EdDSA"],
    }


def _oidc_profile(providers: dict) -> dict:
    return {
        "schema_version": 1,
        "profile": {"id": "signin", "version": "1.0.0"},
        "change_reason": "Migrate provider onboarding to the registry",
        "providers": providers,
    }


def _oidc_credential_binding(key: str, row: dict) -> dict:
    return {"provider_id": key, **{
        field: row[field] for field in ("issuer", "client_id", "token_endpoint", "client_secret_env")
    }}


@pytest.fixture
def oidc_configuration(tmp_path, oidc_dns):
    from baloot_platform.storage.request_context import CURRENT_DATABASE_IDENTITY, DatabaseIdentityContext

    root = platform_root()
    config = yaml.safe_load((root / "configs/configuration/control-plane.yaml").read_text(encoding="utf-8"))
    runtime = tmp_path / "data" / "runtime"
    runtime.mkdir(parents=True)
    store = SQLiteConfigurationStore(runtime / "configuration.sqlite3")
    token = CURRENT_DATABASE_IDENTITY.set(DatabaseIdentityContext(configuration_admin=True))
    try:
        yield VersionedConfigurationService(store, root=root, profile=config)
    finally:
        CURRENT_DATABASE_IDENTITY.reset(token)
        store.close()


def test_sqlite_profile_visibility_includes_only_published_rows_for_oidc_runtime(oidc_configuration, monkeypatch):
    from types import SimpleNamespace

    from baloot_platform.storage.request_context import CURRENT_DATABASE_IDENTITY, DatabaseIdentityContext

    monkeypatch.setattr("baloot_platform.configuration.service.time", SimpleNamespace(monotonic=lambda: 1.0))
    published = oidc_configuration.create_profile(
        family=OIDC_PROVIDER_FAMILY, payload=_oidc_profile({}), created_by="operator", publish=True,
    )
    draft_payload = _oidc_profile({})
    draft_payload["profile"]["version"] = "1.0.1"
    draft = oidc_configuration.create_profile(
        family=OIDC_PROVIDER_FAMILY, payload=draft_payload, created_by="operator",
    )
    store = oidc_configuration.store
    published_id, draft_id = published["revisionId"], draft["revisionId"]

    def content_lookup():
        return store.find_profile_by_content(
            family=OIDC_PROVIDER_FAMILY, scope="global", tenant_id=None,
            payload_sha256=published["payloadSha256"],
        )

    assert content_lookup().revision_id == published_id
    assert store.get_profile(draft_id).revision_id == draft_id
    assert store.published_profile_hash(published_id, OIDC_PROVIDER_FAMILY) == published["payloadSha256"]
    assert store.visible_revision_ids("profile", {published_id, draft_id}, "default") == {published_id, draft_id}
    assert store.events("profile", published_id)
    resolution = {"family": OIDC_PROVIDER_FAMILY, "profile_id": "signin", "at_time": "2026-01-01T00:00:00Z"}
    assert oidc_configuration.resolve_profile(**resolution)["revisionId"] == published_id
    for internal in (True, False):
        token = CURRENT_DATABASE_IDENTITY.set(DatabaseIdentityContext(oidc_registry_read=internal))
        try:
            rows = store.list_profiles(family=OIDC_PROVIDER_FAMILY, limit=1)
            assert [row.revision_id for row in rows] == ([published_id] if internal else [])
            assert (store.get_profile(published_id) is not None) is internal
            assert (content_lookup() is not None) is internal
            assert store.published_profile_hash(published_id, OIDC_PROVIDER_FAMILY) == (
                published["payloadSha256"] if internal else None
            )
            assert store.visible_revision_ids("profile", {published_id, draft_id}, "default") == (
                {published_id} if internal else set()
            )
            assert store.get_profile(draft_id) is None
            assert store.events("profile", published_id) == []
            if internal:
                assert oidc_configuration.resolve_profile(**resolution)["revisionId"] == published_id
            else:
                with pytest.raises(KeyError, match="published configuration profile not found"):
                    oidc_configuration.resolve_profile(**resolution)
        finally:
            CURRENT_DATABASE_IDENTITY.reset(token)


def test_v20_oidc_registry_drives_api_and_preserves_audit(
    tmp_path, monkeypatch, caplog, oidc_configuration
):
    monkeypatch.setattr(
        "baloot_platform.configuration.store.utc_now", lambda: "2026-01-01T00:00:00+00:00"
    )
    beta = {
        **_oidc_row("beta"),
        "client_secret_env": "BALOOT_OIDC_CLIENT_SECRET_BETA",
        "trusted_additional_audiences": ["trusted-client"],
    }
    payload = _oidc_profile({"alpha": _oidc_row("alpha"), "beta": beta})
    draft = oidc_configuration.create_profile(
        family=OIDC_PROVIDER_FAMILY, payload=payload, created_by="operator-1"
    )
    revision = oidc_configuration.publish_profile(
        draft["revisionId"], expected_etag=draft["etag"], actor_id="operator-2"
    )
    assert revision["payload"]["change_reason"] == payload["change_reason"]
    assert revision["payload"] == validate_oidc_provider_profile(payload).model_dump(mode="json", exclude_none=True)
    audit = oidc_configuration.store.events_with_verification("profile", revision["revisionId"])
    assert audit["verification"]["valid"]
    assert [
        (event["eventType"], event["actorId"], event["createdAt"])
        for event in audit["items"]
    ] == [
        ("created", "operator-1", "2026-01-01T00:00:00+00:00"),
        ("published", "operator-2", "2026-01-01T00:00:00+00:00"),
    ]
    assert audit["items"][0]["payload"]["payloadSha256"] == revision["payloadSha256"]

    monkeypatch.setenv("BALOOT_OIDC_PROVIDERS_PROFILE", "signin")
    monkeypatch.setenv("BALOOT_OIDC_CLIENT_SECRET_BETA", "synthetic-fixture")
    monkeypatch.setenv(OIDC_CREDENTIAL_BINDINGS_ENV, json.dumps([_oidc_credential_binding("beta", beta)]))
    providers = load_oidc_providers(oidc_configuration)
    assert providers["alpha"].trusted_additional_audiences == ()
    assert providers["beta"].trusted_additional_audiences == ("trusted-client",)
    monkeypatch.setenv("BALOOT_OIDC_ISSUER", "https://legacy.example")
    monkeypatch.setenv("BALOOT_OIDC_PROVIDER_ID", "legacy")
    monkeypatch.setenv("BALOOT_API_KEY", "synthetic-test-key")
    container = build_container(writable_root=tmp_path / "data", database_url="")
    try:
        api = security_probe_app()

        api.include_router(
            build_configuration_router(
                container.configuration,
                container.identity,
                container.authorization_policy,
                container.configuration_profile,
                container.performance_profile,
            )
        )
        api.include_router(
            build_security_router(
                container.identity,
                container.access_tokens,
                container.authorization_policy,
                container.passkeys,
                container.websocket_tickets,
                container.security_state,
            )
        )
        caplog.set_level("INFO", logger="baloot_platform.security.oidc")
        with http_oidc_runtime(container.configuration, container.security_state) as runtime, TestClient(api) as client:
            api.state.oidc = runtime
            oidc = runtime.current()
            assert oidc is not None
            assert oidc.providers["alpha"].client_secret is None
            assert oidc.providers["beta"].client_secret == "synthetic-fixture"
            assert "synthetic-fixture" not in repr(oidc.providers)
            assert oidc.providers["beta"].issuer == "https://beta.example/oidc/"
            assert sum("Ignoring legacy OIDC provider metadata" in record.message for record in caplog.records) == 1
            assert any(revision["revisionId"] in record.message for record in caplog.records)
            prefix = "/api/v1/configuration-registry"
            revision_id = revision["revisionId"]
            profile_path = f"{prefix}/profiles/{revision_id}"
            for path in (
                profile_path,
                f"{profile_path}/events",
                f"{prefix}/profiles:resolve?family=oidc_providers&profileId=signin",
                f"{prefix}/profiles:compare?left={revision_id}&right={revision_id}",
            ):
                headers = {"x-api-key": "synthetic-test-key", "x-baloot-role": "player"}
                assert client.get(path, headers=headers).status_code == 404
                headers["x-baloot-role"] = "admin"
                assert client.get(path, headers=headers).status_code == 200
            assert client.get("/api/v1/security/capabilities", headers=headers).json()["oidcProviders"] == ["alpha", "beta"]
            states = {}
            for key in ("alpha", "beta"):
                begin = client.post("/api/v1/security/oidc:begin", json={"providerId": key})
                assert begin.status_code == 200
                states[key] = begin.json()["state"]
                url = urlsplit(begin.json()["authorizationUrl"])
                assert url.hostname == f"{key}.example"
                params = parse_qs(url.query)
                assert params["client_id"] == [f"{key}-client"]
                assert params["prompt"] == ["login"]
                assert params["code_challenge_method"] == ["S256"]
            unknown = client.post("/api/v1/security/oidc:begin", json={"providerId": "legacy"})
            assert unknown.status_code == 404
            updated_alpha = {**_oidc_row("alpha"), "token_endpoint": "https://alpha.example/new-token",
                             "scopes": ["openid", "fixture:read"]}
            replacement = _oidc_profile({"alpha": updated_alpha})
            replacement["profile"]["version"] = "1.0.1"
            replacement_revision = oidc_configuration.create_profile(
                family=OIDC_PROVIDER_FAMILY, payload=replacement, created_by="operator-1", publish=True,
            )
            assert client.get("/api/v1/security/capabilities", headers=headers).json()["oidcProviders"] == ["alpha"]
            stale = client.post("/api/v1/security/oidc:callback", json={
                "providerId": "alpha", "state": states["alpha"], "code": "fixture-code",
            })
            assert stale.status_code == 400 and "provider changed" in stale.json()["detail"]
            begin = client.post("/api/v1/security/oidc:begin", json={"providerId": "alpha"})
            assert parse_qs(urlsplit(begin.json()["authorizationUrl"]).query)["scope"] == ["openid fixture:read"]
            oidc_configuration.retire_profile(
                replacement_revision["revisionId"], expected_etag=replacement_revision["etag"],
                actor_id="operator-1", reason="Disable the registry",
            )
            assert client.get("/api/v1/security/capabilities", headers=headers).json()["oidcProviders"] == []
    finally:
        container.shutdown()


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_v20_oidc_request_validation_respects_the_application_root(monkeypatch, version):
    from baloot_platform.service import api
    from baloot_platform.service.routes.auth import COOKIE_NAME
    from baloot_platform.service.routes.security import OIDC_BEGIN, OIDC_CALLBACK

    monkeypatch.setenv("BALOOT_ENFORCE_SESSION_CSRF", "true")
    monkeypatch.delenv("BALOOT_API_KEY", raising=False)
    probe = security_probe_app()
    probe.include_router(build_security_router(
        api.IDENTITY, api.ACCESS_TOKENS, api.AUTHORIZATION_POLICY,
        api.PASSKEYS, api.WEBSOCKET_TICKETS, api.SECURITY_STATE,
    ))
    session = api.IDENTITY.create_guest("Request validation fixture")["session"]
    mount = "/fixture-prefix"
    with TestClient(probe, root_path=mount) as client:
        for route, body, handler_status, detail in (
            (OIDC_BEGIN, {"providerId": "fixture", "browserNonce": "a" * 43}, 404, "OIDC provider is not configured"),
            (OIDC_CALLBACK, {"providerId": "fixture", "state": "fixture", "code": "fixture"}, 400,
             "OIDC provider is not configured" if version == "v1"
             else "Unable to verify sign-in. Start a new sign-in and try again."),
        ):
            path = mount + f"/api/{version}/security" + route
            response = client.post(path, content=json.dumps(body), headers={"content-type": "text/plain"})
            assert response.status_code == 415, response.text
            response = client.post(path, json=body)
            assert response.status_code == handler_status, response.text
            assert response.json()["detail"] == detail

            client.cookies.set(COOKIE_NAME, session["token"])
            for headers in ({}, {"x-csrf-token": "incorrect"}):
                response = client.post(path, json=body, headers=headers)
                assert response.status_code == 403, response.text
                assert response.json()["detail"] == "csrf token required"
            response = client.post(path, json=body, headers={"x-csrf-token": session["csrfToken"]})
            assert response.status_code == handler_status, response.text
            assert response.json()["detail"] == detail
            client.cookies.clear()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("client_id", None),
        ("client_id", 123),
        ("client_id", " "),
        ("issuer", "https://beta.example/oidc/?"),
        ("token_endpoint", "http://beta.example/token"),
        ("token_endpoint", "https://beta.example:synthetic-fixture/token"),
        ("authorization_endpoint", "https://synthetic-fixture@localhost/authorize"),
        ("redirect_uri", "http://beta.example/callback"),
        ("client_secret", "synthetic-fixture"),
        ("client_secret_env", "UNRELATED_SECRET"),
        ("jwks_uri", "https://beta.example/keys"),
        ("allowed_algorithms", []),
        ("allowed_algorithms", ["HS256"]),
        ("allowed_algorithms", ["EdDSA", "EdDSA"]),
        ("trusted_additional_audiences", [" "]),
        ("trusted_additional_audiences", ["peer", "peer"]),
        ("trusted_additional_audiences", ["beta-client"]),
    ],
)
def test_v20_oidc_registry_rejects_rows_on_write(oidc_configuration, field, value):
    beta = {**_oidc_row("beta"), field: value}
    with pytest.raises(ValueError, match="OIDC provider 'beta'") as exc:
        oidc_configuration.create_profile(
            family=OIDC_PROVIDER_FAMILY,
            payload=_oidc_profile({"alpha": _oidc_row("alpha"), "beta": beta}),
            created_by="operator-1",
        )
    assert "synthetic-fixture" not in str(exc.value)
    assert oidc_configuration.store.list_profiles(family=OIDC_PROVIDER_FAMILY) == []


def test_v20_oidc_schema_and_writes_agree_on_profile_version(oidc_configuration):
    from jsonschema import Draft202012Validator

    validator = Draft202012Validator(oidc_configuration.profile_schema(OIDC_PROVIDER_FAMILY))
    payload = _oidc_profile({})
    assert validator.is_valid(payload)
    payload["profile"]["version"] = "release"
    assert not validator.is_valid(payload)
    with pytest.raises(ValueError, match=r"OIDC registry profile\.version"):
        oidc_configuration.create_profile(
            family=OIDC_PROVIDER_FAMILY, payload=payload, created_by="operator-1",
        )


def test_v20_oidc_registry_fails_closed_at_startup(tmp_path, monkeypatch, oidc_configuration):
    from types import SimpleNamespace

    from baloot_platform.security import oidc

    monkeypatch.delenv("BALOOT_OIDC_PROVIDERS_PROFILE", raising=False)
    monkeypatch.delenv("BALOOT_OIDC_ISSUER", raising=False)
    assert load_oidc_providers(oidc_configuration) == {}
    monkeypatch.setenv("BALOOT_OIDC_ISSUER", "https://legacy.example")
    with pytest.raises(ValueError, match="migrate legacy OIDC"):
        load_oidc_providers(oidc_configuration)

    alpha = {**_oidc_row("alpha"), "client_secret_env": "BALOOT_OIDC_CLIENT_SECRET_ALPHA"}
    draft = oidc_configuration.create_profile(
        family=OIDC_PROVIDER_FAMILY, payload=_oidc_profile({"alpha": alpha}), created_by="operator-1"
    )
    monkeypatch.setenv("BALOOT_OIDC_PROVIDERS_PROFILE", "signin")
    with pytest.raises(ValueError, match="published OIDC provider profile"):
        load_oidc_providers(oidc_configuration)
    oidc_configuration.publish_profile(
        draft["revisionId"], expected_etag=draft["etag"], actor_id="operator-1"
    )
    class UnapprovedEnvironment(dict):
        def get(self, name, default=None):
            assert name != alpha["client_secret_env"], "read a credential before approving its provider binding"
            return super().get(name, default)

    with monkeypatch.context() as unapproved:
        settings = UnapprovedEnvironment({
            "BALOOT_OIDC_PROVIDERS_PROFILE": "signin",
            alpha["client_secret_env"]: "synthetic-fixture",
        })
        unapproved.setattr(oidc, "os", SimpleNamespace(environ=settings))
        with pytest.raises(ValueError, match="approve its confidential registration"):
            load_oidc_providers(oidc_configuration)
        settings[OIDC_CREDENTIAL_BINDINGS_ENV] = '{"client_secret":"synthetic-fixture"}'
        with pytest.raises(ValueError, match="requires a valid JSON array") as error:
            load_oidc_providers(oidc_configuration)
        assert "synthetic-fixture" not in str(error.value)

    monkeypatch.delenv("BALOOT_OIDC_CLIENT_SECRET_ALPHA", raising=False)
    monkeypatch.setenv(OIDC_CREDENTIAL_BINDINGS_ENV, json.dumps([_oidc_credential_binding("alpha", alpha)]))
    worker = build_container(writable_root=tmp_path / "data", database_url="")
    worker.shutdown()
    with pytest.raises(ValueError, match="OIDC provider 'alpha': missing deployment secret"):
        load_oidc_providers(oidc_configuration)

    omitted = _oidc_profile({"alpha": _oidc_row("alpha")})
    omitted["profile"]["version"] = "1.0.1"
    oidc_configuration.create_profile(family=OIDC_PROVIDER_FAMILY, payload=omitted, created_by="operator-1", publish=True)
    with pytest.raises(ValueError, match="OIDC provider 'alpha': include its approved confidential credential reference"):
        load_oidc_providers(oidc_configuration)


def test_v20_oidc_startup_follows_current_published_revision(monkeypatch, oidc_configuration):
    monkeypatch.setenv("BALOOT_OIDC_PROVIDERS_PROFILE", "signin")
    previous = oidc_configuration.create_profile(
        family=OIDC_PROVIDER_FAMILY, payload=_oidc_profile({"alpha": _oidc_row("alpha")}),
        created_by="operator-1", publish=True,
    )
    assert set(load_oidc_providers(oidc_configuration)) == {"alpha"}
    revised = _oidc_profile({"beta": _oidc_row("beta")})
    revised["profile"]["version"] = "1.0.1"
    current = oidc_configuration.create_profile(
        family=OIDC_PROVIDER_FAMILY, payload=revised, created_by="operator-1",
        supersedes_revision_id=previous["revisionId"], publish=True,
    )
    assert set(load_oidc_providers(oidc_configuration)) == {"beta"}
    oidc_configuration.retire_profile(
        current["revisionId"], expected_etag=current["etag"], actor_id="operator-1",
        reason="Retire current sign-in profile",
    )
    with pytest.raises(ValueError, match="no active published"):
        load_oidc_providers(oidc_configuration)


def test_v20_oidc_registry_refuses_rollout_conditions(monkeypatch, oidc_configuration):
    monkeypatch.setenv("BALOOT_OIDC_PROVIDERS_PROFILE", "signin")
    oidc_configuration.create_profile(
        family=OIDC_PROVIDER_FAMILY, payload=_oidc_profile({"alpha": _oidc_row("alpha")}),
        created_by="operator-1", effective_from="2000-01-01T00:00:00+00:00", publish=True,
    )
    with pytest.raises(ValueError, match="without rollout conditions"):
        load_oidc_providers(oidc_configuration)


@given(st.lists(st.from_regex(r"[a-z][a-z0-9-]{0,10}", fullmatch=True), max_size=4, unique=True))
def test_v20_oidc_registry_preserves_provider_keys(oidc_dns_answers, keys):
    validated = validate_oidc_provider_profile(
        _oidc_profile({key: _oidc_row(key) for key in keys})
    )
    assert list(validated.providers) == keys


@pytest.mark.parametrize("algorithm", ["EdDSA", "RS256"])
def test_v20_oidc_callback_uses_real_signature_and_discovered_keys(monkeypatch, algorithm):
    import jwt

    provider = OidcProviderConfig(
        "demo",
        "https://issuer.example/oidc/",
        "https://issuer.example/authorize",
        "https://issuer.example/token",
        "demo-client",
        "https://app.example/callback",
        allowed_algorithms=(algorithm,),
        client_secret="synthetic-client-fixture",
        trusted_additional_audiences=("trusted-client",),
    )
    timestamp = 1_767_225_600

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(timestamp, tz)

    monkeypatch.setattr(jwt.api_jwt, "datetime", FixedDateTime)
    if algorithm == "EdDSA":
        private_key = Ed25519PrivateKey.from_private_bytes(b"a" * 32)
        other_key = Ed25519PrivateKey.from_private_bytes(b"b" * 32)
        jwk = jwt.algorithms.OKPAlgorithm.to_jwk(private_key.public_key())
    else:
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        jwk = jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key())
    ec_key = ec.derive_private_key(7, ec.SECP256R1())
    keys = [
        {**json.loads(jwk), "kid": "signing"},
        {**json.loads(jwt.algorithms.ECAlgorithm.to_jwk(ec_key.public_key())), "kid": "ec"},
    ]
    discovery_url = "https://issuer.example/oidc/.well-known/openid-configuration"
    jwks_url = "https://keys.example/oidc/public"
    rotation_clock = 0.0
    monkeypatch.setattr("baloot_platform.security.oidc.monotonic", lambda: rotation_clock)
    discovery_reads = []
    jwks_reads = []
    metadata = {"issuer": provider.issuer, "jwks_uri": jwks_url}
    token = ""
    keys_status = 200

    def exchange(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            if str(request.url) == discovery_url:
                discovery_reads.append(str(request.url))
                return httpx.Response(200, json=metadata)
            jwks_reads.append(str(request.url))
            assert str(request.url) == metadata["jwks_uri"]
            if keys_status != 200:
                return httpx.Response(keys_status, headers={"Location": "https://other.example/keys"})
            return httpx.Response(200, json={"keys": keys})
        assert str(request.url) == provider.token_endpoint
        params = parse_qs(request.content.decode())
        assert params["client_id"] == [provider.client_id]
        assert params["client_secret"] == ["synthetic-client-fixture"]
        return httpx.Response(200, json={"id_token": token})

    transactions = PkceTransactionStore()
    with httpx.Client(transport=httpx.MockTransport(exchange)) as client:
        service = OidcCallbackService({"demo": provider}, transactions, http_client=client)

        def complete(*, key=private_key, alg=algorithm, kid="signing", **overrides):
            nonlocal token
            transaction = transactions.create("demo")
            claims = {
                "iss": provider.issuer,
                "aud": provider.client_id,
                "sub": "external-1",
                "nonce": transaction.nonce,
                "iat": timestamp - 1,
                "exp": timestamp + 60,
                **overrides,
            }
            token = jwt.encode(claims, key, algorithm=alg, headers={"kid": kid} if kid is not None else {})
            return service.complete(provider_id="demo", state=transaction.state, code="code")

        with pytest.raises(ValueError, match="signing algorithm is not allowed"):
            complete(key=ec_key, alg="ES256", kid="ec")
        with pytest.raises(ValueError, match="signing algorithm is not allowed"):
            complete(key=None, alg="none")
        with pytest.raises(ValueError, match="signing key ID is missing"):
            complete(kid=None)
        assert discovery_reads == jwks_reads == []
        metadata["issuer"] = provider.issuer.rstrip("/")
        with pytest.raises(ValueError, match="discovery issuer mismatch"):
            complete()
        assert discovery_reads == [discovery_url]
        metadata["issuer"] = provider.issuer
        metadata["jwks_uri"] = "http://keys.example/oidc/public"
        with pytest.raises(ValueError, match="absolute HTTPS URL"):
            complete()
        metadata["jwks_uri"] = jwks_url
        assert jwks_reads == []
        discovery_reads.clear()
        keys_status = 302
        with pytest.raises(ValueError, match="OIDC ID token validation failed"):
            complete()
        assert jwks_reads == [jwks_url]
        jwks_reads.clear()
        keys_status = 200
        saved_keys = keys[:]
        keys[:] = [{"kty": "RSA", "alg": ["fixture"]}]
        with pytest.raises(TypeError, match="unhashable type"):
            jwt.PyJWKSet.from_dict({"keys": keys})
        with pytest.raises(ValueError, match="OIDC ID token validation failed"):
            complete()
        keys[:] = saved_keys
        jwks_reads.clear()
        assert complete()["externalSubject"] == "external-1"
        assert complete(azp=provider.client_id)["externalSubject"] == "external-1"
        trusted_audiences = [provider.client_id, "trusted-client"]
        assert complete(aud=trusted_audiences, azp=provider.client_id)["externalSubject"] == "external-1"
        with pytest.raises(ValueError, match="untrusted audience"):
            complete(aud=[provider.client_id, "other-client"], azp=provider.client_id)
        with pytest.raises(ValueError, match="authorized party mismatch"):
            complete(aud=trusted_audiences)
        with pytest.raises(ValueError, match="authorized party mismatch"):
            complete(aud=trusted_audiences, azp="trusted-client")
        with pytest.raises(ValueError, match="authorized party mismatch"):
            complete(azp="other-client")
        with pytest.raises(ValueError, match="authorized party mismatch"):
            complete(azp=None)
        assert complete(iat=timestamp + provider.clock_skew_seconds)["issuer"] == provider.issuer
        assert discovery_reads == [discovery_url]
        assert jwks_reads == [jwks_url]
        for overrides in (
            {"kid": "unknown"},
            {"iss": provider.issuer.rstrip("/")},
            {"aud": "different-client"},
            {"exp": timestamp - provider.clock_skew_seconds - 1},
            {"iat": timestamp + provider.clock_skew_seconds + 1},
            {"key": other_key},
        ):
            with pytest.raises(ValueError, match="OIDC ID token validation failed"):
                complete(**overrides)
        assert discovery_reads == [discovery_url]
        assert jwks_reads == [jwks_url]
        keys_status = 503
        from jwt.exceptions import PyJWKClientConnectionError

        from baloot_platform.security.oidc_transport import oidc_io_budget

        with oidc_io_budget(provider.http_timeout_seconds), pytest.raises(PyJWKClientConnectionError):
            service._jwks_client(provider).get_jwk_set(refresh=True)
        assert complete()["externalSubject"] == "external-1"
        assert jwks_reads == [jwks_url, jwks_url]
        keys_status = 200
        metadata["jwks_uri"] = "https://keys.example/oidc/rotated"
        rotation_clock += provider.discovery_cache_seconds
        assert complete()["externalSubject"] == "external-1"
        assert discovery_reads == [discovery_url, discovery_url]
        assert jwks_reads[-1] == metadata["jwks_uri"]


def test_v20_oidc_jwks_transport_rejects_redirect(monkeypatch):
    import jwt

    requests = []
    jwks_url = "https://keys.example/oidc/public"

    def redirect(_handler, request):
        requests.append(request.full_url)
        headers = Message()
        headers["Location"] = "http://keys.example/other"
        response = addinfourl(BytesIO(), headers, request.full_url, 302)
        response.msg = "Found"
        return response

    def unexpected_plain_http(_handler, request):
        pytest.fail(f"JWKS client followed the redirect to {request.full_url}")

    monkeypatch.setattr(HTTPSHandler, "https_open", redirect)
    monkeypatch.setattr(HTTPHandler, "http_open", unexpected_plain_http)
    with pytest.raises(jwt.exceptions.PyJWKClientConnectionError):
        jwt.PyJWKClient(jwks_url).get_signing_key("signing")
    assert requests == [jwks_url]


def test_v20_passkey_state_is_durable_and_replay_safe(tmp_path: Path):
    state = SQLiteSecurityStateStore(tmp_path / "security.sqlite3")
    passkeys = PasskeyChallengeService(rp_id="localhost", origin="https://localhost", backend=state)
    begin = passkeys.begin(subject_id="USR-1", purpose="register")
    item = passkeys.register_verified(challenge=begin["challenge"], subject_id="USR-1", credential_id="cred-1", public_key_cose=b"key")
    assert item.credential_id == "cred-1" and passkeys.list_credentials("USR-1")[0]["credentialId"] == "cred-1"
    with pytest.raises(ValueError): passkeys.register_verified(challenge=begin["challenge"], subject_id="USR-1", credential_id="cred-2", public_key_cose=b"key")


def test_v20_external_plugin_manifest_verifies_hash_and_signature(tmp_path: Path):
    artifact = tmp_path / "plugin.bin"; artifact.write_bytes(b"plugin-v20")
    descriptor = PluginDescriptor("external-demo", "analysis", "1.0.0", "demo", api_version="1",
        host_api_range=">=1,<2", profile_schema_range=">=1,<2", isolation="process",
        artifact_sha256=hashlib.sha256(artifact.read_bytes()).hexdigest(), signed=True, trust_class="external")
    key = Ed25519PrivateKey.generate(); public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    policy = PluginPolicy.from_profile({
        "host_api_version": "1", "profile_schema_version": "1",
        "allowed_isolation": ["process", "wasm_component"],
        "allowed_permissions": ["none"], "require_signed_external": True,
        "require_content_addressed_external": True,
        "maximum_timeout_seconds": 30, "maximum_response_bytes": 1048576,
        "maximum_memory_mb": 512, "maximum_cpu_seconds": 10,
        "maximum_stderr_bytes": 65536,
        "trusted_signers": {
            "reviewer": base64.b64encode(public).decode()
        },
    })
    unsigned = {"descriptor": descriptor.to_dict(), "artifact": artifact.name, "command": [str(artifact)], "signerId": "reviewer"}
    temp = tmp_path / "temp.json"; temp.write_text(json.dumps(unsigned), encoding="utf-8")
    parsed = ExternalPluginManifest.load(temp); signature = base64.b64encode(key.sign(parsed.signed_payload())).decode()
    unsigned["signature"] = signature; manifest = tmp_path / "baloot-plugin.json"; manifest.write_text(json.dumps(unsigned), encoding="utf-8")
    registry = PluginRegistry(policy=policy); assert registry.register_manifest(manifest) == "external-demo"
    assert registry.list()[0]["external"] is True
    artifact.write_bytes(b"tampered")
    with pytest.raises(PermissionError): PluginRegistry(policy=policy).register_manifest(manifest)


def test_v20_native_apply_undo_restores_exact_state():
    if os.name == "nt":
        pytest.skip("ELF native parity is verified by the WSL release gate on Windows hosts")
    from baloot_platform.native import NativeAccelerator
    root = platform_root()
    bundle = build_bundle(root)
    episode = __import__('baloot_platform.core.episode_io', fromlist=['load_episode_spec']).load_episode_spec(
        root / 'examples/v7-outcome-flip-source.json', bundle.rules
    )
    state = episode.state_before_pause.clone()
    native = NativeAccelerator(bundle.rules, root / 'build/native-release/libbaloot_native.so')
    legal = native.legal_moves(state)
    assert legal
    proof = native.apply_undo_roundtrip(state, legal[0])
    assert proof['restored'] is True and proof['beforeHash'] == proof['afterHash']


def test_v20_security_contract_removes_query_bearer_and_forces_rls():
    root = platform_root()
    live_route = (root / 'src/baloot_platform/service/routes/live.py').read_text(encoding='utf-8')
    assert 'ticket = websocket.query_params.get("ticket")' in live_route
    assert 'or websocket.query_params.get("access_token")' in live_route
    assert 'access_token = websocket.query_params.get' not in live_route
    migration = (root / 'migrations/012_v20_security_configuration_live.sql').read_text(encoding='utf-8').upper()
    assert 'FORCE ROW LEVEL SECURITY' in migration
    context = (root / 'src/baloot_platform/storage/request_context.py').read_text(encoding='utf-8')
    for setting in ('app.tenant_id', 'app.subject_id', 'app.role'):
        assert setting in context


@pytest.mark.parametrize(
    ("field", "answers"),
    [
        ("issuer", ("fd00::1",)),
        ("token_endpoint", ("127.0.0.1",)),
        ("token_endpoint", ("2606:4700::1", "fe80::1")),
        ("issuer", ("::ffff:127.0.0.1",)),
        ("issuer", ()),
    ],
)
def test_oidc_registry_requires_public_addresses_on_write(oidc_configuration, oidc_dns, field, answers):
    oidc_dns["restricted.example"] = answers
    row = {**_oidc_row("alpha"), field: "https://restricted.example"}
    with pytest.raises(ValueError, match=rf"OIDC provider 'alpha' {field}: host must resolve to public IP addresses"):
        oidc_configuration.create_profile(
            family=OIDC_PROVIDER_FAMILY, payload=_oidc_profile({"alpha": row}),
            created_by="operator", publish=True,
        )
    assert oidc_configuration.store.list_profiles(family=OIDC_PROVIDER_FAMILY) == []

def test_oidc_provider_dns_is_not_an_api_startup_dependency(monkeypatch, oidc_configuration):
    from baloot_platform.security import oidc_transport
    from baloot_platform.service import api

    monkeypatch.setenv("BALOOT_OIDC_PROVIDERS_PROFILE", "signin")
    oidc_configuration.create_profile(
        family=OIDC_PROVIDER_FAMILY, payload=_oidc_profile({"alpha": _oidc_row("alpha")}),
        created_by="operator", publish=True,
    )
    monkeypatch.setattr(api, "CONFIGURATION", oidc_configuration)
    monkeypatch.setattr(api, "_recover_local_foundry_work", lambda: None)
    lookups = []

    def offline(host, *_args, **_kwargs):
        lookups.append(host)
        raise OSError("fixture resolver unavailable")

    monkeypatch.setattr(oidc_transport, "getaddrinfo", offline)
    with TestClient(api.app, base_url="https://app.example", raise_server_exceptions=False) as client:
        assert client.get("/readyz").status_code == 200
        started = client.post("/api/v1/security/oidc:begin", json={"providerId": "alpha"})
        assert started.status_code == 200 and lookups == []
        callback = client.post("/api/v1/security/oidc:callback", json={
            "providerId": "alpha", "state": started.json()["state"], "code": "fixture-code",
        })
        assert callback.status_code == 500 and lookups == ["alpha.example"]
        assert client.get("/readyz").status_code == 200


@pytest.mark.parametrize(("failure", "status", "event", "error_type"), [
    ("status", 502, "oidc.exchange_failed", "HTTPStatusError"),
    ("transport", 502, "oidc.exchange_failed", "ReadTimeout"),
    ("signing", 400, "oidc.signing_keys_failed", "OidcSigningKeyError"),
    ("claims", 400, None, None),
])
def test_oidc_restart_reply_keeps_state_consumed(caplog, capture_service_events, failure, status, event, error_type):
    import json
    import logging

    from fastapi import HTTPException, Request

    from baloot_platform.observability import EVENT_LOGGER
    from baloot_platform.security.oidc import OidcSigningKeyError
    from baloot_platform.service.routes.security import _verify_oidc_callback

    provider = OidcProviderConfig(
        "demo", "https://issuer.example", "https://issuer.example/auth", "https://issuer.example/token",
        "fixture-client", "https://app.example/callback", allowed_algorithms=("EdDSA",),
    )
    marker = "fixture-provider-only-detail"
    store = PkceTransactionStore()
    first = store.create("demo")
    fresh = store.create("demo")
    requests = []

    def exchange(request):
        code = parse_qs(request.read().decode())["code"][0]
        requests.append(code)
        if code == "first":
            if failure == "status":
                return httpx.Response(503, text=marker)
            if failure == "transport":
                raise httpx.ReadTimeout(marker, request=request)
        return httpx.Response(200, json={"id_token": code})

    def verify(token, config, nonce):
        if token == "first":
            if failure == "signing":
                raise OidcSigningKeyError(marker)
            raise ValueError(marker)
        return {"sub": "fixture", "nonce": nonce, "iss": config.issuer, "aud": config.client_id}

    request = Request({"type": "http", "state": {"request_id": "fixture-request"}})
    with httpx.Client(transport=httpx.MockTransport(exchange)) as http:
        service = OidcCallbackService({"demo": provider}, store, http_client=http, claims_verifier=verify)

        def callback(state, code):
            return _verify_oidc_callback(
                lambda: service.complete(provider_id="demo", state=state, code=code), request, restart_reply=True,
            )

        with capture_service_events(), caplog.at_level(logging.INFO, logger=EVENT_LOGGER.name):
            with pytest.raises(HTTPException) as reply:
                callback(first.state, "first")
        records = [record for record in caplog.records if record.name == EVENT_LOGGER.name]
        expected = [] if event is None else [{"event": event, "request_id": "fixture-request", "error_type": error_type}]
        assert [json.loads(record.getMessage()) for record in records] == expected
        assert all(record.exc_info is None and record.stack_info is None for record in records)
        assert reply.value.status_code == status and marker not in reply.value.detail
        assert "Start a new sign-in" in reply.value.detail
        with pytest.raises(HTTPException) as replay:
            callback(first.state, "first")
        assert replay.value.status_code == 400 and requests == ["first"]
        assert callback(fresh.state, "fresh")["externalSubject"] == "fixture"


def test_oidc_cold_callbacks_keep_independent_discovery_deadlines(monkeypatch):
    import jwt

    from baloot_platform.security import oidc_transport
    from baloot_platform.security.oidc import OidcSigningKeyError

    provider = OidcProviderConfig(
        "demo", "https://issuer.example", "https://issuer.example/auth",
        "https://issuer.example/token", "fixture-client", "https://app.example/callback",
        allowed_algorithms=("EdDSA",), http_timeout_seconds=5,
    )
    clock = 10.0
    monkeypatch.setattr(oidc_transport, "monotonic", lambda: clock)
    first_entered, second_entered, release_first, release_second = (Event() for _ in range(4))
    discovery_budgets = []
    key = Ed25519PrivateKey.generate()
    jwk = {**json.loads(jwt.algorithms.OKPAlgorithm.to_jwk(key.public_key())), "kid": "fixture"}
    transactions = PkceTransactionStore()
    states = {code: transactions.create("demo") for code in ("spent", "healthy", "cached")}
    jwt_now = 1_800_000_000

    class FixtureTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(jwt_now, tz)

    monkeypatch.setattr(jwt.api_jwt, "datetime", FixtureTime)

    def provider_request(request):
        nonlocal clock
        if request.method == "POST":
            code = parse_qs(request.read().decode())["code"][0]
            if code == "spent":
                clock += 4
            claims = {
                "nonce": states[code].nonce, "iss": provider.issuer, "aud": provider.client_id,
                "sub": "fixture", "iat": jwt_now, "exp": jwt_now + 60,
            }
            token = jwt.encode(claims, key, algorithm="EdDSA", headers={"kid": "fixture"})
            return httpx.Response(200, json={"id_token": token})
        if request.url.host == "keys.example":
            return httpx.Response(200, json={"keys": [jwk]})
        discovery_budgets.append(request.extensions["timeout"]["read"])
        if len(discovery_budgets) == 1:
            first_entered.set()
            assert release_first.wait(5)
        else:
            second_entered.set()
            assert release_second.wait(5)
        return httpx.Response(200, json={"issuer": provider.issuer, "jwks_uri": "https://keys.example/keys"})

    with httpx.Client(transport=httpx.MockTransport(provider_request)) as http, ThreadPoolExecutor(max_workers=2) as callers:
        service = OidcCallbackService({"demo": provider}, transactions, http_client=http)

        def finish(code):
            return service.complete(provider_id="demo", state=states[code].state, code=code)

        spent = callers.submit(finish, "spent")
        try:
            assert first_entered.wait(3)
            healthy = callers.submit(finish, "healthy")
            assert second_entered.wait(3)
            clock = 16.0
            release_first.set()
            with pytest.raises(OidcSigningKeyError, match="discovery deadline expired"):
                spent.result(timeout=2)
        finally:
            release_first.set()
            release_second.set()
        assert healthy.result(timeout=3)["externalSubject"] == "fixture"
        assert finish("cached")["externalSubject"] == "fixture"
        assert discovery_budgets == [1, 5]


@pytest.mark.parametrize("rotate", [False, True])
def test_oidc_late_discovery_keeps_newer_cached_document(rotate):
    from baloot_platform.security.oidc_transport import oidc_io_budget

    provider = OidcProviderConfig(
        "demo", "https://issuer.example", "https://issuer.example/auth",
        "https://issuer.example/token", "fixture-client", "https://app.example/callback",
        allowed_algorithms=("EdDSA",),
    )
    original = "https://keys.example/first"
    second = "https://keys.example/rotated" if rotate else original
    entered, release = Event(), Event()
    calls = []

    def discover(_request):
        calls.append(1)
        if len(calls) == 1:
            entered.set()
            assert release.wait(5)
            return httpx.Response(200, json={"issuer": provider.issuer, "jwks_uri": original})
        return httpx.Response(200, json={"issuer": provider.issuer, "jwks_uri": second})

    with httpx.Client(transport=httpx.MockTransport(discover)) as http, ThreadPoolExecutor(max_workers=2) as callers:
        service = OidcCallbackService({"demo": provider}, PkceTransactionStore(), http_client=http)

        def lookup():
            with oidc_io_budget(provider.http_timeout_seconds):
                return service._jwks_client(provider)

        late = callers.submit(lookup)
        try:
            assert entered.wait(3)
            fresh = callers.submit(lookup).result(timeout=3)
            assert fresh.uri == second
        finally:
            release.set()
        previous = late.result(timeout=3)
        assert (previous is fresh) == (not rotate)
        assert lookup() is fresh
        assert len(calls) == 2


@pytest.mark.parametrize(
    ("provider_status", "provider_body", "status"),
    [
        pytest.param(401, b'{"error":"fixture-provider-detail"}', 502, id="rejected-exchange"),
        pytest.param(None, b"", 502, id="transport-timeout"),
        pytest.param(200, b"fixture-provider-detail", 400, id="malformed-json"),
        pytest.param(200, b"null", 400, id="non-object-json"),
        pytest.param(200, b'{"id_token":42}', 400, id="non-string-token"),
    ],
)
def test_oidc_callback_failure_requires_new_sign_in(
    tmp_path, monkeypatch, caplog, capture_service_events, provider_status, provider_body, status,
):
    from baloot_platform.identity import IdentityService
    from baloot_platform.identity.store import SQLiteIdentityStore
    from baloot_platform.observability import EVENT_LOGGER

    monkeypatch.setattr("baloot_platform.security.oidc.time", SimpleNamespace(time=lambda: 1_800_000_000))
    state = SQLiteSecurityStateStore(tmp_path / "security.sqlite3")
    identities = IdentityService(SQLiteIdentityStore(tmp_path / "identity.sqlite3"))
    provider = OidcProviderConfig(
        "demo", "https://issuer.example", "https://issuer.example/auth",
        "https://issuer.example/token", "fixture-client", "https://app.example/callback",
        allowed_algorithms=("RS256",),
    )
    exchanges = 0

    def exchange(request):
        nonlocal exchanges
        assert request.url == httpx.URL(provider.token_endpoint)
        exchanges += 1
        if exchanges > 1:
            return httpx.Response(200, json={"id_token": "fixture-token"})
        if provider_status is None:
            raise httpx.ReadTimeout("fixture-provider-detail", request=request)
        return httpx.Response(provider_status, content=provider_body)

    app = security_probe_app()
    tokens = SignedAccessTokenService(b"a" * 32)
    app.include_router(build_security_router(identities, tokens, None, None, None, state))
    origin = "https://app.example"
    with httpx.Client(transport=httpx.MockTransport(exchange)) as provider_http, TestClient(app, base_url=origin) as client:
        service = OidcCallbackService(
            {provider.provider_id: provider}, PkceTransactionStore(backend=state), http_client=provider_http,
            claims_verifier=lambda _token, config, nonce: {
                "sub": "fixture-subject", "iss": config.issuer, "aud": config.client_id, "nonce": nonce,
            },
        )
        app.state.oidc = SimpleNamespace(current=lambda: service)

        def begin():
            known_cookie = client.cookies.get("__Host-baloot_oidc")
            response = client.post(
                "/api/v2/security/oidc:begin", json={"providerId": provider.provider_id, "browserNonce": "a" * 43},
            )
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
            if known_cookie is None:
                cookie = response.headers["set-cookie"]
                assert cookie.startswith("__Host-baloot_oidc=enc:v1:")
                assert all(flag in cookie for flag in ("HttpOnly", "Secure", "Path=/", "SameSite=lax"))
            else:
                assert "set-cookie" not in response.headers
                assert client.cookies.get("__Host-baloot_oidc") == known_cookie
            return {"providerId": provider.provider_id, "state": response.json()["state"], "code": "fixture-code"}

        callback = "/api/v2/security/oidc:callback"
        verification_failed = {"detail": "Unable to verify sign-in. Start a new sign-in and try again."}
        upstream_failed = {"detail": "Sign-in is temporarily unavailable. Start a new sign-in and try again."}
        original = begin()
        with TestClient(app, base_url=origin) as other_browser:
            rejected = other_browser.post(callback, json=original)
            assert rejected.status_code == 400 and rejected.json() == verification_failed
            assert other_browser.post(
                "/api/v2/security/oidc:begin", json={"providerId": provider.provider_id, "browserNonce": "b" * 43},
            ).status_code == 200
            rejected = other_browser.post(callback, json=original)
            assert rejected.status_code == 400 and rejected.json() == verification_failed
            assert exchanges == 0
        with capture_service_events(), caplog.at_level(logging.INFO):
            first_record = len(caplog.records)
            response = client.post(callback, json=original)
        records = caplog.records[first_record:]
        failures = [record for record in records
                    if record.name == EVENT_LOGGER.name and json.loads(record.getMessage())["event"] == "oidc.exchange_failed"]
        if status == 502:
            failure, = failures
            assert json.loads(failure.getMessage()) == {
                "event": "oidc.exchange_failed", "request_id": response.headers["x-request-id"],
                "error_type": "ReadTimeout" if provider_status is None else "HTTPStatusError",
            }
            assert failure.exc_info is None and failure.stack_info is None
        else:
            assert failures == []
        assert all("fixture-provider-detail" not in record.getMessage() for record in records)
        assert response.status_code == status
        assert response.json() == (upstream_failed if status == 502 else verification_failed)
        assert "set-cookie" not in response.headers
        rejected = client.post(callback, json=original)
        assert rejected.status_code == 400 and rejected.json() == verification_failed
        assert exchanges == 1
        assert state.get_external_identity(provider.provider_id, provider.issuer, "fixture-subject") is None

        fresh = begin()
        assert fresh["state"] != original["state"]
        completed = client.post(callback, json=fresh)
        assert completed.status_code == 200 and exchanges == 2
        assert completed.json()["session"]["token"]


def test_oidc_browser_keeps_one_proof_for_overlapping_first_sign_ins(tmp_path, monkeypatch):
    from baloot_platform.identity import IdentityService
    from baloot_platform.identity.store import SQLiteIdentityStore
    from baloot_platform.security import AesGcmPayloadCipher

    identities = IdentityService(SQLiteIdentityStore(tmp_path / "identity.sqlite3"))
    store = SQLiteSecurityStateStore(tmp_path / "security.sqlite3")
    transactions = PkceTransactionStore(backend=store)
    provider = OidcProviderConfig(
        "demo", "https://issuer.example", "https://issuer.example/auth",
        "https://issuer.example/token", "fixture-client", "https://app.example/callback",
        allowed_algorithms=("EdDSA",),
    )
    starts = Barrier(2)
    create_proof = transactions.browser_proof

    def overlapping(*args, **kwargs):
        starts.wait(timeout=5)
        return create_proof(*args, **kwargs)

    monkeypatch.setattr(transactions, "browser_proof", overlapping)
    app = security_probe_app()
    app.include_router(build_security_router(identities, SignedAccessTokenService(b"a" * 32), None, None, None, store))
    calls = 0

    def exchange(_request):
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"id_token": "fixture-token"})

    with httpx.Client(transport=httpx.MockTransport(exchange)) as outbound, TestClient(
        app, base_url="https://app.example",
    ) as browser, ThreadPoolExecutor(max_workers=2) as requests:
        app.state.oidc = SimpleNamespace(current=lambda: OidcCallbackService(
            {"demo": provider}, transactions, http_client=outbound,
            claims_verifier=lambda _token, config, nonce: {
                "sub": "fixture-subject", "iss": config.issuer, "aud": config.client_id, "nonce": nonce,
            },
        ))
        begun = list(requests.map(lambda _: browser.post(
            "/api/v2/security/oidc:begin", json={"providerId": "demo", "browserNonce": "a" * 43},
            headers={"cookie": "__Host-baloot_oidc=" + "a" * 64},
        ), range(2)))
        assert all(result.status_code == 200 for result in begun)
        first, second = [result.json()["state"] for result in begun]
        assert first != second
        cookie_name = "__Host-baloot_oidc"
        assert [*browser.cookies] == [cookie_name]
        proof = browser.cookies[cookie_name]
        assert proof.startswith("enc:v1:")
        assert begun[0].headers["set-cookie"] == begun[1].headers["set-cookie"]
        callback = "/api/v2/security/oidc:callback"
        first_body = {"providerId": "demo", "state": first, "code": "fixture-code"}
        parsed = []
        decrypt = AesGcmPayloadCipher.decrypt_json

        def capture_envelope(cipher, value, **kwargs):
            parsed.append(value)
            return decrypt(cipher, value, **kwargs)

        with monkeypatch.context() as envelope:
            envelope.setattr(AesGcmPayloadCipher, "decrypt_json", capture_envelope)
            for malformed in ("invalid", "enc:v1:" + "A" * 506, "enc:v1:W10"):
                refused = browser.post(callback, json=first_body, headers={"cookie": f"{cookie_name}={malformed}"})
                assert refused.status_code == 400
                assert refused.json() == {"detail": "Unable to verify sign-in. Start a new sign-in and try again."}
        assert parsed == ["enc:v1:W10"]
        assert calls == 0
        assert browser.post(callback, json=first_body).status_code == 200
        assert browser.post(callback, json={**first_body, "state": second}).status_code == 200
        def unexpected_proof(*_args, **_kwargs):
            pytest.fail("A bound browser or a legacy request must not need nonce coordination")

        monkeypatch.setattr(transactions, "browser_proof", unexpected_proof)
        pending = browser.post("/api/v2/security/oidc:begin", json={"providerId": "demo", "browserNonce": "a" * 43})
        again = browser.post("/api/v2/security/oidc:begin", json={"providerId": "demo", "browserNonce": "b" * 43})
        assert all(response.status_code == 200 and "set-cookie" not in response.headers for response in (pending, again))
        assert browser.cookies[cookie_name] == proof
        assert calls == 2
        downgrade = browser.post("/api/v1/security/oidc:callback", json={**first_body, "state": pending.json()["state"]})
        assert downgrade.status_code == 400 and downgrade.json() == {"detail": "unknown or reused OIDC state"}
        for started in (pending, again):
            assert browser.post(callback, json={**first_body, "state": started.json()["state"]}).status_code == 200
        with TestClient(app, base_url="https://app.example") as legacy:
            starts = list(requests.map(lambda _: legacy.post(
                "/api/v1/security/oidc:begin", json={"providerId": "demo", "returnTo": "/app"},
            ), range(2)))
            assert not legacy.cookies
            for started in starts:
                assert started.status_code == 200 and "set-cookie" not in started.headers
                body = {**first_body, "state": started.json()["state"]}
                assert browser.post(callback, json=body).status_code == 400
                finished = legacy.post("/api/v1/security/oidc:callback", json=body)
                assert finished.status_code == 200 and finished.json()["returnTo"] == "/app"
                assert "set-cookie" not in finished.headers and not legacy.cookies


def test_sqlite_oidc_begin_prunes_expired_proofs_without_touching_live_callbacks(tmp_path):
    import sqlite3
    from contextlib import closing

    path = tmp_path / "security.sqlite3"
    store = SQLiteSecurityStateStore(path)
    transactions = PkceTransactionStore(backend=store)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executemany(
            "INSERT INTO security_oidc_transactions_v20(state, payload_json, expires_at) VALUES (?, '{}', 20)",
            [(f"browser.expired-{idx}",) for idx in range(66)],
        )
    live = transactions.create("demo", browser_binding="fixture-binding", now=19)
    store.oidc_browser_proof("browser.live", "fixture-sealed-proof", 19, 40)
    transactions.create("demo", browser_binding="fixture-binding", now=20)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT count(*) FROM security_oidc_transactions_v20 WHERE expires_at <= 20").fetchone() == (2,)
    transactions.create("demo", browser_binding="fixture-binding", now=21)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT count(*) FROM security_oidc_transactions_v20 WHERE expires_at <= 20").fetchone() == (0,)
    assert store.oidc_browser_proof("browser.live", "other-proof", 21, 40) == "fixture-sealed-proof"
    assert transactions.consume(live.state, now=21, browser_binding="fixture-binding") == live


def test_sqlite_oidc_maintenance_prunes_idle_proofs(tmp_path, monkeypatch):
    import asyncio
    import sqlite3
    from contextlib import closing

    from baloot_platform.security import oidc, state_v20
    from baloot_platform.security.oidc import oidc_expiry_maintenance

    path = tmp_path / "security.sqlite3"
    store = SQLiteSecurityStateStore(path)
    store.oidc_browser_proof("browser.expired", "fixture-sealed-proof", 10, 20)
    store.oidc_browser_proof("browser.live", "fixture-live-proof", 10, 21)
    clock = 19
    sweeps = []
    monkeypatch.setattr(state_v20, "time", lambda: clock)
    monkeypatch.setattr(oidc, "_EXPIRY_SWEEP_SECONDS", 0)

    async def run_idle_maintenance():
        swept = asyncio.Event()
        loop = asyncio.get_running_loop()
        prune = store.prune_expired_oidc

        def observe():
            nonlocal clock
            prune()
            with closing(sqlite3.connect(path)) as conn:
                sweeps.append(conn.execute("SELECT state FROM security_oidc_transactions_v20 ORDER BY state").fetchall())
            clock = 20
            if len(sweeps) == 2:
                loop.call_soon_threadsafe(swept.set)

        monkeypatch.setattr(store, "prune_expired_oidc", observe)
        async with oidc_expiry_maintenance(store):
            await asyncio.wait_for(swept.wait(), timeout=5)

    asyncio.run(run_idle_maintenance())
    assert sweeps[:2] == [[("browser.expired",), ("browser.live",)], [("browser.live",)]]
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT state FROM security_oidc_transactions_v20").fetchall() == [("browser.live",)]


def test_sqlite_oidc_browser_proof_is_shared_until_expiration(tmp_path):
    path = tmp_path / "security.sqlite3"
    worker_one = SQLiteSecurityStateStore(path)
    worker_two = SQLiteSecurityStateStore(path)
    key = "browser.fixture"
    barrier = Barrier(2)

    def create(store, proposal):
        barrier.wait(timeout=5)
        return store.oidc_browser_proof(key, proposal, 10, 20)

    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(create, worker_one, "fixture-sealed-one")
        second = workers.submit(create, worker_two, "fixture-sealed-two")
        proof = first.result(timeout=5)
        assert second.result(timeout=5) == proof
    assert worker_two.oidc_browser_proof(key, "fixture-sealed-three", 19, 29) == proof
    assert worker_one.oidc_browser_proof(key, "fixture-sealed-four", 29, 39) == "fixture-sealed-four"


@pytest.mark.parametrize("failure", [
    "discovery-status", "discovery-transport", "discovery-redirect", "keys-status",
    "discovery-json", "discovery-shape",
    "keys-transport", "keys-redirect", "keys-json", "keys-object", "keys-shape", "keys-member",
    "keys-alg-type", "keys-unknown-id",
])
def test_oidc_signing_key_failures_return_safe_restart(tmp_path, caplog, capture_service_events, failure):
    import jwt
    from baloot_platform.identity import IdentityService
    from baloot_platform.identity.store import SQLiteIdentityStore
    from baloot_platform.observability import EVENT_LOGGER

    store = SQLiteSecurityStateStore(tmp_path / "security.sqlite3")
    identities = IdentityService(SQLiteIdentityStore(tmp_path / "identity.sqlite3"))
    provider = OidcProviderConfig(
        "demo", "https://issuer.example", "https://issuer.example/auth",
        "https://issuer.example/token", "fixture-client", "https://app.example/callback",
        allowed_algorithms=("EdDSA",),
    )
    key = Ed25519PrivateKey.generate()
    token = jwt.encode({"sub": "fixture"}, key, algorithm="EdDSA", headers={"kid": "fixture"})
    marker = "fixture-provider-error-private"
    malformed = {
        "keys-object": [marker],
        "keys-shape": {"keys": 42},
        "keys-member": {"keys": [None]},
        "keys-alg-type": {"keys": [{"kty": "RSA", "alg": [marker]}]},
        "keys-unknown-id": {"keys": [{
            **json.loads(jwt.algorithms.OKPAlgorithm.to_jwk(key.public_key())), "kid": marker,
        }]},
    }
    if failure == "keys-alg-type":
        with pytest.raises(TypeError, match="unhashable type"):
            jwt.PyJWKSet.from_dict(malformed[failure])
    paths = []

    def upstream_error(phase, request):
        if failure == phase + "-status":
            return httpx.Response(503, json={"fixture": marker})
        if failure == phase + "-redirect":
            return httpx.Response(302, headers={"Location": f"https://other.example/{marker}"})
        if failure == phase + "-transport":
            raise httpx.ReadTimeout(marker, request=request)
        return None

    def exchange(request):
        path = request.url.path
        paths.append(path)
        if path == "/token":
            return httpx.Response(200, json={"id_token": token})
        if path == "/.well-known/openid-configuration":
            refused = upstream_error("discovery", request)
            if refused is not None:
                return refused
            if failure == "discovery-json":
                return httpx.Response(200, content=marker)
            issuer = [marker] if failure == "discovery-shape" else provider.issuer
            return httpx.Response(200, json={"issuer": issuer, "jwks_uri": "https://keys.example/keys"})
        assert path == "/keys"
        refused = upstream_error("keys", request)
        if refused is not None:
            return refused
        if failure == "keys-json":
            return httpx.Response(200, content=marker)
        return httpx.Response(200, json=malformed[failure])

    app = security_probe_app()
    app.include_router(build_security_router(identities, SignedAccessTokenService(b"a" * 32), None, None, None, store))
    with httpx.Client(transport=httpx.MockTransport(exchange)) as outbound, TestClient(
        app, base_url="https://app.example",
    ) as browser:
        service = OidcCallbackService({"demo": provider}, PkceTransactionStore(backend=store), http_client=outbound)
        app.state.oidc = SimpleNamespace(current=lambda: service)
        begun = browser.post("/api/v2/security/oidc:begin", json={"providerId": "demo", "browserNonce": "a" * 43})
        assert begun.status_code == 200
        body = {"providerId": "demo", "state": begun.json()["state"], "code": "fixture-code"}
        with capture_service_events(), caplog.at_level(logging.INFO):
            first = len(caplog.records)
            callback = "/api/v2/security/oidc:callback"
            initial = browser.post(callback, json=body)
            replay = browser.post(callback, json=body)
            for refused in (initial, replay):
                assert refused.status_code == 400
                assert refused.json() == {"detail": "Unable to verify sign-in. Start a new sign-in and try again."}
        records = caplog.records[first:]
        event, = (record for record in records if record.name == EVENT_LOGGER.name
                  and json.loads(record.getMessage())["event"] == "oidc.signing_keys_failed")
        assert json.loads(event.getMessage()) == {
            "event": "oidc.signing_keys_failed", "request_id": initial.headers["x-request-id"],
            "error_type": "OidcSigningKeyError",
        }
        assert event.exc_info is None and event.stack_info is None
        assert all(marker not in record.getMessage() and token not in record.getMessage() for record in records)
        expected_paths = ["/token", "/.well-known/openid-configuration"]
        assert paths == expected_paths + ([] if failure.startswith("discovery") else ["/keys"])
        assert store.get_external_identity("demo", provider.issuer, "fixture") is None


def test_oidc_healthy_refresh_serializes_concurrent_callers(monkeypatch, oidc_configuration):
    from baloot_platform.security import oidc

    monkeypatch.setenv("BALOOT_OIDC_PROVIDERS_PROFILE", "signin")
    oidc_configuration.create_profile(
        family=OIDC_PROVIDER_FAMILY, payload=_oidc_profile({"alpha": _oidc_row("alpha")}),
        created_by="operator", publish=True,
    )
    load = oidc._resolved_providers
    entered, waiting, release = Event(), Event(), Event()
    attempts = []

    def load_revision(revision):
        if "beta" in revision["payload"]["providers"]:
            attempts.append(revision["revisionId"])
            entered.set()
            assert release.wait(5)
        return load(revision)

    class ObservedLock:
        def __init__(self, lock):
            self._lock = lock

        def acquire(self, *args, **kwargs):
            if self._lock.locked():
                waiting.set()
            return self._lock.acquire(*args, **kwargs)

        def release(self):
            self._lock.release()

    with http_oidc_runtime(oidc_configuration, object()) as runtime, ThreadPoolExecutor(max_workers=2) as executor:
        updated = _oidc_profile({"beta": _oidc_row("beta")})
        updated["profile"]["version"] = "1.0.1"
        saved = oidc_configuration.create_profile(
            family=OIDC_PROVIDER_FAMILY, payload=updated, created_by="operator", publish=True,
        )
        monkeypatch.setattr(oidc, "_resolved_providers", load_revision)
        monkeypatch.setattr(runtime, "_lock", ObservedLock(runtime._lock))
        first = executor.submit(runtime.current)
        try:
            assert entered.wait(3)
            second = executor.submit(runtime.current)
            assert waiting.wait(3)
        finally:
            release.set()
        first_revision = first.result(timeout=3)
        assert set(first_revision.providers) == {"beta"}
        assert second.result(timeout=3) is first_revision
        assert attempts == [saved["revisionId"]]
