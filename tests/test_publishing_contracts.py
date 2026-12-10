from dataclasses import FrozenInstanceError, replace
import json
import tomllib

import pytest

from baloot_platform.publishing import cutoff_guard
from baloot_platform.publishing.contracts import SlotHandoff, derive_intent_id


@pytest.fixture
def released_slot():
    return {
        "schema_version": 1,
        "slot_utc": "2030-01-01T23:59:30Z",
        "deadline_utc": "2030-01-02T00:01:30Z",
        "account_binding_sha256": "a" * 64,
        "day_pack_sha256": "b" * 64,
        "packet_id": "2030-000000001-01",
        "clip_sha256": "c" * 64,
        "caption_sha256": "d" * 64,
        "gate_decision": "RELEASED",
        "gate_audit_row_id": "e" * 32,
        "gate_audit_sha256": "f" * 64,
        "approval_authority_sha256": "1" * 64,
        "intent_id": "c16b79b8f7c88158aa01e6757fa4af30a4a180d43805ec9330b65106f0892058",
    }


def test_canonical_round_trip_and_stable_intent(released_slot):
    handoff = SlotHandoff.from_json(json.dumps(released_slot))
    assert handoff == SlotHandoff(**released_slot) == SlotHandoff.from_json(handoff.to_json())
    assert json.loads(handoff.to_json()) == released_slot
    assert handoff.intent_id == derive_intent_id(handoff.account_binding_sha256, handoff.slot_utc)
    assert replace(handoff, packet_id="2030-000000002-02").intent_id == handoff.intent_id
    with pytest.raises(FrozenInstanceError):
        handoff.packet_id = "2030-000000002-02"


def test_requires_every_wire_member_and_rejects_duplicate_keys(released_slot):
    for field in released_slot:
        incomplete = dict(released_slot)
        del incomplete[field]
        with pytest.raises(ValueError, match="field set"):
            SlotHandoff.from_json(json.dumps(incomplete))
    with pytest.raises(ValueError, match="field set"):
        SlotHandoff.from_json(json.dumps(dict(released_slot, alternate_deadline=None)))
    payload = json.dumps(released_slot).replace('"schema_version": 1', '"schema_version": 2, "schema_version": 1')
    with pytest.raises(ValueError, match="duplicate"):
        SlotHandoff.from_json(payload)


@pytest.mark.parametrize("payload", [b"\xff", b"\xef\xbb\xbf{}", "null", "[]", "{", {}])
def test_refuses_non_utf8_or_non_object_wire_input(payload):
    with pytest.raises(ValueError):
        SlotHandoff.from_json(payload)


@pytest.mark.parametrize(("field", "value"), [
    ("schema_version", True),
    ("schema_version", 1.0),
    ("schema_version", "1"),
    ("schema_version", 2),
    ("slot_utc", "2030-01-01T23:59:30+00:00"),
    ("slot_utc", "2030-01-01T23:59:30.000Z"),
    ("slot_utc", "2030-01-01t23:59:30Z"),
    ("slot_utc", "2030-02-29T23:59:30Z"),
    ("slot_utc", "2030-01-01T23:59:60Z"),
    ("deadline_utc", "2030-01-02T00:01:31Z"),
    ("deadline_utc", "2030-01-02T00:01:29Z"),
    ("account_binding_sha256", "A" * 64),
    ("day_pack_sha256", "b" * 65),
    ("packet_id", "2030-00000001-01"),
    ("packet_id", "２０３０-000000001-01"),
    ("clip_sha256", "g" * 64),
    ("caption_sha256", None),
    ("approval_authority_sha256", 1),
    ("intent_id", "0" * 64),
    ("gate_decision", "released"),
    ("gate_decision", ["RELEASED"]),
    ("gate_audit_row_id", None),
    ("gate_audit_row_id", "E" * 32),
    ("gate_audit_sha256", None),
    ("gate_audit_sha256", "F" * 64),
])
def test_validates_constructor_and_wire_values(released_slot, field, value):
    invalid = dict(released_slot, **{field: value})
    with pytest.raises(ValueError):
        SlotHandoff(**invalid)
    with pytest.raises(ValueError):
        SlotHandoff.from_json(json.dumps(invalid))


