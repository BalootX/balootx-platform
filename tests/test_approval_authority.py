import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from hashlib import sha256
from inspect import signature

import pytest

from baloot_platform.publishing.approval_authority import (
    ApprovalHold,
    ApprovalProof,
    AuthorityRead,
    SealedApprovalAuthority,
    dispatch_with_current_approval,
    verify_current_approval,
    verify_historical_approval,
)
from baloot_platform.publishing.contracts import SlotHandoff, derive_intent_id


_SCOPE = {
    "account_binding_sha256": "a" * 64,
    "day_pack_sha256": "b" * 64,
    "packet_id": "2031-000000001-01",
    "clip_sha256": "c" * 64,
    "caption_sha256": "d" * 64,
    "slot_utc": "2031-03-04T12:00:00Z",
}
_APPROVED_AT = "2031-03-04T10:00:00Z"
_WITHDRAWN_AT = "2031-03-04T11:00:00Z"
_NOW = datetime.fromisoformat(_SCOPE["slot_utc"])


def _event(**overrides):
    return {
        **_SCOPE,
        "decision": "approved",
        "at_utc": _APPROVED_AT,
        "actor": "fixture actor",
        "reason": "synthetic recording",
        **overrides,
    }


def _revision(*entries, previous_sha256=None, schema_version=1):
    return json.dumps({
        "schema_version": schema_version,
        "previous_sha256": previous_sha256,
        "entries": entries,
    }).encode()


def _seal(*revisions):
    return SealedApprovalAuthority(sha256(revisions[-1]).hexdigest(), revisions)


def _handoff(pin, **overrides):
    scope = {**_SCOPE, **overrides}
    deadline = datetime.fromisoformat(scope["slot_utc"]) + timedelta(seconds=120)
    return SlotHandoff(
        **scope,
        schema_version=1,
        deadline_utc=deadline.strftime("%Y-%m-%dT%H:%M:%SZ"),
        gate_decision="RELEASED",
        gate_audit_row_id="1" * 32,
        gate_audit_sha256="e" * 64,
        approval_authority_sha256=pin,
        intent_id=derive_intent_id(scope["account_binding_sha256"], scope["slot_utc"]),
    )


@dataclass
class SyntheticCustody:
    authority: SealedApprovalAuthority | None
    read_at: datetime = _NOW
    unavailable: bool = False
    before_read: Callable[[], None] | None = None
    reads: int = 0

    def read_current(self):
        self.reads += 1
        if self.before_read is not None:
            self.before_read()
        if self.unavailable:
            raise TimeoutError("synthetic custody timeout")
        if self.authority is not None:
            return AuthorityRead(self.authority, self.read_at)
        return None


@pytest.fixture
def approved():
    return _seal(_revision(_event()))


@pytest.fixture
def withdrawn(approved):
    return _seal(
        *approved.revisions,
        _revision(
            _event(decision="withdrawn", at_utc=_WITHDRAWN_AT),
            previous_sha256=approved.head_sha256,
        ),
    )


def _arguments(approved, source):
    return {"source": source, "grant_authority_sha256": approved.head_sha256, "clock": lambda: _NOW}


def test_fresh_approval_at_intake_and_dispatch(approved):
    source = SyntheticCustody(approved, read_at=_NOW - timedelta(seconds=60))
    handoff = _handoff(approved.head_sha256)
    intake = replace(handoff, gate_decision="NOT_RUN", gate_audit_row_id=None, gate_audit_sha256=None)
    arguments = _arguments(approved, source)
    assert verify_current_approval(intake, **arguments) == ApprovalProof(
        approved.head_sha256, source.read_at
    )
    source.read_at = _NOW
    dispatched = []
    assert dispatch_with_current_approval(handoff, **arguments, dispatch=dispatched.append) is None
    assert dispatched == [ApprovalProof(approved.head_sha256, _NOW)]
    assert source.reads == 2


def test_replaying_a_withdrawn_receipt_holds_even_with_the_new_pin(approved, withdrawn):
    source = SyntheticCustody(withdrawn)
    assert verify_current_approval(
        _handoff(approved.head_sha256), **_arguments(approved, source)
    ) is ApprovalHold.AUTHORITY_REVISION_MISMATCH
    assert verify_current_approval(
        _handoff(withdrawn.head_sha256), **_arguments(withdrawn, source)
    ) is ApprovalHold.APPROVAL_WITHDRAWN


