from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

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


def _oidc_json(payload, status=200):
    return httpx.Response(status, stream=httpx.ByteStream(json.dumps(payload).encode()))


def test_v20_oidc_callback_pkce_nonce_and_claim_validation(tmp_path: Path):
    state = SQLiteSecurityStateStore(tmp_path / "security.sqlite3")
    transactions = PkceTransactionStore(backend=state)
    provider = OidcProviderConfig("demo", "https://issuer.example", "https://issuer.example/auth",
        "https://issuer.example/token", "client-1", "https://app.example/callback",
        allowed_algorithms=("RS256",))
    transaction = transactions.create("demo", return_to="/app")
    transport = httpx.MockTransport(lambda _: _oidc_json({"id_token": "signed", "access_token": "access"}))
    service = OidcCallbackService({"demo": provider}, transactions, http_client=transport,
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
def oidc_configuration(tmp_path):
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
        "redirect_uri": "https://app.example/callback?opaque=" + "a" * 65_536,
    }
    monkeypatch.setattr(
        "baloot_platform.security.oidc_transport.getaddrinfo",
        lambda *_args, **_kwargs: pytest.fail("registry write, validation or load performed DNS"),
    )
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
    assert providers["beta"].redirect_uri == beta["redirect_uri"]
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
            assert client.post(f"{profile_path}:validate", headers=headers).json()["valid"] is True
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


def test_v20_oidc_request_validation_respects_the_application_root(monkeypatch):
    from baloot_platform.service import api
    from baloot_platform.service.routes.auth import COOKIE_NAME
    from baloot_platform.service.routes.security import OIDC_BEGIN, OIDC_CALLBACK, SECURITY_PREFIX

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
        for route, body, handler_status in (
            (OIDC_BEGIN, {"providerId": "fixture"}, 404),
            (OIDC_CALLBACK, {"providerId": "fixture", "state": "fixture", "code": "fixture"}, 400),
        ):
            path = mount + SECURITY_PREFIX + route
            response = client.post(path, content=json.dumps(body), headers={"content-type": "text/plain"})
            assert response.status_code == 415, response.text
            response = client.post(path, json=body)
            assert response.status_code == handler_status, response.text
            assert response.json()["detail"] == "OIDC provider is not configured"

            client.cookies.set(COOKIE_NAME, session["token"])
            for headers in ({}, {"x-csrf-token": "incorrect"}):
                response = client.post(path, json=body, headers=headers)
                assert response.status_code == 403, response.text
                assert response.json()["detail"] == "csrf token required"
            response = client.post(path, json=body, headers={"x-csrf-token": session["csrfToken"]})
            assert response.status_code == handler_status, response.text
            assert response.json()["detail"] == "OIDC provider is not configured"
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
def test_v20_oidc_registry_preserves_provider_keys(keys):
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

    discovery_status = 200
    transport_clock = 10.0
    budgets = []
    monkeypatch.setattr("baloot_platform.security.oidc_transport.monotonic", lambda: transport_clock)

    def exchange(request: httpx.Request) -> httpx.Response:
        nonlocal transport_clock
        budgets.append(request.extensions["timeout"]["read"])
        transport_clock += 1
        if request.method == "GET":
            if request.url.host == "blocked.example":
                raise httpx.ConnectError("private fixture detail", request=request)
            if request.url.host == "keys.example":
                jwks_reads.append(str(request.url))
                assert str(request.url) == metadata["jwks_uri"]
                return _oidc_json({"keys": keys})
            discovery_reads.append(str(request.url))
            assert str(request.url) == discovery_url
            return _oidc_json(metadata, discovery_status)
        assert str(request.url) == provider.token_endpoint
        params = parse_qs(request.content.decode())
        assert params["client_id"] == [provider.client_id]
        assert params["client_secret"] == ["synthetic-client-fixture"]
        return _oidc_json({"id_token": token})

    transactions = PkceTransactionStore()
    with httpx.MockTransport(exchange) as client:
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
        metadata["issuer"] = provider.issuer
        metadata["jwks_uri"] = "http://keys.example/oidc/public"
        with pytest.raises(ValueError, match="absolute HTTPS URL"):
            complete()
        metadata["jwks_uri"] = jwks_url + "a" * 65_536
        with pytest.raises(ValueError, match="Invalid OIDC provider URL"):
            complete()
        metadata["jwks_uri"] = jwks_url
        discovery_status = 503
        with pytest.raises(ValueError, match="Start a new sign-in"):
            complete()
        discovery_status = 200
        assert jwks_reads == []
        valid_keys = keys.copy()
        oversized_modulus = base64.urlsafe_b64encode(b"\x01" + bytes(512)).decode()
        with monkeypatch.context() as key_parser:
            key_parser.setattr(jwt.PyJWKSet, "from_dict", lambda _: pytest.fail("Rejected JWK reached PyJWT"))
            for rejected in (
                valid_keys * 8 + valid_keys[:1], [{"kty": "RSA", "n": oversized_modulus}],
                [{"kty": "EC", "crv": "P-224"}],
                *([{**valid_keys[0], member: "fixture"}] for member in ("d", "p", "q", "dp", "dq", "qi", "oth", "k")),
            ):
                keys[:] = rejected
                with pytest.raises(ValueError, match="OIDC ID token validation failed"):
                    complete()
                assert "demo" not in service._jwks_clients
        keys[:] = valid_keys * 8
        jwks_reads.clear()
        discovery_reads.clear()
        budgets.clear()
        assert complete()["externalSubject"] == "external-1"
        assert budgets == [15, 14, 13]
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
        last_good = service._jwks_clients["demo"]
        rotation_clock += provider.discovery_cache_seconds
        metadata["jwks_uri"] = "https://blocked.example/keys"
        with pytest.raises(ValueError, match="Start a new sign-in"):
            complete()
        assert service._jwks_clients["demo"] is last_good
        metadata["jwks_uri"] = "https://keys.example/oidc/rotated"
        assert complete()["externalSubject"] == "external-1"
        assert discovery_reads == [discovery_url] * 3
        assert jwks_reads[-1] == metadata["jwks_uri"]


