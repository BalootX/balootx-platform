from __future__ import annotations

import hmac
import logging
import re
import secrets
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
from baloot_platform.storage.request_context import CURRENT_DATABASE_IDENTITY

from .auth import require_identity

SECURITY_PREFIX = "/api/v1/security"
OIDC_BEGIN = "/oidc:begin"
OIDC_CALLBACK = "/oidc:callback"
OIDC_SIGN_IN_PATHS = frozenset((SECURITY_PREFIX + OIDC_BEGIN, SECURITY_PREFIX + OIDC_CALLBACK))
_OIDC_SIGN_IN_UNAVAILABLE = "Sign-in is temporarily unavailable. Start a new sign-in and try again."
_OIDC_VERIFICATION_FAILED = "Unable to verify sign-in. Start a new sign-in and try again."
_OIDC_BROWSER_COOKIE = "__Host-baloot_oidc"
_OIDC_COOKIE_DESCRIPTION = (
    "The browser must return the sign-in cookie issued by begin, "
    "using the same HTTPS origin and Baloot session."
)
_OIDC_NONCE_DESCRIPTION = (
    "An optional private, random nonce that coordinates overlapping starts before the browser receives its sign-in cookie."
)


def _oidc_cookie_context() -> bytes:
    return CURRENT_DATABASE_IDENTITY.get().session_id.encode()


def _read_oidc_binding(request: Request, context: bytes, cipher: AesGcmPayloadCipher) -> str | None:
    from cryptography.exceptions import InvalidTag

    cookie = request.cookies.get(_OIDC_BROWSER_COOKIE)
    if not cookie:
        return None
    try:
        return cipher.decrypt_json(cookie, aad=context)["binding"]
    except (ValueError, KeyError, TypeError, AttributeError, InvalidTag):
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
    browserNonce: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{43}$", description=_OIDC_NONCE_DESCRIPTION)
    returnTo: str = "/"


class OidcCallbackRequest(BaseModel):
    providerId: str
    state: str = Field(description=_OIDC_COOKIE_DESCRIPTION)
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

    @router.post(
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
    def oidc_begin(body: OidcBeginRequest, request: Request, response: Response):
        oidc = _current_oidc(request)
        provider = oidc.providers.get(body.providerId) if oidc else None
        if provider is None:
            raise HTTPException(404, "OIDC provider is not configured")
        context = _oidc_cookie_context()
        binding = _read_oidc_binding(request, context, browser_cipher)
        proof = None
        now = None
        if binding is None:
            binding = secrets.token_urlsafe(32)
            proof = browser_cipher.encrypt_json({"binding": binding}, aad=context)
            if body.browserNonce:
                key = hmac.digest(proof_index_key, body.browserNonce.encode() + b"." + context, "sha256").hex()
                proof, now = oidc.transactions.browser_proof(key, proof)
                binding = browser_cipher.decrypt_json(proof, aad=context)["binding"]
        transaction = oidc.transactions.create(
            provider.provider_id, return_to=body.returnTo,
            provider_binding=provider.transaction_binding(),
            browser_binding=binding, now=now,
        )
        if proof is not None:
            response.set_cookie(_OIDC_BROWSER_COOKIE, proof, path="/", secure=True, httponly=True, samesite="lax")
        response.headers["Cache-Control"] = "no-store"
        return {
            "authorizationUrl": provider.authorization_url(
                state=transaction.state, nonce=transaction.nonce, code_challenge=transaction.challenge,
            ),
            "transactionId": transaction.transaction_id, "state": transaction.state,
            "expiresAt": transaction.expires_at,
        }

    @router.post(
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
    def oidc_complete(body: OidcCallbackRequest, request: Request):
        oidc = _current_oidc(request)
        if oidc is None:
            raise HTTPException(400, _OIDC_VERIFICATION_FAILED)
        if not re.fullmatch(r"[A-Za-z0-9_-]{32}", body.state):
            raise HTTPException(400, _OIDC_VERIFICATION_FAILED)
        binding = _read_oidc_binding(request, _oidc_cookie_context(), browser_cipher)
        if binding is None:
            raise HTTPException(400, _OIDC_VERIFICATION_FAILED)
        try:
            result = oidc.complete(
                provider_id=body.providerId, state=body.state, code=body.code,
                browser_binding=binding,
            )
        except httpx.HTTPError as exc:
            log_event(
                "oidc.exchange_failed", level=logging.WARNING, request_id=request.state.request_id,
                error_type=type(exc).__name__,
            )
            raise HTTPException(502, _OIDC_SIGN_IN_UNAVAILABLE) from None
        except OidcSigningKeyError as exc:
            log_event(
                "oidc.signing_keys_failed", level=logging.WARNING, request_id=request.state.request_id,
                error_type=type(exc).__name__,
            )
            raise HTTPException(400, _OIDC_VERIFICATION_FAILED) from None
        except (ValueError, RuntimeError):
            raise HTTPException(400, _OIDC_VERIFICATION_FAILED) from None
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
            raise HTTPException(503, _OIDC_SIGN_IN_UNAVAILABLE) from None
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

    return router
