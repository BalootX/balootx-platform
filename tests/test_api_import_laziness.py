import subprocess
import sys
from copy import deepcopy
from types import SimpleNamespace

import pytest


def test_api_import_does_not_construct_runtime_container(root):
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import baloot_platform.service.api as api; "
                "assert api.CONTAINER._value is None; "
                "print('lazy')"
            ),
        ],
        cwd=root,
        env={"PYTHONPATH": str(root / "src")},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "lazy"


def test_governed_bundle_is_shared_by_import_constants_runtime_and_publication(root):
    from baloot_platform.learning.challenge_publication import validate_reviewer_role
    from baloot_platform.service import api

    packaged = api._IMPORT_BUNDLE
    challenge = deepcopy(packaged.component("challenge"))
    challenge["request_defaults"]["source"] = "history"
    publication = deepcopy(challenge["publication"])
    publication["reviewer_roles"] = ["governed_reviewer"]
    challenge["publication"] = publication
    governed = SimpleNamespace(
        sha256="g" * 64,
        video=deepcopy(packaged.video),
        component=lambda family: {
            "challenge": challenge,
            "challenge_contracts": packaged.component("challenge_contracts"),
            "database": packaged.component("database"),
        }.get(family, packaged.component(family)),
    )
    previous = api.CONTAINER._value
    api.CONTAINER._value = SimpleNamespace(
        runtime_bundle=governed,
        challenge_miner=SimpleNamespace(profile=challenge),
    )
    try:
        assert api.ACTIVE_BUNDLE.resolve() is api.CONTAINER.resolve().runtime_bundle
        assert api.CHALLENGE_MINER.profile is challenge
        assert api._CHALLENGE_REQUEST_DEFAULTS["source"] == "history"
        assert api.ChallengeMiningRequest().source == "history"
        assert api._CHALLENGE_PUBLICATION_POLICY["reviewer_roles"] == [
            "governed_reviewer"
        ]
        assert validate_reviewer_role(
            "governed_reviewer", api._CHALLENGE_PUBLICATION_POLICY
        ) == "governed_reviewer"
        with pytest.raises(PermissionError):
            validate_reviewer_role("expert", api._CHALLENGE_PUBLICATION_POLICY)
    finally:
        api.CONTAINER._value = previous


def test_lazy_container_attribute_forwards_call_arguments():
    from baloot_platform.service import api

    previous = api.CONTAINER._value
    api.CONTAINER._value = SimpleNamespace(
        identity=SimpleNamespace(resolve=lambda token: (token, None)),
        configuration=SimpleNamespace(resolve=lambda: {"bundle": {"mode": "full"}}),
    )
    try:
        assert api.IDENTITY.resolve("token") == ("token", None)
        assert api.CONFIGURATION.resolve() == {"bundle": {"mode": "full"}}
    finally:
        api.CONTAINER._value = previous


def test_api_import_stays_lazy_and_applies_configuration_store_patch_on_first_resolve(root):
    script = "\n".join(
        [
            "from types import SimpleNamespace",
            "from unittest.mock import patch",
            "from baloot_platform.service import container",
            "calls = []",
            "def fake_store(dsn):",
            "    calls.append(dsn)",
            "    return SimpleNamespace(close=lambda: None)",
            "def fake_build_container(**_kwargs):",
            "    store = container.PostgresConfigurationStore('postgresql://patched-role/db')",
            "    return SimpleNamespace(configuration=SimpleNamespace(store=store), shutdown=lambda: None)",
            "with patch.object(container, 'PostgresConfigurationStore', fake_store), \\",
            "     patch.object(container, 'build_container', fake_build_container):",
            "    from baloot_platform.service import api",
            "    assert api.CONTAINER._value is None",
            "    assert calls == []",
            "    assert api.CONFIGURATION.store is not None",
            "    assert api.CONTAINER._value is not None",
            "assert calls == ['postgresql://patched-role/db']",
            "print('patched-on-resolve')",
        ]
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=root,
        env={"PYTHONPATH": str(root / "src")},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "patched-on-resolve"


def test_lazy_profile_and_guide_routes_unwrap_before_response_validation(root, monkeypatch):
    from fastapi.testclient import TestClient
    from baloot_platform.service import api

    monkeypatch.setenv("BALOOT_API_KEY", "lazy-profile-test-key")
    admin_headers = {
        "x-api-key": "lazy-profile-test-key",
        "x-baloot-role": "admin",
        "x-baloot-subject-id": "ADMIN-LAZY",
    }
    with TestClient(api.app) as client:
        guide = client.get("/api/v1/engine-guide")
        assert guide.status_code == 200, guide.text
        assert guide.json() == api.ENGINE_GUIDE

        guide_page = client.get("/guide")
        assert guide_page.status_code == 200, guide_page.text
        assert api.ENGINE_GUIDE["guideHash"] in guide_page.text

        foundry_profile = client.get("/api/v2/foundry-profile", headers=admin_headers)
        assert foundry_profile.status_code == 200, foundry_profile.text
        assert foundry_profile.json()["rulesHash"] == api.FOUNDRY_PROFILE["rulesHash"]