@pytest.mark.parametrize(("decision", "row_id", "row_digest", "valid"), [
    ("NOT_RUN", None, None, True),
    ("NOT_RUN", "e" * 32, None, False),
    ("NEVER_POST", None, None, True),
    ("NEVER_POST", None, "f" * 64, False),
    ("AUDIT_STATE_UNCERTAIN", None, None, True),
    ("AUDIT_STATE_UNCERTAIN", "e" * 32, None, True),
    ("AUDIT_STATE_UNCERTAIN", "e" * 32, "f" * 64, False),
    ("AUDIT_STATE_UNCERTAIN", "g" * 32, None, False),
])
def test_gate_decision_determines_audit_fields(released_slot, decision, row_id, row_digest, valid):
    payload = json.dumps(dict(
        released_slot, gate_decision=decision, gate_audit_row_id=row_id, gate_audit_sha256=row_digest,
    ))
    if valid:
        handoff = SlotHandoff.from_json(payload)
        assert (handoff.gate_audit_row_id, handoff.gate_audit_sha256) == (row_id, row_digest)
    else:
        with pytest.raises(ValueError):
            SlotHandoff.from_json(payload)


@pytest.mark.parametrize(("packet_id", "accepted"), [
    ("2359-000000001-01", True),
    ("2359-00000000１-01", False),
])
def test_gate_hold_packet_uses_trusted_schedule_when_intake_refuses(released_slot, tmp_path, packet_id, accepted):
    # The fixture gate returns a hold for a scheduled slot. Derive the refusal
    # address before reading its output, as the protected caller does.
    trusted_key = derive_intent_id("a" * 64, "2030-01-01T23:59:30Z")
    wire = json.dumps(dict(
        released_slot, packet_id=packet_id, gate_decision="NEVER_POST",
        gate_audit_row_id=None, gate_audit_sha256=None,
    ))
    try:
        handoff = SlotHandoff.from_json(wire)
    except ValueError:
        reason = "INVALID_HANDOFF"
    else:
        assert handoff.intent_id == trusted_key
        reason = handoff.gate_decision

    receipt = tmp_path / f"{trusted_key}.json"
    receipt.write_text(json.dumps({"intent_id": trusted_key, "status": "NOT_POSTED", "reason": reason}))
    assert json.loads(receipt.read_text()) == {
        "intent_id": released_slot["intent_id"],
        "status": "NOT_POSTED",
        "reason": "NEVER_POST" if accepted else "INVALID_HANDOFF",
    }


def test_packaged_policy_accessor_reads_the_reviewed_margin(root):
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    package_data = project["tool"]["setuptools"]["package-data"]
    assert "cutoff_policy.json" in package_data["baloot_platform.publishing"]
    assert cutoff_guard.guard_admit_margin_ms() == 100


def test_shared_wire_fixture_has_valid_and_invalid_cases(root):
    fixtures = root / "tests/fixtures/publishing_cutoff_handshake"
    valid = json.loads((fixtures / "valid.json").read_text(encoding="utf-8"))

    assert valid["status"] == "READY"
    assert valid["version"] == 1
    assert valid["admit_margin_ms"] == cutoff_guard.guard_admit_margin_ms()
    assert {path.stem for path in (fixtures / "invalid").glob("*.json")} == {
        "frame-topology-changed",
        "frames-unarmed",
        "margin-over-cap",
        "margin-zero",
        "missing-field",
        "stale-control",
        "targets-unarmed",
        "touch-capable",
        "touch-emulated",
        "unknown-field",
        "wrong-deadline-digest",
    }