@pytest.fixture
def oidc_https(tmp_path, monkeypatch):
    import socket
    import ssl
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    import httpcore
    from cryptography import x509

    from baloot_platform.security import oidc_transport

    hostname = "issuer.example"
    key = Ed25519PrivateKey.from_private_bytes(b"a" * 32)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, hostname)])
    certificate = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(1).not_valid_before(datetime(2020, 1, 1)).not_valid_after(datetime(2099, 1, 1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(hostname)]), critical=False).sign(key, None)
    )
    cert_path, key_path = tmp_path / "fixture.pem", tmp_path / "key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert_path, key_path)
    wire, handshakes, requests, lookups, dials = {}, [], [], [], []
    context.set_servername_callback(lambda _conn, name, _ctx: handshakes.append(name))

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.headers["Host"], self.path))
            result = wire.get(self.path, ("identity", b"{}"))
            if callable(result):
                result(self)
                return
            encoding, body = result
            self.send_response(200)
            self.send_header("Content-Encoding", encoding)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_POST = do_GET

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        listener = Thread(target=server.serve_forever, daemon=True)
        listener.start()
        connect = httpcore.SyncBackend.connect_tcp
        public = "2606:4700::1"

        def resolve(host, port, *, type):
            lookups.append(host)
            addresses = [public, "::ffff:808:808"] if host == "blocked.example" else [public]
            return [(socket.AF_INET6, type, 0, "", (address, port, 0, 0)) for address in addresses]

        def dial(backend, ip, port, *args):
            dials.append(ip)
            assert ip == public and port == server.server_port
            return connect(backend, "127.0.0.1", port, *args)

        monkeypatch.setattr(oidc_transport, "getaddrinfo", resolve)
        monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", dial)
        try:
            yield server.server_port, cert_path, wire, handshakes, requests, lookups, dials
        finally:
            server.shutdown()
            listener.join(timeout=5)


def test_oidc_https_verifies_the_configured_name_and_refuses_mixed_dns(oidc_https):
    import ssl

    from baloot_platform.security.oidc_transport import oidc_http_transport, provider_deadline, provider_json

    port, cert, _, handshakes, requests, lookups, dials = oidc_https
    with oidc_http_transport(verify=ssl.create_default_context(cafile=str(cert))) as transport, provider_deadline(5):
        assert provider_json(transport, "GET", httpx.URL(f"https://issuer.example:{port}/")) == {}
        with pytest.raises(httpx.ConnectError):
            provider_json(transport, "GET", httpx.URL(f"https://other.example:{port}/"))
        with pytest.raises(httpx.ConnectError, match="public addresses"):
            provider_json(transport, "GET", httpx.URL(f"https://blocked.example:{port}/"))
    assert lookups == ["issuer.example", "other.example", "blocked.example"]
    assert len(dials) == 2 and handshakes == ["issuer.example", "other.example"]
    assert requests == [(f"issuer.example:{port}", "/")]