@pytest.mark.parametrize(("gate_decision", "audit_row_id"), [
    ("NEVER_POST", None),
    ("NOT_RUN", None),
    ("AUDIT_STATE_UNCERTAIN", "2" * 32),
])
def test_dispatch_requires_released_gate_even_with_current_approval(
    approved, gate_decision, audit_row_id
):
    handoff = replace(
        _handoff(approved.head_sha256),
        gate_decision=gate_decision,
        gate_audit_row_id=audit_row_id,
        gate_audit_sha256=None,
    )
    source = SyntheticCustody(approved)
    arguments = _arguments(approved, source)
    assert isinstance(verify_current_approval(handoff, **arguments), ApprovalProof)

    dispatched = []
    assert dispatch_with_current_approval(
        handoff, **arguments, dispatch=dispatched.append
    ) is ApprovalHold.GATE_NOT_RELEASED
    assert not dispatched


def test_same_revision_withdrawal_invalidates_entire_authority():
    other_packet = "2031-000000001-02"
    revision = _revision(
        _event(packet_id=other_packet),
        _event(),
        _event(decision="withdrawn", at_utc=_WITHDRAWN_AT),
    )
    authority = _seal(revision)
    arguments = _arguments(authority, SyntheticCustody(authority))
    dispatched = []
    for packet_id in (other_packet, _SCOPE["packet_id"]):
        handoff = _handoff(authority.head_sha256, packet_id=packet_id)
        assert verify_current_approval(handoff, **arguments) is ApprovalHold.AUTHORITY_INVALID
        assert dispatch_with_current_approval(
            handoff, **arguments, dispatch=dispatched.append
        ) is ApprovalHold.AUTHORITY_INVALID
    assert not dispatched


def test_replayed_revision_bytes_cannot_satisfy_the_current_pin(approved, withdrawn):
    replay = replace(withdrawn, revisions=approved.revisions)
    assert verify_current_approval(
        _handoff(withdrawn.head_sha256), **_arguments(withdrawn, SyntheticCustody(replay))
    ) is ApprovalHold.AUTHORITY_REVISION_MISMATCH


@pytest.mark.parametrize("change", ["grant", "custody", "empty", "service", "missing", "offline"])
def test_missing_authority_inputs_hold(approved, change):
    source = SyntheticCustody(approved)
    arguments = _arguments(approved, source)
    expected = ApprovalHold.AUTHORITY_UNAVAILABLE
    if change == "grant":
        arguments["grant_authority_sha256"] = None
        expected = ApprovalHold.AUTHORITY_PIN_MISSING
    elif change == "custody":
        source.authority = replace(approved, head_sha256=None)
        expected = ApprovalHold.AUTHORITY_PIN_MISSING
    elif change == "empty":
        source.authority = replace(approved, revisions=())
        expected = ApprovalHold.AUTHORITY_INVALID
    elif change == "service":
        arguments["source"] = None
    elif change == "missing":
        source.authority = None
    else:
        source.unavailable = True
    assert verify_current_approval(_handoff(approved.head_sha256), **arguments) is expected


def test_grant_pin_must_match_even_when_packet_and_custody_agree(approved):
    assert verify_current_approval(
        _handoff(approved.head_sha256),
        source=SyntheticCustody(approved),
        grant_authority_sha256="f" * 64,
        clock=lambda: _NOW,
    ) is ApprovalHold.AUTHORITY_REVISION_MISMATCH


def test_no_entry_for_scope_holds():
    authority = _seal(_revision())
    assert verify_current_approval(
        _handoff(authority.head_sha256), **_arguments(authority, SyntheticCustody(authority))
    ) is ApprovalHold.APPROVAL_MISSING


@pytest.mark.parametrize(("field", "other"), [
    ("account_binding_sha256", "f" * 64),
    ("day_pack_sha256", "f" * 64),
    ("packet_id", "2031-000000001-02"),
    ("clip_sha256", "f" * 64),
    ("caption_sha256", "f" * 64),
    ("slot_utc", "2031-03-04T14:00:00Z"),
])
def test_each_approval_scope_field_must_match(approved, field, other):
    assert verify_current_approval(
        _handoff(approved.head_sha256, **{field: other}),
        **_arguments(approved, SyntheticCustody(approved)),
    ) is ApprovalHold.APPROVAL_MISSING


