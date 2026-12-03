import json
import os
import subprocess
import sys


def test_openapi_contract_matches_application(root):
    from baloot_platform.service.api import app

    stored = json.loads((root / "api/openapi.json").read_text(encoding="utf-8"))
    assert stored == app.openapi()


def test_openapi_declares_oidc_browser_cookie_and_restart_errors():
    from baloot_platform.service.api import app

    schema = app.openapi()
    begin = schema["paths"]["/api/v1/security/oidc:begin"]["post"]
    callback = schema["paths"]["/api/v1/security/oidc:callback"]["post"]
    cookie = begin["responses"]["200"]["headers"]["Set-Cookie"]["description"]
    assert "__Host-baloot_oidc_" in cookie and "returned state" in cookie
    assert "must return the sign-in cookie" in callback["description"]
    for status in ("400", "502"):
        response = callback["responses"][status]
        assert "Start a new sign-in" in response["description"]
        assert response["content"]["application/json"]["schema"]["$ref"] == "#/components/schemas/OidcErrorResponse"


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