@pytest.mark.parametrize("timeouts, expected", [((1, 2, 0.5), (1, 2, 0.5)), ((9, 9, 9), (5, 4, 3))])
def test_oidc_socket_operations_respect_shorter_timeouts(monkeypatch, timeouts, expected):
    from unittest.mock import Mock
    import httpcore
    from baloot_platform.security import oidc_transport as oidc

    clock, address, connect = 10.0, "2606:4700::1", Mock()
    monkeypatch.setattr(oidc, "monotonic", lambda: clock)
    monkeypatch.setattr(oidc, "getaddrinfo", lambda *args, **kwargs: [(0, 0, 0, "", (address, 443))])
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect)
    connect_timeout, tls_timeout, write_timeout = timeouts
    connect_bound, tls_bound, write_bound = expected
    with oidc.oidc_http_transport() as transport, oidc.provider_deadline(5):
        stream = transport._pool._network_backend.connect_tcp("issuer.example", 443, timeout=connect_timeout)
        clock = 11.0
        tls = stream.start_tls(None, "issuer.example", timeout=tls_timeout)
        clock = 12.0
        tls.write(b"x", timeout=write_timeout)
    connect.assert_called_once_with(address, 443, connect_bound, None, None)
    connect.return_value.start_tls.assert_called_once_with(None, "issuer.example", tls_bound)
    connect.return_value.start_tls.return_value.write.assert_called_once_with(b"x", write_bound)


def test_oidc_stream_caps_wire_and_decoded_bytes(oidc_https):
    import gzip
    import ssl

    from baloot_platform.security.oidc_transport import MAX_RESPONSE_BYTES, oidc_http_transport, provider_deadline, provider_json

    port, cert, wire, _, requests, *_ = oidc_https
    large = b" " * (MAX_RESPONSE_BYTES + 1)
    wire.update({
        "/wire": ("identity", large),
        "/decoded": ("gzip", gzip.compress(large[:65536]) + gzip.compress(large[65536:])),
        "/split": ("gzip", gzip.compress(b'{"fixture":') + gzip.compress(b"true}")),
        "/unsupported": ("deflate", b"{}"),
    })

    def redirect(handler):
        handler.send_response(302)
        handler.send_header("Location", "/second-keys")
        handler.end_headers()

    wire["/keys"] = redirect
    with oidc_http_transport(verify=ssl.create_default_context(cafile=str(cert))) as transport, provider_deadline(5):
        for path in ("/wire", "/decoded"):
            with pytest.raises(ValueError, match="exceeds the byte limit"):
                provider_json(transport, "GET", httpx.URL(f"https://issuer.example:{port}{path}"))
        assert provider_json(transport, "GET", httpx.URL(f"https://issuer.example:{port}/split")) == {"fixture": True}
        with pytest.raises(ValueError, match="Unsupported OIDC provider response encoding"):
            provider_json(transport, "GET", httpx.URL(f"https://issuer.example:{port}/unsupported"))
        with pytest.raises(httpx.HTTPStatusError) as refused:
            provider_json(transport, "GET", httpx.URL(f"https://issuer.example:{port}/keys"))
        assert refused.value.response.status_code == 302
    assert [path for _, path in requests][-1] == "/keys"
    assert all(path != "/second-keys" for _, path in requests)


