from __future__ import annotations

import hmac
import logging
import re
import secrets
from collections.abc import Callable
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from baloot_platform.identity import IdentityService
from baloot_platform.observability import log_event
from baloot_platform.security import (
    AesGcmPayloadCipher, AuthorizationPolicy, PasskeyChallengeService, ROLE_SCOPES, Scope,
    SignedAccessTokenService, WebSocketTicketService,
)
from baloot_platform.security.oidc import OidcSigningKeyError
from baloot_platform.security.state_v20 import OidcIdentityConflict, SQLiteOidcIssuerChange, complete_oidc_sign_in
from baloot_platform.service.authorization import OIDC_BEGIN, OIDC_CALLBACK, OIDC_V2_PREFIX, SECURITY_PREFIX
from baloot_platform.storage.request_context import CURRENT_DATABASE_IDENTITY

from .auth import require_identity

_OIDC_RESTART_SIGN_IN = "Sign-in is temporarily unavailable. Start a new sign-in and try again."
_OIDC_VERIFY_FAILED = "Unable to verify sign-in. Start a new sign-in and try again."
_OIDC_BROWSER_COOKIE = "__Host-baloot_oidc"
_OIDC_COOKIE_ENVELOPE = re.compile(r"enc:v1:[A-Za-z0-9_-]{1,505}")
_OIDC_COOKIE_DESCRIPTION = (
    "The browser must return the sign-in cookie issued by begin, "
    "using the same HTTPS origin and Baloot session."
)
_OIDC_NONCE_DESCRIPTION = (
    "A private, random nonce that coordinates overlapping starts before the browser receives its sign-in cookie."
)


def _verify_oidc_callback(
    attempt: Callable[[], dict[str, Any]], request: Request, *, restart_reply: bool = False,
) -> dict[str, Any]:
    try:
        return attempt()
    except httpx.HTTPError as exc:
        log_event(
            "oidc.exchange_failed", level=logging.WARNING, request_id=request.state.request_id,
            error_type=type(exc).__name__,
        )
        if restart_reply:
            raise HTTPException(502, _OIDC_RESTART_SIGN_IN) from None
        raise
    except (ValueError, RuntimeError) as exc:
        if isinstance(exc, OidcSigningKeyError):
            log_event(
                "oidc.signing_keys_failed", level=logging.WARNING, request_id=request.state.request_id,
                error_type=type(exc).__name__,
            )
        if restart_reply:
            raise HTTPException(400, _OIDC_VERIFY_FAILED) from None
        raise HTTPException(400, str(exc)) from exc


def _oidc_cookie_context() -> bytes:
    return CURRENT_DATABASE_IDENTITY.get().session_id.encode()


def _read_oidc_binding(request: Request, context: bytes, cipher: AesGcmPayloadCipher) -> str | None:
    from cryptography.exceptions import InvalidTag

    cookie = request.cookies.get(_OIDC_BROWSER_COOKIE)
    if not cookie or _OIDC_COOKIE_ENVELOPE.fullmatch(cookie) is None:
        return None
    try:
        binding = cipher.decrypt_json(cookie, aad=context)["binding"]
        return binding if re.fullmatch(r"[A-Za-z0-9_-]{43}", binding) else None
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError, InvalidTag):
        return None


def _current_oidc(request: Request):
    runtime = getattr(request.app.state, "oidc", None)
    if runtime is None:
        return None
    try:
        return runtime.current()
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(503, "OIDC provider configuration is unavailable. Contact support to continue.") from exc


class TokenRequest(BaseModel):
    scopes: list[str] = Field(default_factory=lambda: [Scope.READ.value, Scope.PLAY.value])
    lifetimeSeconds: int = Field(900, ge=30, le=86400)
    role: str = "player"


class OidcBeginRequest(BaseModel):
    providerId: str
    returnTo: str = "/"


class OidcV2BeginRequest(OidcBeginRequest):
    browserNonce: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$", description=_OIDC_NONCE_DESCRIPTION)


class OidcCallbackRequest(BaseModel):
    providerId: str
    state: str
    code: str


class OidcErrorResponse(BaseModel):
    detail: str


class PasskeyBeginRequest(BaseModel):
    purpose: str


class PasskeyRegistrationFinishRequest(BaseModel):
    challenge: str
    payload: dict[str, Any]
    label: str = "Passkey"


class PasskeyAuthenticationFinishRequest(BaseModel):
    challenge: str
    credentialId: str
    payload: dict[str, Any]


