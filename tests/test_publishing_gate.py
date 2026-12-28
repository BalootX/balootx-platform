from base64 import b64encode
from dataclasses import replace
from datetime import datetime, timedelta
from functools import lru_cache
from hashlib import sha256
import json
import os
from pathlib import Path
from subprocess import TimeoutExpired
from types import SimpleNamespace

import pytest

from baloot_platform.publishing.gate import CommandStandingGate, GateClockWitness, GateReplySchema, GateRequest
from baloot_platform.publishing.gate import GateUncertain


def standing_gate(exchange, schema, witness, *, clock_tolerance_seconds=0):
    return CommandStandingGate(exchange, schema, witness, clock_tolerance_seconds=clock_tolerance_seconds)


def wire(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode("ascii") + b"\n"


def bind_audit_row(response, **changes):
    row = response["decision"]["auditRow"]
    row.update(changes)
    raw = wire(row)
    digest = sha256(raw).hexdigest()
    response["audit"].update(
        bytes_b64=b64encode(raw).decode("ascii"),
        sha256=digest,
        record_name=f"{digest}-{row['auditAttemptId']}.json",
    )


@lru_cache(maxsize=1)
def cases():
    payload = (Path(__file__).parent / "fixtures/publishing/custody-wire-v1.golden.json").read_bytes()
    assert sha256(payload).hexdigest() == "39f9e8197b88dcee7c6e9291c82a1a37a615cc09c3aae928b97a03288f6d712e"
    return json.loads(payload)["cases"]


@lru_cache(maxsize=2)
def gate_schema(*, validate_stamp=True):
    path = os.environ.get("BALOOT_TEST_CUSTODY_WIRE_SCHEMA")
    if path and validate_stamp:
        return GateReplySchema(Path(path).read_bytes(), os.environ["BALOOT_TEST_CUSTODY_WIRE_SCHEMA_SHA256"])

    def closed(properties, required=None):
        return {
            "type": "object", "properties": properties, "required": list(properties) if required is None else required,
            "additionalProperties": False,
        }

    def nullable(schema):
        return {"anyOf": [schema, {"type": "null"}]}

    text = {"type": "string"}
    utc_seconds = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    utc = {"type": "string", "pattern": utc_seconds + r"\.[0-9]{6}Z$"}
    audit_utc = {"type": "string", "pattern": utc_seconds + r"\.(?:[0-9]{3}|[0-9]{6})Z$"}
    count = {"type": "integer", "minimum": 0}
    digest = {"type": "string", "pattern": r"^[0-9a-f]{64}$"}
    post_id = {"type": "string", "pattern": r"^[0-9]{19}$"}
    gate_decision = {"enum": ["RELEASED", "NEVER_POST", "AUDIT_STATE_UNCERTAIN"]}
    reasons = {"type": "array", "items": text}
    release_row = closed({
        **dict.fromkeys((
            "canonicalLedgerSha256", "captionSha256", "evidenceExpectedSha256", "gateScriptSha256",
            "ledgerReadbackSha256", "mp4Sha256", "policySha256",
        ), digest),
        "schemaVersion": {"type": "integer"}, "dryRun": {"type": "boolean"}, "decision": gate_decision,
        "reasons": reasons, "evidenceScope": text, "auditAttemptId": {"type": "string", "pattern": r"^[0-9a-f]{32}$"},
        "inputSha256": {"type": "object", "additionalProperties": digest},
        "packetId": {"type": "string", "pattern": r"^[0-9]{4}-[0-9]{9}-[0-9]{2}$"},
        "slotUtc": {"type": "string", "pattern": utc_seconds + "Z$"},
        "stampUtc": audit_utc if validate_stamp else text,
        "studioObservedAtUtc": utc, "studioPostId": post_id, "predecessorId": post_id,
    })
    decision = closed({
        "decision": gate_decision, "reasons": reasons,
        "auditRow": {"anyOf": [release_row, {"const": {}}]},
    })
    audit = closed({
        "attempt_id": nullable(text), "record_name": nullable(text), "sha256": nullable(text),
        "record_count": count, "pending_count": count, "bytes_b64": nullable(text),
    })
    timing = closed({
        "studio_observed_at_utc": utc, "tower_arrived_utc": utc, "tower_response_utc": nullable(utc),
        "tower_reserved_utc": nullable(utc), "tower_launch_utc": nullable(utc),
        "tower_child_exit_utc": nullable(utc), "tower_audit_read_utc": nullable(utc),
        "tower_elapsed_us": nullable(count), "tower_observation_age_us": nullable({"type": "integer"}),
    }, ["studio_observed_at_utc", "tower_arrived_utc", "tower_response_utc"])
    payload = wire({"$defs": {
        f"{operation}_reply": closed({
            "schema_version": {"const": 1}, "operation": {"const": operation},
            "invocation_sha256": nullable(text), "gate_exit_status": nullable(count),
            "decision": nullable(decision), "audit": nullable(audit), "hold_reason": nullable(text),
            "timing": nullable(timing),
        }) for operation in ("gate_invoke", "gate_readback")
    }})
    return GateReplySchema(payload, sha256(payload).hexdigest())


def original(name="gate_released"):
    request = json.loads(cases()[name]["stdin"])
    assert request.pop("operation") == "gate_invoke" and request.pop("schema_version") == 1
    return GateRequest(**request)


def sample(request, elapsed, *, monotonic=None, basis="synthetic-clock"):
    return SimpleNamespace(
        utc=datetime.fromisoformat(request.studio_observed_at_utc) + timedelta(microseconds=elapsed),
        monotonic=timedelta(microseconds=elapsed if monotonic is None else monotonic),
        continuity_id=basis,
    )


def use_case(case, status=None, response=None):
    def exchange(raw, timeout):
        assert raw == case["stdin"].encode("ascii")
        return SimpleNamespace(
            exit_status=case["exit"] if status is None else status,
            stdout=case["stdout"].encode("ascii") if response is None else response,
        )
    return exchange


def invoke(gate, request, sending=500_000, received=2_000_000):
    samples = iter((sample(request, sending), sample(request, received)))
    return gate._invoke_reserved(request, clock=lambda: next(samples), reservation_verified=lambda: True)


@pytest.mark.parametrize(("name", "expected"), [
    ("gate_released", "ADMITTED"), ("gate_completed_readback", "EVIDENCE_ONLY"), ("gate_duplicate", "EVIDENCE_ONLY"),
    ("gate_held_readback", "EVIDENCE_ONLY"), ("gate_hold", "REFUSED"), ("gate_pending_readback", "UNCERTAIN"),
    ("gate_unknown", "UNCERTAIN"), ("gate_absent", "ABSENT"), ("gate_finalized_refusal", "UNCERTAIN"),
    ("gate_finalized_refusal_readback", "EVIDENCE_ONLY"), ("gate_pending_conflict", "UNCERTAIN"),
])
def test_gate_writer_golden_replies(name, expected):
    case = cases()[name]
    gate = standing_gate(use_case(case), gate_schema(), lambda request: GateClockWitness(sample(request, 0), 0, 0, 0))
    request = json.loads(case["stdin"])
    if request["operation"] == "gate_invoke":
        result = invoke(gate, original(name))
    else:
        result = gate.gate_readback(request["intent_id"], request["invocation_sha256"])
    assert result.status == expected
    assert (result.admission is not None) == (expected == "ADMITTED")
    if name == "gate_pending_conflict":
        assert result.invocation_conflict and result.invocation_sha256 == original().invocation_sha256
    if name == "gate_finalized_refusal_readback":
        assert result.custody_refusal_readback and not result.settled_readback
    if name in ("gate_hold", "gate_held_readback"):
        assert result.child_timing is not None
        assert result.known_nonrelease is (name == "gate_held_readback")


def test_completed_conflict_retains_original_key_when_observation_changes():
    request = replace(original(), studio_observed_at_utc="2099-01-01T09:00:01.100000Z")
    reply = json.loads(cases()["gate_duplicate"]["stdout"])
    assert request.studio_observed_at_utc != reply["timing"]["studio_observed_at_utc"]
    reply.update(hold_reason="GATE_INVOCATION_CONFLICT", decision=None)
    reply["audit"].update(attempt_id=None, record_name=None, sha256=None, bytes_b64=None)

    def exchange(raw, timeout):
        assert raw == request.encode()
        return SimpleNamespace(exit_status=10, stdout=wire(reply))

    gate = standing_gate(exchange, gate_schema(), lambda candidate: GateClockWitness(sample(candidate, 0), 0, 0, 0))
    result = invoke(gate, request)
    assert result.invocation_conflict and result.invocation_sha256 == original().invocation_sha256
    assert result.admission is None and not result.settled_readback


@pytest.mark.parametrize(("field", "value"), [
    (None, None),
    ("hold_reason", "GATE_INVOCATION_PENDING"),
    ("tower_launch_utc", "2099-01-01T09:00:02.000000Z"),
    ("tower_child_exit_utc", "2099-01-01T09:00:02.000000Z"),
    ("tower_audit_read_utc", "2099-01-01T09:00:02.000000Z"),
    ("tower_reserved_utc", None),
    ("tower_response_utc", "2099-01-01T09:00:01.999999Z"),
])
def test_only_bound_finalized_prechild_refusal_is_terminal_evidence(field, value):
    case = cases()["gate_held_readback"]
    response = json.loads(case["stdout"])
    response.update(gate_exit_status=None, decision=None, audit=None, hold_reason="CUSTODY_GRANT_REFUSED")
    response["timing"].update(tower_launch_utc=None, tower_child_exit_utc=None, tower_audit_read_utc=None)
    if field == "hold_reason":
        response[field] = value
    elif field is not None:
        response["timing"][field] = value
    key = json.loads(case["stdin"])
    gate = standing_gate(use_case(case, response=wire(response)), gate_schema(), lambda _: None)
    if field is not None:
        with pytest.raises(GateUncertain):
            gate.gate_readback(key["intent_id"], key["invocation_sha256"])
        return
    result = gate.gate_readback(key["intent_id"], key["invocation_sha256"])
    assert result.invocation_sha256 == key["invocation_sha256"]
    assert result.known_nonrelease and result.settled_readback and result.admission is None


@pytest.mark.parametrize("field", ["tower_launch_utc", "tower_child_exit_utc", "tower_audit_read_utc"])
@pytest.mark.parametrize("readback", [False, True], ids=["invoke", "readback"])
def test_child_refusal_requires_execution_timing(field, readback):
    case = cases()["gate_held_readback" if readback else "gate_hold"]
    response = json.loads(case["stdout"])
    response["timing"][field] = None
    gate = standing_gate(
        use_case(case, response=wire(response)), gate_schema(),
        lambda request: GateClockWitness(sample(request, 0), 0, 0, 0),
    )
    with pytest.raises(GateUncertain):
        if readback:
            key = json.loads(case["stdin"])
            gate.gate_readback(key["intent_id"], key["invocation_sha256"])
        else:
            invoke(gate, original("gate_hold"))


@pytest.mark.parametrize("change", [
    "wrong-invocation", "wrong-observation", "wrong-audit-digest", "wrong-audit-filename",
    "wrong-audit-attempt", "zero-rows", "two-rows", "pending-row", "wrong-decision-row",
    "false-versus-zero", "invalid-status-type", "release-as-refusal", "wrong-refusal-invocation",
    "wrong-schema-version", "unknown-field", "empty-timing", "invalid-timing",
])
def test_gate_refuses_modified_admission_or_unbound_refusal(change):
    case = cases()["gate_released"]
    response = json.loads(case["stdout"])
    status = 0
    if change in ("wrong-invocation", "wrong-refusal-invocation"):
        if change == "wrong-refusal-invocation":
            response = json.loads(cases()["gate_hold"]["stdout"])
            status = 2
        response["invocation_sha256"] = "9" * 64
    elif change == "wrong-observation":
        response["timing"]["studio_observed_at_utc"] = "2099-01-01T09:00:00.000000Z"
    elif change in ("wrong-audit-digest", "wrong-audit-filename", "wrong-audit-attempt", "zero-rows", "two-rows", "pending-row"):
        key, value = {
            "wrong-audit-digest": ("sha256", "9" * 64), "wrong-audit-filename": ("record_name", "fixture.json"),
            "wrong-audit-attempt": ("attempt_id", "9" * 32), "zero-rows": ("record_count", 0),
            "two-rows": ("record_count", 2), "pending-row": ("pending_count", 1),
        }[change]
        response["audit"][key] = value
    elif change in ("wrong-decision-row", "false-versus-zero"):
        key, value = ("dryRun", 0) if change == "false-versus-zero" else ("studioPostId", "9" * 19)
        response["decision"]["auditRow"][key] = value
    elif change in ("invalid-status-type", "release-as-refusal"):
        status = False if change == "invalid-status-type" else 2
    elif change == "wrong-schema-version":
        response["schema_version"] = 2
    elif change == "unknown-field":
        response["extra"] = None
    elif change == "empty-timing":
        response["timing"] = {}
    else:
        response["timing"]["tower_arrived_utc"] = "invalid"
    gate = standing_gate(
        use_case(case, status=status, response=wire(response)), gate_schema(),
        lambda request: GateClockWitness(sample(request, 0), 0, 0, 0),
    )
    with pytest.raises(GateUncertain):
        invoke(gate, original())


@pytest.mark.parametrize(("field", "value"), [
    ("dryRun", True), ("dryRun", 0), ("decision", "NEVER_POST"), ("evidenceScope", "OFFLINE"),
    ("reasons", ["FIXTURE_HELD"]), ("schemaVersion", True),
])
@pytest.mark.parametrize("readback", [False, True])
def test_matching_audit_bytes_cannot_prove_a_contradictory_release(field, value, readback):
    case = cases()["gate_completed_readback" if readback else "gate_released"]
    response = json.loads(case["stdout"])
    bind_audit_row(response, **{field: value})
    gate = standing_gate(
        use_case(case, response=wire(response)), gate_schema(),
        lambda request: GateClockWitness(sample(request, 0), 0, 0, 0),
    )
    with pytest.raises(GateUncertain):
        if readback:
            key = json.loads(case["stdin"])
            gate.gate_readback(key["intent_id"], key["invocation_sha256"])
        else:
            invoke(gate, original())


@pytest.mark.parametrize(("field", "value", "accepted"), [
    (None, None, True),
    pytest.param("tower_launch_utc", "2099-01-01T09:00:01.900000Z", False, id="launch-before-arrival"),
    ("tower_arrived_utc", "2099-01-01T09:00:01.940000Z", False),
    ("tower_reserved_utc", "2099-01-01T09:00:01.960000Z", False),
    ("tower_reserved_utc", None, False),
    ("tower_launch_utc", "2099-01-01T09:00:02.000999Z", True),
    ("tower_launch_utc", "2099-01-01T09:00:02.001000Z", False),
    ("tower_launch_utc", "2099-01-01T09:00:02.150000Z", False),
    ("tower_child_exit_utc", "2099-01-01T09:00:02.300000Z", False),
    ("tower_audit_read_utc", "2099-01-01T09:00:02.050000Z", False),
    ("tower_audit_read_utc", "2099-01-01T09:00:02.300000Z", False),
    ("tower_child_exit_utc", None, False),
    ("stampUtc", "2099-01-01T09:00:02.150Z", False),
])
def test_release_requires_causal_tower_timing(field, value, accepted):
    case = cases()["gate_released"]
    response = json.loads(case["stdout"])
    response["timing"].update(
        tower_arrived_utc="2099-01-01T09:00:01.920000Z",
        tower_reserved_utc="2099-01-01T09:00:01.930000Z",
        tower_launch_utc="2099-01-01T09:00:01.950000Z",
        tower_child_exit_utc="2099-01-01T09:00:02.100000Z",
        tower_audit_read_utc="2099-01-01T09:00:02.200000Z",
        tower_response_utc="2099-01-01T09:00:02.250000Z",
        tower_elapsed_us=330_000,
    )
    bind_audit_row(response, stampUtc=value if field == "stampUtc" else "2099-01-01T09:00:02.000Z")
    if field is not None and field != "stampUtc":
        response["timing"][field] = value
    gate = standing_gate(
        use_case(case, response=wire(response)), gate_schema(),
        lambda request: GateClockWitness(sample(request, 0), 0, 0, 0),
    )
    if accepted:
        assert invoke(gate, original()).admission is not None
    else:
        with pytest.raises(GateUncertain):
            invoke(gate, original())


@pytest.mark.parametrize("stamp", [
    "2099-01-01T09:00:02Z", "2099-01-01T09:00:02.0Z", "2099-01-01T09:00:02.0000Z",
    pytest.param("2099-01-01T09:00:02.0000009Z", id="over-precise"), "2099-01-01T09:00:02.000+00:00",
])
def test_audit_stamp_is_validated_before_time_conversion(stamp):
    case = cases()["gate_released"]
    response = json.loads(case["stdout"])
    bind_audit_row(response, stampUtc=stamp)
    # Relax the fixture's format check so this test reaches the production clock parser.
    gate = standing_gate(
        use_case(case, response=wire(response)), gate_schema(validate_stamp=False),
        lambda request: GateClockWitness(sample(request, 0), 0, 0, 0),
    )
    with pytest.raises(GateUncertain):
        invoke(gate, original())


def test_microsecond_audit_stamp_cannot_use_millisecond_truncation():
    case = cases()["gate_released"]
    response = json.loads(case["stdout"])
    response["timing"].update(
        tower_launch_utc="2099-01-01T09:00:02.000001Z",
        tower_child_exit_utc="2099-01-01T09:00:02.000002Z",
        tower_audit_read_utc="2099-01-01T09:00:02.000003Z",
        tower_response_utc="2099-01-01T09:00:02.000004Z",
    )
    gate = standing_gate(
        use_case(case, response=wire(response)), gate_schema(),
        lambda request: GateClockWitness(sample(request, 0), 0, 0, 0),
    )
    with pytest.raises(GateUncertain):
        invoke(gate, original())


@pytest.mark.parametrize(("wall", "mono", "basis", "offset", "accepted"), [
    (20_000_000, 20_000_000, "synthetic-clock", 0, True),
    (500_000, 500_000, "synthetic-clock", 750_000, True),
    (20_000_001, 20_000_000, "synthetic-clock", 0, False),
    (20_000_000, 20_000_001, "synthetic-clock", 0, False),
    (2_000_000, 2_000_000, "other-clock", 0, False),
    (2_000_000, 2_000_000, "synthetic-clock", 2_000_000, False),
])
def test_original_invoke_requires_qualified_wall_monotonic_and_tower_bounds(wall, mono, basis, offset, accepted):
    request = original()
    samples = iter((sample(request, 100_000), sample(request, wall, monotonic=mono, basis=basis)))

    def exchange(raw, timeout):
        assert timeout == pytest.approx(19.9)
        return use_case(cases()["gate_released"])(raw, timeout)

    gate = standing_gate(
        exchange, gate_schema(), lambda _: GateClockWitness(sample(request, 0), offset, offset, 1),
    )
    if accepted:
        result = gate._invoke_reserved(request, clock=lambda: next(samples), reservation_verified=lambda: True)
        assert result.admission.verified_at_pc_utc == sample(request, wall).utc.isoformat().replace("+00:00", "Z")
    else:
        with pytest.raises(GateUncertain):
            gate._invoke_reserved(request, clock=lambda: next(samples), reservation_verified=lambda: True)


@pytest.mark.parametrize("name", ["gate_released", "gate_hold"], ids=["admitted", "child-refused"])
def test_invoke_rejects_tower_elapsed_longer_than_pc_transport(monkeypatch, name):
    request = original(name)
    case = cases()[name]
    gate = standing_gate(
        use_case(case), gate_schema(), lambda _: GateClockWitness(sample(request, 0), 0, 0, 0),
    )
    healthy = invoke(gate, request, sending=950_000, received=1_050_000)
    assert healthy.status in ("ADMITTED", "REFUSED")
    original_exchange = gate._exchange

    def exchange(_self, *args):
        result = original_exchange(*args)
        return replace(result, timing=replace(result.timing, elapsed_us=500_000))

    monkeypatch.setattr(CommandStandingGate, "_exchange", exchange)
    with pytest.raises(GateUncertain) as error:
        invoke(gate, request, sending=950_000, received=1_050_000)
    assert isinstance(error.value.__cause__, ValueError)
    assert str(error.value.__cause__) == "standing gate Tower elapsed time exceeds qualified PC transport"


def test_invoke_rejects_unverified_pc_transport_monotonic_interval():
    request = original()
    gate = standing_gate(
        use_case(cases()["gate_released"]), gate_schema(),
        lambda _: GateClockWitness(sample(request, 0), 0, 0, 1),
    )
    def invoke_with_samples(sending, received, sending_monotonic, received_monotonic):
        samples = iter((
            sample(request, sending, monotonic=sending_monotonic),
            sample(request, received, monotonic=received_monotonic),
        ))
        return gate._invoke_reserved(request, clock=lambda: next(samples), reservation_verified=lambda: True)

    healthy = invoke_with_samples(500_000, 2_000_000, 500_000, 2_000_001)
    assert healthy.status == "ADMITTED"
    with pytest.raises(GateUncertain) as error:
        invoke_with_samples(500_000, 2_000_001, 500_001, 2_000_000)
    assert isinstance(error.value.__cause__, ValueError)
    assert str(error.value.__cause__) == "standing gate PC transport monotonic interval is unverified"


def test_historical_release_readback_rejects_stamp_outside_slot():
    case = cases()["gate_completed_readback"]
    response = json.loads(case["stdout"])
    bind_audit_row(response, stampUtc="2099-01-01T09:01:00.000000Z")
    key = json.loads(case["stdin"])
    gate = standing_gate(use_case(case, response=wire(response)), gate_schema(), lambda _: None)
    with pytest.raises(GateUncertain):
        gate.gate_readback(key["intent_id"], key["invocation_sha256"])


@pytest.mark.parametrize(("name", "stamps"), [
    pytest.param("gate_released", {
        "tower_arrived_utc": "2099-01-01T09:00:00.800000Z",
        "tower_reserved_utc": "2099-01-01T09:00:00.850000Z",
        "tower_launch_utc": "2099-01-01T09:00:00.900000Z",
    }, id="release-before-observation"),
    pytest.param("gate_hold", {
        key: "2099-01-01T09:00:00.900000Z"
        for key in (
            "tower_arrived_utc", "tower_reserved_utc", "tower_launch_utc", "tower_child_exit_utc",
            "tower_audit_read_utc", "tower_response_utc",
        )
    }, id="refusal-before-observation"),
    pytest.param("gate_released", {
        "tower_arrived_utc": "2099-01-01T09:00:01.250000Z",
        "tower_reserved_utc": "2099-01-01T09:00:01.300000Z",
        "tower_launch_utc": "2099-01-01T09:00:01.350000Z",
    }, id="release-before-send"),
    pytest.param("gate_hold", {
        "tower_response_utc": "2099-01-01T09:00:03.000001Z",
    }, id="refusal-after-receive"),
])
def test_terminal_invoke_binds_tower_timing_to_transport(name, stamps):
    case = cases()[name]
    response = json.loads(case["stdout"])
    response["timing"].update(stamps)
    gate = standing_gate(
        use_case(case, response=wire(response)), gate_schema(),
        lambda request: GateClockWitness(sample(request, 0), 0, 0, 0),
    )
    with pytest.raises(GateUncertain):
        invoke(gate, original(name))


@pytest.mark.parametrize("name", ["gate_released", "gate_hold"])
@pytest.mark.parametrize(("tolerance", "accepted"), [(0, False), (0.2, True)])
def test_original_terminal_reply_requires_qualified_tower_elapsed(name, tolerance, accepted):
    case = cases()[name]
    response = json.loads(case["stdout"])
    span_end = "tower_child_exit_utc" if name == "gate_released" else "tower_response_utc"
    response["timing"][span_end] = "2099-01-01T09:00:02.200000Z"
    if name == "gate_released":
        response["timing"]["tower_response_utc"] = "2099-01-01T09:00:02.200000Z"
        response["timing"]["tower_audit_read_utc"] = "2099-01-01T09:00:02.200000Z"
    gate = standing_gate(
        use_case(case, response=wire(response)), gate_schema(),
        lambda request: GateClockWitness(sample(request, 0), 0, 0, 0),
        clock_tolerance_seconds=tolerance,
    )
    if accepted:
        result = invoke(gate, original(name))
        assert result.status == ("ADMITTED" if name == "gate_released" else "REFUSED")
        assert result.timing.observed_at_utc == sample(original(name), 0).utc
        assert result.timing.elapsed_us == 0
        assert result.timing.responded_at_utc - result.timing.arrived_at_utc == timedelta(milliseconds=200)
    else:
        with pytest.raises(GateUncertain):
            invoke(gate, original(name))


@pytest.mark.parametrize("kind", ["release", "child-refusal", "prechild-refusal"])
@pytest.mark.parametrize("window", ["before-observation", "after-window"])
def test_historical_terminal_reply_requires_original_observation_window(kind, window):
    case = cases()["gate_completed_readback" if kind == "release" else "gate_held_readback"]
    response = json.loads(case["stdout"])
    stamp = (
        "2099-01-01T09:00:00.900000Z" if window == "before-observation" else "2099-01-01T09:00:21.000001Z"
    )
    timing = response["timing"]
    for field in ("tower_arrived_utc", "tower_reserved_utc", "tower_launch_utc", "tower_child_exit_utc",
                  "tower_audit_read_utc", "tower_response_utc"):
        timing[field] = stamp
    if kind == "release":
        bind_audit_row(response, stampUtc=stamp)
    if kind == "prechild-refusal":
        response.update(gate_exit_status=None, decision=None, audit=None, hold_reason="CUSTODY_GRANT_REFUSED")
        timing.update(tower_launch_utc=None, tower_child_exit_utc=None, tower_audit_read_utc=None)
    gate = standing_gate(use_case(case, response=wire(response)), gate_schema(), lambda _: None)
    key = json.loads(case["stdin"])
    with pytest.raises(GateUncertain):
        gate.gate_readback(key["intent_id"], key["invocation_sha256"])


def test_unreserved_or_expired_invoke_cannot_send():
    request = original()
    gate = standing_gate(
        lambda *_: pytest.fail("unexpected side effect"), gate_schema(),
        lambda _: GateClockWitness(sample(request, 0), 0, 0, 0),
    )
    with pytest.raises(GateUncertain, match="reservation"):
        gate._invoke_reserved(request, clock=lambda: sample(request, 0), reservation_verified=lambda: False)
    with pytest.raises(GateUncertain, match="before send"):
        gate._invoke_reserved(request, clock=lambda: sample(request, 20_000_000), reservation_verified=lambda: True)


def test_timeout_keeps_original_digest_and_never_returns_admission():
    def exchange(*_):
        raise TimeoutExpired("fixture-gate", 1)

    request = original()
    gate = standing_gate(exchange, gate_schema(), lambda _: GateClockWitness(sample(request, 0), 0, 0, 0))
    result = invoke(gate, request)
    assert result.status == "UNCERTAIN" and result.invocation_sha256 == request.invocation_sha256
    assert result.admission is None


def test_gate_reply_schema_refuses_wrong_seal():
    with pytest.raises(ValueError, match="schema pin"):
        GateReplySchema(gate_schema().payload, "0" * 64)


@pytest.mark.parametrize("stamp", [
    "2099-01-01T09:00:00Z", "2099-01-01T09:00:00.12345Z",
    "2099-01-01T09:00:00.1234567Z", "2099-01-01T09:00:00.123456+00:00",
])
def test_gate_requires_canonical_six_digit_observation(stamp):
    with pytest.raises(ValueError):
        replace(original(), studio_observed_at_utc=stamp)
