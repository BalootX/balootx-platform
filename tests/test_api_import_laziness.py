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
        api.CONTAINER._value = None


def test_lazy_container_attribute_forwards_call_arguments():
    from baloot_platform.service import api

    api.CONTAINER._value = SimpleNamespace(identity=SimpleNamespace(resolve=lambda token: (token, None)))
    try:
        assert api.IDENTITY.resolve("token") == ("token", None)
    finally:
        api.CONTAINER._value = None