class WebSocketTicketRequest(BaseModel):
    roomId: str
    tenantId: str | None = None


def build_security_router(
    identities: IdentityService,
    tokens: SignedAccessTokenService,
    policy: AuthorizationPolicy,
    passkeys: PasskeyChallengeService,
    websocket_tickets: WebSocketTicketService,
    security_state: Any,
) -> APIRouter:
    router = APIRouter(prefix=SECURITY_PREFIX, tags=["security"])
    v2 = APIRouter(prefix=OIDC_V2_PREFIX, tags=["security"])
    browser_cipher = AesGcmPayloadCipher(hmac.digest(tokens.secret, b"baloot:oidc-browser:v1", "sha256"))
    proof_index_key = hmac.digest(tokens.secret, b"baloot:oidc-browser-index:v1", "sha256")

    @router.get("/capabilities")
    def capabilities(request: Request):
        oidc = _current_oidc(request)
        return {
            "optionalSignIn": True, "localGuest": True, "localAccount": True,
            "oidcProviders": sorted(oidc.providers) if oidc else [], "oidcCallback": True,
            "passkeys": True, "websocketTickets": True,
            "roles": {key: sorted(value.value for value in values) for key, values in ROLE_SCOPES.items()},
        }

    @router.post("/tokens")
    def issue_token(body: TokenRequest, request: Request):
        identity, session = require_identity(request, identities)
        role = body.role.strip().lower()
        if role not in ROLE_SCOPES:
            raise HTTPException(422, "unknown role")
        if role in {"admin", "referee", "service"} and not bool(getattr(request.state, "api_key_valid", False)):
            raise HTTPException(403, "privileged roles require service authorization")
        try:
            requested = [Scope(item) for item in body.scopes]
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        allowed = policy.role_scopes[role]
        if any(item.value not in allowed for item in requested):
            raise HTTPException(403, "requested scope is not allowed for role")
        access_token = tokens.issue(
            subject_id=identity.subject_id, scopes=requested, lifetime_seconds=body.lifetimeSeconds,
            role=role, session_id=str(session.get("session_id") or session.get("sessionId") or ""),
        )
        return {"accessToken": access_token, "tokenType": "Bearer", "expiresIn": body.lifetimeSeconds, "role": role}

    def start_sign_in(oidc, provider, return_to, *, binding=None):
        transaction = oidc.transactions.create(
            provider.provider_id, return_to=return_to, provider_binding=provider.transaction_binding(),
            browser_binding=binding,
        )
        return {
            "authorizationUrl": provider.authorization_url(
                state=transaction.state, nonce=transaction.nonce, code_challenge=transaction.challenge,
            ),
            "transactionId": transaction.transaction_id, "state": transaction.state,
            "expiresAt": transaction.expires_at,
        }

    @router.post(OIDC_BEGIN)
    def oidc_begin(body: OidcBeginRequest, request: Request):
        oidc = _current_oidc(request)
        provider = oidc.providers.get(body.providerId) if oidc else None
        if provider is None:
            raise HTTPException(404, "OIDC provider is not configured")
        return start_sign_in(oidc, provider, body.returnTo)

    @router.post(OIDC_CALLBACK)
    def oidc_complete(body: OidcCallbackRequest, request: Request):
        oidc = _current_oidc(request)
        if oidc is None:
            raise HTTPException(400, "OIDC provider is not configured")
        result = _verify_oidc_callback(
            lambda: oidc.complete(provider_id=body.providerId, state=body.state, code=body.code), request,
        )
        return link_sign_in(result, request)

    @v2.post(
        OIDC_BEGIN,
        responses={
            200: {"headers": {"Set-Cookie": {
                "description": "The secure __Host-baloot_oidc cookie shared by sign-ins in this browser session.",
                "schema": {"type": "string"},
            }}},
            404: {"model": OidcErrorResponse, "description": "Provider unavailable"},
            503: {"model": OidcErrorResponse, "description": "Provider configuration unavailable"},
        },
    )
    def oidc_v2_begin(body: OidcV2BeginRequest, request: Request, response: Response):
        oidc = _current_oidc(request)
        provider = oidc.providers.get(body.providerId) if oidc else None
        if provider is None:
            raise HTTPException(404, "OIDC provider is not configured")
        context = _oidc_cookie_context()
        binding = _read_oidc_binding(request, context, browser_cipher)
        response.headers["Cache-Control"] = "no-store"
        if binding is not None:
            return start_sign_in(oidc, provider, body.returnTo, binding=binding)
        key = hmac.digest(proof_index_key, body.browserNonce.encode() + b"." + context, "sha256").hex()
        proposal = browser_cipher.encrypt_json({"binding": secrets.token_urlsafe(32)}, aad=context)
        proof = oidc.transactions.browser_proof(key, proposal)
        binding = browser_cipher.decrypt_json(proof, aad=context)["binding"]
        started = start_sign_in(oidc, provider, body.returnTo, binding=binding)
        response.set_cookie(_OIDC_BROWSER_COOKIE, proof, path="/", secure=True, httponly=True, samesite="lax")
        return started

    @v2.post(
        OIDC_CALLBACK,
        description=_OIDC_COOKIE_DESCRIPTION,
        responses={
            400: {"model": OidcErrorResponse, "description": "Sign-in could not be verified. Start a new sign-in."},
            409: {"model": OidcErrorResponse, "description": "Account link conflict. Contact support."},
            502: {"model": OidcErrorResponse, "description": "Token exchange failed. Start a new sign-in."},
            503: {"model": OidcErrorResponse, "description": (
                "Provider configuration unavailable. Contact support. "
                "If the session could not be saved, start a new sign-in."
            )},
        },
    )
    def oidc_v2_complete(body: OidcCallbackRequest, request: Request):
        oidc = _current_oidc(request)
        if oidc is None:
            raise HTTPException(400, _OIDC_VERIFY_FAILED)
        binding = _read_oidc_binding(request, _oidc_cookie_context(), browser_cipher)
        if binding is None:
            raise HTTPException(400, _OIDC_VERIFY_FAILED)
        result = _verify_oidc_callback(
            lambda: oidc.complete(
                provider_id=body.providerId, state=body.state, code=body.code, browser_binding=binding,
            ),
            request, restart_reply=True,
        )
        return link_sign_in(result, request)

    def link_sign_in(result, request):
        claims = dict(result["claims"])
        display = str(claims.get("name") or claims.get("preferred_username") or claims.get("email") or "مستخدم البلوت")[:40]
        try:
            session = complete_oidc_sign_in(
                security_state, identities, result, display_name=display, user_agent=request.headers.get("user-agent"),
            )
        except SQLiteOidcIssuerChange as exc:
            raise HTTPException(503, "OIDC provider configuration is unavailable. Contact support to continue.") from exc
        except OidcIdentityConflict as exc:
            raise HTTPException(409, "Unable to complete sign-in for this account. Contact support to continue.") from exc
        except Exception as exc:
            log_event(
                "oidc.link_failed", level=logging.ERROR, request_id=request.state.request_id,
                error_type=type(exc).__name__,
            )
            raise HTTPException(503, _OIDC_RESTART_SIGN_IN) from None
        return {**session, "returnTo": result["returnTo"], "providerId": result["providerId"]}

    @router.post("/passkeys:begin")
    def passkey_begin(body: PasskeyBeginRequest, request: Request):
        identity, _ = require_identity(request, identities)
        try:
            return passkeys.begin(subject_id=identity.subject_id, purpose=body.purpose)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.post("/passkeys:register:finish")
    def passkey_register_finish(body: PasskeyRegistrationFinishRequest, request: Request):
        identity, _ = require_identity(request, identities)
        try:
            item = passkeys.finish_registration(challenge=body.challenge, subject_id=identity.subject_id,
                                                payload=body.payload, label=body.label)
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"credentialId": item.credential_id, "createdAt": item.created_at, "label": item.label}

    @router.post("/passkeys:authenticate:finish")
    def passkey_auth_finish(body: PasskeyAuthenticationFinishRequest, request: Request):
        identity, _ = require_identity(request, identities)
        try:
            item = passkeys.finish_authentication(challenge=body.challenge, subject_id=identity.subject_id,
                                                  credential_id=body.credentialId, payload=body.payload)
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"credentialId": item.credential_id, "lastUsedAt": item.last_used_at, "signCount": item.sign_count}

    @router.get("/passkeys")
    def list_passkeys(request: Request):
        identity, _ = require_identity(request, identities)
        return {"items": passkeys.list_credentials(identity.subject_id)}

    @router.post("/websocket-tickets")
    def websocket_ticket(body: WebSocketTicketRequest, request: Request):
        identity, _ = require_identity(request, identities)
        return websocket_tickets.issue(subject_id=identity.subject_id, room_id=body.roomId,
                                       tenant_id=body.tenantId, scopes=(Scope.LIVE.value,))

    routes = APIRouter()
    routes.include_router(router)
    routes.include_router(v2)
    return routes
