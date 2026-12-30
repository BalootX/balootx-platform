from __future__ import annotations

import pytest

from baloot_platform.security.passkeys import PasskeyChallengeService


class Adapter:
    def __init__(self, sign_count: int):
        self.sign_count = sign_count

    def verify_authentication(self, payload, **kwargs):
        return {"sign_count": self.sign_count}

    def registration_options(self, **kwargs):
        return {}

    def authentication_options(self, **kwargs):
        return {}


def test_finish_authentication_preserves_zero_to_zero_and_rejects_rollback():
    adapter = Adapter(0)
    service = PasskeyChallengeService(
        rp_id="baloot.local", origin="https://baloot.local", adapter=adapter
    )
    registration = service.begin(subject_id="USR-1", purpose="register")
    service.register_verified(
        challenge=registration["challenge"], subject_id="USR-1",
        credential_id="cred-zero", public_key_cose=b"key", sign_count=0,
    )
    authentication = service.begin(subject_id="USR-1", purpose="authenticate")
    assert service.finish_authentication(
        challenge=authentication["challenge"], subject_id="USR-1",
        credential_id="cred-zero", payload={},
    ).sign_count == 0

    registration = service.begin(subject_id="USR-1", purpose="register")
    service.register_verified(
        challenge=registration["challenge"], subject_id="USR-1",
        credential_id="cred-positive", public_key_cose=b"key", sign_count=2,
    )
    authentication = service.begin(subject_id="USR-1", purpose="authenticate")
    with pytest.raises(ValueError, match="did not advance"):
        service.finish_authentication(
            challenge=authentication["challenge"], subject_id="USR-1",
            credential_id="cred-positive", payload={},
        )