def test_oidc_decode_releases_connection_for_an_independent_request(oidc_https, monkeypatch):
    import gzip
    import ssl
    from queue import Queue
    from threading import Event, Thread
    from types import SimpleNamespace

    from baloot_platform.security import oidc_transport as transport

    port, cert, wire, _, requests, *_ = oidc_https
    wire["/decode"] = ("gzip", gzip.compress(b"{}"))
    decode_started, finish_decode = Event(), Event()
    decoded = Queue()

    def held_decoder(**kwargs):
        decode_started.set()
        assert finish_decode.wait(5)
        return gzip.GzipFile(**kwargs)

    monkeypatch.setattr(transport, "gzip", SimpleNamespace(GzipFile=held_decoder))
    with transport.oidc_http_transport(
        verify=ssl.create_default_context(cafile=str(cert)), limits=httpx.Limits(max_connections=1),
    ) as client:
        def fetch(path):
            with transport.provider_deadline(3):
                return transport.provider_json(client, "GET", httpx.URL(f"https://issuer.example:{port}{path}"))

        pending = Thread(target=lambda: decoded.put(fetch("/decode")))
        pending.start()
        try:
            assert decode_started.wait(2)
            assert fetch("/independent") == {}
            assert decoded.empty()
        finally:
            finish_decode.set()
            pending.join(timeout=5)
        assert decoded.get_nowait() == {}
    assert [path for _, path in requests] == ["/decode", "/independent"]


@pytest.fixture
def oidc_callback_app(tmp_path):
    from baloot_platform.identity import IdentityService
    from baloot_platform.identity.store import SQLiteIdentityStore

    store = SQLiteSecurityStateStore(tmp_path / "security.sqlite3")
    identities = IdentityService(SQLiteIdentityStore(tmp_path / "identity.sqlite3"))
    app = security_probe_app()
    app.include_router(build_security_router(identities, None, None, None, None, store))
    return app, PkceTransactionStore(backend=store)


def test_oidc_slow_headers_hit_the_callback_deadline(oidc_https, oidc_callback_app):
    import ssl
    from contextlib import suppress
    from threading import Event
    from time import monotonic
    from types import SimpleNamespace

    from baloot_platform.security.oidc_transport import oidc_http_transport

    port, cert, wire, *_ = oidc_https
    app, transactions = oidc_callback_app
    issuer = f"https://issuer.example:{port}"
    stop, sent = Event(), []

    def slow_headers(handler):
        with suppress(OSError):
            handler.connection.sendall(b"HTTP/1.1 200 OK\r\nX-Progress: ")
            for _ in range(16):
                if stop.wait(0.15):
                    return
                handler.connection.sendall(b"x")
                sent.append(1)
            handler.connection.sendall(b"\r\nContent-Length: 2\r\n\r\n{}")

    wire["/slow"] = slow_headers
    provider = OidcProviderConfig(
        "demo", issuer, issuer + "/auth", issuer + "/slow", "fixture",
        "https://app.example/callback", allowed_algorithms=("EdDSA",), http_timeout_seconds=1,
    )
    with oidc_http_transport(verify=ssl.create_default_context(cafile=str(cert))) as outbound, TestClient(app) as client:
        service = OidcCallbackService({"demo": provider}, transactions, http_client=outbound)
        app.state.oidc = SimpleNamespace(current=lambda: service)
        first = transactions.create("demo")
        started = monotonic()
        try:
            reply = client.post("/api/v1/security/oidc:callback", json={
                "providerId": "demo", "state": first.state, "code": "fixture",
            })
        finally:
            stop.set()
        assert 0.8 <= monotonic() - started <= 1.6 and len(sent) >= 2
        assert reply.status_code == 400
        assert reply.json() == {"detail": "Sign-in is temporarily unavailable. Start a new sign-in and try again."}