@pytest.mark.parametrize("raw", [
    b"\xff",
    b'{"schema_version":1,"schema_version":1,"previous_sha256":null,"entries":[]}',
    _revision(_event(), schema_version=True),
    _revision(_event(), schema_version=2),
    _revision(_event(), previous_sha256="f" * 64),
    _revision(_event(), _event()),
    _revision(_event(decision="unknown")),
    _revision(_event(decision="withdrawn", at_utc=_WITHDRAWN_AT)),
    _revision(_event(), _event(decision="withdrawn", at_utc=_APPROVED_AT)),
    _revision(_event(), _event(decision="withdrawn", at_utc=_WITHDRAWN_AT), _event(at_utc=_WITHDRAWN_AT)),
    _revision(_event(clip_sha256="A" * 64)),
    _revision(_event(packet_id="synthetic/invalid")),
    _revision(_event(slot_utc="2031-02-30T12:00:00Z")),
    _revision(_event(at_utc="2031-03-04T10:00:00+00:00")),
    _revision(_event(at_utc="2031-03-04T12:00:01Z")),
    _revision(_event(actor=" ")),
    _revision(_event(reason=None)),
    _revision(_event(extra="unexpected")),
], ids=[
    "non-utf8", "duplicate-key", "boolean-version", "unknown-version", "broken-chain",
    "duplicate-approval", "unknown-decision", "orphan-withdrawal", "same-instant", "restored-withdrawal",
    "uppercase-digest", "malformed-packet", "invalid-date", "offset-date", "future-event",
    "empty-actor", "null-reason", "extra-field",
])
def test_invalid_or_ambiguous_authority_holds(raw):
    authority = _seal(raw)
    assert verify_current_approval(
        _handoff(authority.head_sha256), **_arguments(authority, SyntheticCustody(authority))
    ) is ApprovalHold.AUTHORITY_INVALID


@pytest.mark.parametrize("read_at", [
    _NOW - timedelta(seconds=60, microseconds=1),
    _NOW + timedelta(microseconds=1),
    _NOW.replace(tzinfo=None),
])
def test_stale_future_or_unzoned_custody_readback_holds(approved, read_at):
    assert verify_current_approval(
        _handoff(approved.head_sha256), **_arguments(approved, SyntheticCustody(approved, read_at))
    ) is ApprovalHold.AUTHORITY_STALE


@pytest.mark.parametrize("change", ["after_intake", "at_edge_read", "custody_unavailable"])
def test_final_guard_holds_changes_since_intake(approved, withdrawn, change):
    source = SyntheticCustody(approved)
    handoff = _handoff(approved.head_sha256)
    arguments = _arguments(approved, source)
    assert isinstance(verify_current_approval(handoff, **arguments), ApprovalProof)
    expected = ApprovalHold.AUTHORITY_REVISION_MISMATCH
    if change == "after_intake":
        source.authority = withdrawn
    elif change == "at_edge_read":
        source.before_read = lambda: setattr(source, "authority", withdrawn)
    else:
        source.unavailable = True
        expected = ApprovalHold.AUTHORITY_UNAVAILABLE
    dispatched = []
    assert dispatch_with_current_approval(handoff, **arguments, dispatch=dispatched.append) is expected
    assert not dispatched
    assert source.reads == 2


def test_dispatch_failure_propagates_with_the_edge_proof(approved):
    source = SyntheticCustody(approved)
    proofs = []

    def lose_acknowledgment(proof):
        proofs.append(proof)
        raise TimeoutError("synthetic lost acknowledgement")

    with pytest.raises(TimeoutError, match="lost acknowledgement"):
        dispatch_with_current_approval(
            _handoff(approved.head_sha256), **_arguments(approved, source), dispatch=lose_acknowledgment
        )
    assert proofs == [ApprovalProof(approved.head_sha256, _NOW)]
    assert source.reads == 1


def test_edge_proof_identifies_read_before_later_withdrawal(approved, withdrawn):
    source = SyntheticCustody(approved)
    handoff = _handoff(approved.head_sha256)
    arguments = _arguments(approved, source)

    def commit_withdrawal_after_edge_read(proof):
        source.authority = withdrawn
        return proof

    assert dispatch_with_current_approval(
        handoff, **arguments, dispatch=commit_withdrawal_after_edge_read
    ) == ApprovalProof(approved.head_sha256, _NOW)
    assert verify_current_approval(handoff, **arguments) is ApprovalHold.AUTHORITY_REVISION_MISMATCH


def test_historical_replay_uses_original_authority_and_has_no_dispatch(approved, withdrawn):
    handoff = _handoff(approved.head_sha256)
    original_time = datetime.fromisoformat("2031-03-04T10:30:00Z")
    replay = verify_historical_approval(
        handoff, archive=approved, grant_authority_sha256=approved.head_sha256,
        evaluated_at_utc=original_time,
    )
    assert replay.hold is None
    assert replay.posting_enabled is False
    assert set(signature(verify_historical_approval).parameters) == {
        "handoff", "archive", "grant_authority_sha256", "evaluated_at_utc",
    }
    assert verify_historical_approval(
        handoff, archive=withdrawn, grant_authority_sha256=approved.head_sha256,
        evaluated_at_utc=original_time,
    ).hold is ApprovalHold.AUTHORITY_REVISION_MISMATCH
    assert verify_current_approval(
        handoff, **_arguments(approved, SyntheticCustody(withdrawn))
    ) is ApprovalHold.AUTHORITY_REVISION_MISMATCH
