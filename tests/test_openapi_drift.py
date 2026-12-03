import json
import os
import subprocess
import sys


def test_openapi_contract_matches_application(root):
    from baloot_platform.service.api import app

    rendered = (json.dumps(app.openapi(), ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    assert (root / "api/openapi.json").read_bytes() == rendered


def test_openapi_declares_oidc_browser_cookie_and_restart_errors(monkeypatch):
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from baloot_platform.service.api import app

    schema = app.openapi()
    begin = schema["paths"]["/api/v2/security/oidc:begin"]["post"]
    callback = schema["paths"]["/api/v2/security/oidc:callback"]["post"]
    cookie = begin["responses"]["200"]["headers"]["Set-Cookie"]["description"]
    assert "__Host-baloot_oidc cookie shared by sign-ins" in cookie
    assert "must return the sign-in cookie" in callback["description"]
    models = schema["components"]["schemas"]
    assert "browserNonce" not in models["OidcBeginRequest"]["properties"]
    browser_nonce = models["OidcV2BeginRequest"]
    assert browser_nonce["required"] == ["providerId", "browserNonce"]
    assert browser_nonce["properties"]["browserNonce"]["pattern"] == "^[A-Za-z0-9_-]{43}$"
    assert "headers" not in schema["paths"]["/api/v1/security/oidc:begin"]["post"]["responses"]["200"]
    for status in ("400", "502"):
        response = callback["responses"][status]
        assert "Start a new sign-in" in response["description"]
        assert response["content"]["application/json"]["schema"]["$ref"] == "#/components/schemas/OidcErrorResponse"
    unavailable = callback["responses"]["503"]
    assert "Contact support" in unavailable["description"] and "start a new sign-in" in unavailable["description"]
    assert unavailable["content"]["application/json"]["schema"]["$ref"] == "#/components/schemas/OidcErrorResponse"

    def bad_configuration():
        raise ValueError("fixture-provider-detail")

    path = "/api/v2/security/oidc:callback"
    body = {"providerId": "fixture", "state": "fixture-state", "code": "fixture-code"}
    session = TestClient(app)
    try:
        monkeypatch.setattr(app.state, "oidc", None, raising=False)
        absent = session.post(path, json=body)
        assert absent.status_code == 400
        assert absent.json() == {"detail": "Unable to verify sign-in. Start a new sign-in and try again."}
        monkeypatch.setattr(app.state, "oidc", SimpleNamespace(current=bad_configuration))
        invalid = session.post(path, json=body)
        assert invalid.status_code == 503
        assert invalid.json() == {"detail": "OIDC provider configuration is unavailable. Contact support to continue."}
    finally:
        session.close()


def test_ci_fails_when_openapi_generation_changes_tracked_contract(root):
    workflow = (root / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "git diff --exit-code -- api/openapi.json" in workflow


def test_openapi_check_is_clean_source_checkout_safe(root):
    result = subprocess.run(
        [sys.executable, "-B", "scripts/generate_openapi.py", "--check"],
        cwd=root,
        env={**os.environ, "PYTHONPATH": ""},
        capture_output=True,
        text=True,
        # Alwaleed green p99 is 41.3s; 3x margin rounded up to 180s.
        timeout=180,
        check=False,
    )
    assert result.returncode == 0, result.stderr