@pytest.mark.parametrize("failure", ["token", "discovery", "jwks", "parse", "verify", "literal", "construction", "construction_error"])
def test_oidc_transport_error_returns_safe_reply_and_fresh_callback_recovers(oidc_callback_app, monkeypatch, failure):
    from types import SimpleNamespace

    import jwt

    from baloot_platform.security import oidc_transport

    app, transactions = oidc_callback_app
    clock, first, nonce = 10.0, True, ""
    key = Ed25519PrivateKey.from_private_bytes(b"a" * 32)
    jwk = {**json.loads(jwt.algorithms.OKPAlgorithm.to_jwk(key.public_key())), "kid": "fixture"}
    verify, construct = jwt.decode, jwt.PyJWKSet.from_dict
    attempts: list[str] = []
    monkeypatch.setattr(oidc_transport, "monotonic", lambda: clock)

    def parse(body):
        nonlocal clock
        if first and failure == "parse":
            clock += 2
        return json.loads(body)

    def verify_token(*args, **kwargs):
        nonlocal clock
        claims = verify(*args, **kwargs)
        if first and failure == "verify":
            clock += 2
        return claims

    def construct_keys(data):
        nonlocal clock
        keys = construct(data)
        if first and failure in {"construction", "construction_error"}:
            clock += 2
            if failure == "construction_error":
                raise jwt.exceptions.PyJWKSetError("fixture key set rejected")
        return keys

    def exchange(request):
        stage = "discovery" if request.url.path.endswith("openid-configuration") else request.url.path.strip("/")
        attempts.append(stage)
        if first and failure == stage:
            raise httpx.ConnectError("private fixture detail", request=request)
        if stage == "discovery":
            key_host = "127.0.0.1" if first and failure == "literal" else "keys.example"
            return _oidc_json({"issuer": "https://issuer.example", "jwks_uri": f"https://{key_host}/jwks"})
        if stage == "jwks":
            return _oidc_json({"keys": [jwk]})
        return _oidc_json({"id_token": jwt.encode({
            "iss": "https://issuer.example", "aud": "fixture", "nonce": nonce, "sub": "fixture",
            "iat": 1, "exp": 4_102_444_800,
        }, key, algorithm="EdDSA", headers={"kid": "fixture"})})

    monkeypatch.setattr(oidc_transport, "json", SimpleNamespace(loads=parse))
    monkeypatch.setattr(jwt, "decode", verify_token)
    monkeypatch.setattr(jwt.PyJWKSet, "from_dict", construct_keys)
    provider = OidcProviderConfig(
        "demo", "https://issuer.example", "https://issuer.example/auth", "https://issuer.example/token",
        "fixture", "https://app.example/callback", allowed_algorithms=("EdDSA",), http_timeout_seconds=2,
    )
    with httpx.MockTransport(exchange) as outbound, TestClient(app) as client:
        service = OidcCallbackService({"demo": provider}, transactions, http_client=outbound)
        app.state.oidc = SimpleNamespace(current=lambda: service)

        def begin():
            nonlocal nonce
            started = transactions.create("demo")
            nonce = started.nonce
            return {"providerId": "demo", "state": started.state, "code": "fixture"}

        path = "/api/v1/security/oidc:callback"
        body = begin()
        refused = client.post(path, json=body)
        assert refused.status_code == 400
        assert refused.json() == {"detail": "Sign-in is temporarily unavailable. Start a new sign-in and try again."}
        before_retry = attempts.copy()
        assert client.post(path, json=body).status_code == 400
        assert attempts == before_retry
        first = False
        assert client.post(path, json=begin()).status_code == 200
    assert before_retry[-1] == {"parse": "token", "verify": "jwks", "literal": "discovery", "construction": "jwks", "construction_error": "jwks"}.get(failure, failure)


@pytest.mark.parametrize(("failure", "status", "event", "error_type"), [
    ("status", 502, "oidc.exchange_failed", "HTTPStatusError"),
    ("transport", 502, "oidc.exchange_failed", "ReadTimeout"),
    ("signing", 400, "oidc.signing_keys_failed", "OidcSigningKeyError"),
    ("claims", 400, None, None),
])
def test_oidc_restart_reply_keeps_state_consumed(caplog, capture_service_events, failure, status, event, error_type):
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
                return _oidc_json({"detail": marker}, status=503)
            if failure == "transport":
                raise httpx.ReadTimeout(marker, request=request)
        return _oidc_json({"id_token": code})

    def verify(token, config, nonce):
        if token == "first":
            if failure == "signing":
                raise OidcSigningKeyError(marker)
            raise ValueError(marker)
        return {"sub": "fixture", "nonce": nonce, "iss": config.issuer, "aud": config.client_id}

    request = Request({"type": "http", "state": {"request_id": "fixture-request"}})
    with httpx.MockTransport(exchange) as http:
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
        if status == 502:
            assert reply.value.detail == "Sign-in is temporarily unavailable. Start a new sign-in and try again."
        else:
            assert reply.value.detail == "Unable to verify sign-in. Start a new sign-in and try again."
        with pytest.raises(HTTPException) as replay:
            callback(first.state, "first")
        assert replay.value.status_code == 400 and requests == ["first"]
        assert callback(fresh.state, "fresh")["externalSubject"] == "fixture"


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
