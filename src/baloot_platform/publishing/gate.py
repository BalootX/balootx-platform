"""Verify the protected standing publishing gate command boundary."""

from __future__ import annotations

from base64 import b64decode
from collections.abc import Callable
from dataclasses import InitVar, asdict, dataclass, field, replace
from datetime import datetime, timedelta
from hashlib import sha256
import json
from math import isfinite
import re
from typing import Literal, Protocol

from jsonschema import Draft202012Validator, ValidationError
from referencing import Registry

from .contracts import _PACKET_ID, _SHA256, _SLOT_WINDOW, _unique_members, derive_intent_id, parse_utc


_GATE_OBSERVATION_LIMIT = timedelta(seconds=20)
_GATE_CONFLICT = "GATE_INVOCATION_CONFLICT"
_GATE_PENDING = "GATE_INVOCATION_PENDING"
_UTC_SECONDS = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
_COMMAND_UTC = re.compile(rf"{_UTC_SECONDS}\.[0-9]{{6}}Z")
_AUDIT_UTC = re.compile(rf"{_UTC_SECONDS}\.([0-9]{{3}}|[0-9]{{6}})Z")
_MILLISECOND_TRUNCATION = timedelta(microseconds=999)


class GateUncertain(ValueError):
    """The exchange cannot prove the original gate disposition."""


class ClockReading(Protocol):
    utc: datetime
    monotonic: timedelta
    continuity_id: str


class CommandReply(Protocol):
    exit_status: int
    stdout: bytes


def _encode(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def is_digest(value: object) -> bool:
    return type(value) is str and _SHA256.fullmatch(value) is not None


def observed_time(value: str) -> datetime:
    """Read a command timestamp in canonical microsecond UTC format."""
    if not _COMMAND_UTC.fullmatch(value):
        raise ValueError("invalid command UTC timestamp")
    return datetime.fromisoformat(value)


def _audit_stamp(value: str) -> tuple[datetime, timedelta]:
    match = _AUDIT_UTC.fullmatch(value)
    if match is None:
        raise ValueError("invalid standing gate audit stamp")
    # The gate writes milliseconds. The sealed synthetic capture also uses microseconds.
    truncation = _MILLISECOND_TRUNCATION if len(match[1]) == 3 else timedelta(0)
    return datetime.fromisoformat(value), truncation


def _decode_command_line(raw: bytes) -> dict:
    value = json.loads(raw.decode("ascii"), object_pairs_hook=_unique_members)
    if type(value) is not dict or raw != _encode(value) + b"\n":
        raise ValueError("invalid canonical command response")
    return value


def _matches_release(decision: dict | None, committed_audit: bytes | None) -> bool:
    if (
        committed_audit is None or decision is None or decision.keys() != {"decision", "reasons", "auditRow"}
        or decision["decision"] != "RELEASED" or decision["reasons"] != []
    ):
        return False
    row = decision["auditRow"]
    return (
        type(row) is dict and type(row.get("schemaVersion")) is int and row["schemaVersion"] == 1
        and row.get("dryRun") is False and row.get("decision") == "RELEASED"
        and row.get("reasons") == [] and row.get("evidenceScope") == "STANDING_TIKTOK"
        and _encode(row) + b"\n" == committed_audit
    )


@dataclass(frozen=True, slots=True)
class GateTiming:
    """Original Studio/PC observation and Tower's monotonic arrival-to-response microseconds."""

    observed_at_utc: datetime
    arrived_at_utc: datetime
    responded_at_utc: datetime
    elapsed_us: int


@dataclass(frozen=True, slots=True)
class GateChildTiming(GateTiming):
    reserved_at_utc: datetime
    launched_at_utc: datetime
    exited_at_utc: datetime
    audit_read_at_utc: datetime


def _verify_original_timing(
    timing: dict, tolerance_seconds: float, *, allow_outside_window: bool = False,
) -> GateTiming:
    observed, arrival, response = (
        observed_time(timing[key])
        for key in ("studio_observed_at_utc", "tower_arrived_utc", "tower_response_utc")
    )
    elapsed = timing.get("tower_elapsed_us")
    if (
        (not allow_outside_window and not observed <= arrival <= response <= observed + _GATE_OBSERVATION_LIMIT)
        or (allow_outside_window and arrival > response)
        or type(elapsed) is not int or not 0 <= elapsed <= _GATE_OBSERVATION_LIMIT // timedelta(microseconds=1)
        or abs((response - arrival).total_seconds() - elapsed / 1_000_000) > tolerance_seconds
    ):
        raise ValueError("standing gate original observation or Tower elapsed time is outside its qualified window")
    return GateTiming(observed, arrival, response, elapsed)


def _verify_child_sequence(timing: dict, original: GateTiming, stamp: str | None = None) -> GateChildTiming:
    reservation, launch, child_exit, audit_read = (
        observed_time(timing[key]) for key in (
            "tower_reserved_utc", "tower_launch_utc", "tower_child_exit_utc", "tower_audit_read_utc",
        )
    )
    if not original.arrived_at_utc <= reservation <= launch <= child_exit <= audit_read <= original.responded_at_utc:
        raise ValueError("standing gate child timing is out of order")
    if stamp is not None:
        stamped, truncation = _audit_stamp(stamp)
        # The child stamps the row inside its execution. Tower reads it after the child returns.
        if not launch - truncation <= stamped <= child_exit:
            raise ValueError("standing gate audit stamp is outside child execution")
    return GateChildTiming(
        original.observed_at_utc, original.arrived_at_utc, original.responded_at_utc, original.elapsed_us,
        reservation, launch, child_exit, audit_read,
    )


def _prechild_refusal_reason(reason: str | None) -> bool:
    return reason is not None and (
        reason.startswith("CUSTODY_GRANT_") or reason in ("GATE_OBSERVATION_OUTSIDE_WINDOW", "GATE_LEDGER_NOT_READY")
    )


def _prechild_refusal_timing(timing: dict, *, require_reservation: bool) -> bool:
    if any(timing.get(key) is not None for key in (
        "tower_launch_utc", "tower_child_exit_utc", "tower_audit_read_utc",
    )):
        return False
    arrival = observed_time(timing["tower_arrived_utc"])
    response = observed_time(timing["tower_response_utc"])
    reserved = timing.get("tower_reserved_utc")
    if reserved is None:
        return not require_reservation and arrival <= response
    return arrival <= observed_time(reserved) <= response


@dataclass(frozen=True, slots=True)
class GateAdmission:
    invocation_sha256: str
    exit_status: int
    output: bytes
    committed_audit: bytes
    verified_at_pc_utc: str


@dataclass(frozen=True, slots=True, kw_only=True)
class GateRequest:
    intent_id: str
    day_grant_sha256: str
    day_pack_sha256: str
    account_binding_sha256: str
    slot_utc: str
    packet_id: str
    expected_ledger_sha256: str
    studio_post_id: str
    studio_observed_at_utc: str

    def __post_init__(self) -> None:
        if (
            self.intent_id != derive_intent_id(self.account_binding_sha256, self.slot_utc)
            or not all(map(is_digest, (
                self.day_grant_sha256, self.day_pack_sha256, self.expected_ledger_sha256,
            )))
            or not _PACKET_ID.fullmatch(self.packet_id) or not re.fullmatch(r"[0-9]{19}", self.studio_post_id)
        ):
            raise ValueError("invalid standing gate request binding")
        observation = observed_time(self.studio_observed_at_utc)
        if observation.isoformat(timespec="microseconds").replace("+00:00", "Z") != self.studio_observed_at_utc:
            raise ValueError("invalid standing gate observation format")

    def encode(self) -> bytes:
        return _encode({"schema_version": 1, "operation": "gate_invoke", **asdict(self)})

    @property
    def invocation_sha256(self) -> str:
        return sha256(self.encode()).hexdigest()


GateCommandStatus = Literal["ADMITTED", "EVIDENCE_ONLY", "REFUSED", "UNCERTAIN", "ABSENT"]


@dataclass(frozen=True, slots=True)
class GateClockWitness:
    """Qualified sample taken at Studio observation, with Tower-minus-PC UTC bounds."""

    observation: ClockReading
    tower_minus_pc_min_us: int
    tower_minus_pc_max_us: int
    local_step_limit_us: int

    def __post_init__(self) -> None:
        bounds = (self.tower_minus_pc_min_us, self.tower_minus_pc_max_us, self.local_step_limit_us)
        if not all(type(value) is int for value in bounds) or bounds[0] > bounds[1] or bounds[2] < 0:
            raise ValueError("invalid standing gate clock witness")

    def remaining(self, request: GateRequest, sample: ClockReading) -> timedelta:
        observed = self.observation
        if (
            observed.utc != observed_time(request.studio_observed_at_utc)
            or not observed.continuity_id or sample.continuity_id != observed.continuity_id
            or sample.utc.utcoffset() != timedelta(0)
        ):
            raise ValueError("standing gate clock continuity unverified")
        wall_elapsed = sample.utc - observed.utc
        monotonic_elapsed = sample.monotonic - observed.monotonic
        if min(wall_elapsed, monotonic_elapsed) < timedelta(0) or abs(wall_elapsed - monotonic_elapsed) > timedelta(
            microseconds=self.local_step_limit_us,
        ):
            raise ValueError("standing gate clock elapsed time unverified")
        slot_end = parse_utc(request.slot_utc) + _SLOT_WINDOW
        tower_latest = sample.utc + timedelta(microseconds=self.tower_minus_pc_max_us)
        if tower_latest >= slot_end:
            raise ValueError("standing gate slot closed")
        return min(_GATE_OBSERVATION_LIMIT - max(wall_elapsed, monotonic_elapsed), slot_end - tower_latest)

    def verify_exchange(
        self, arrived_utc: str, response_utc: str, sending: ClockReading, received: ClockReading,
    ) -> None:
        earliest_arrival = observed_time(arrived_utc) - timedelta(microseconds=self.tower_minus_pc_max_us)
        latest_response = observed_time(response_utc) - timedelta(microseconds=self.tower_minus_pc_min_us)
        if not sending.utc <= earliest_arrival <= latest_response <= received.utc:
            raise ValueError("standing gate response is outside the qualified transport interval")

    def verify_tower(self, stamp: str, response_utc: str, received: ClockReading) -> None:
        sampled, truncation = _audit_stamp(stamp)
        response = observed_time(response_utc)
        lower = timedelta(microseconds=self.tower_minus_pc_min_us)
        upper = timedelta(microseconds=self.tower_minus_pc_max_us)
        if (
            sampled - upper < self.observation.utc
            or response < sampled
            or response - lower > min(received.utc, self.observation.utc + _GATE_OBSERVATION_LIMIT)
            or sampled - lower + truncation > self.observation.utc + _GATE_OBSERVATION_LIMIT
        ):
            raise ValueError("standing gate Tower timestamp outside qualified observation window")


@dataclass(frozen=True, slots=True)
class GateCommandResult:
    status: GateCommandStatus
    invocation_sha256: str | None = None
    gate_exit_status: int | None = None
    decision: dict | None = None
    audit_bytes: bytes | None = None
    hold_reason: str | None = None
    tower_response_utc: str | None = None
    verified_at_pc_utc: str | None = None
    child_timing: GateChildTiming | None = None
    tower_arrived_utc: str | None = None
    timing: GateTiming | None = None

    @property
    def invocation_conflict(self) -> bool:
        return self.status in ("EVIDENCE_ONLY", "UNCERTAIN") and self.hold_reason == _GATE_CONFLICT

    @property
    def admission(self) -> GateAdmission | None:
        if (
            self.status != "ADMITTED" or self.gate_exit_status != 0 or self.decision is None
            or self.invocation_sha256 is None or self.audit_bytes is None or self.verified_at_pc_utc is None
        ):
            return None
        if not _matches_release(self.decision, self.audit_bytes):
            return None
        return GateAdmission(
            self.invocation_sha256, self.gate_exit_status, _encode(self.decision), self.audit_bytes,
            self.verified_at_pc_utc,
        )

    @property
    def known_nonrelease(self) -> bool:
        return (
            self.status == "EVIDENCE_ONLY" and self.tower_response_utc is not None and (
                (_prechild_refusal_reason(self.hold_reason) and self.gate_exit_status is None
                 and self.decision is None and self.audit_bytes is None)
                or (self.hold_reason == "GATE_HELD" and self.gate_exit_status == 1
                    and self.decision is not None and self.decision["decision"] == "NEVER_POST"
                    and self.child_timing is not None)
            )
        )

    @property
    def custody_refusal_readback(self) -> bool:
        return (
            self.status == "EVIDENCE_ONLY" and self.gate_exit_status == 0 and self.decision is None
            and self.hold_reason is not None and not self.invocation_conflict
        )

    @property
    def settled_readback(self) -> bool:
        if self.hold_reason == _GATE_CONFLICT:
            return False
        if self.status == "ABSENT" or self.known_nonrelease:
            return True
        if self.status != "EVIDENCE_ONLY" or self.decision is None:
            return False
        return (
            self.hold_reason is None and self.gate_exit_status == 0
            and _matches_release(self.decision, self.audit_bytes)
        )


@dataclass(frozen=True, slots=True)
class GateReplySchema:
    """Validate with the protected writer's v1 schema and an independent digest pin."""

    payload: bytes
    expected_sha256: str
    _validators: dict[str, Draft202012Validator] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not is_digest(self.expected_sha256) or sha256(self.payload).hexdigest() != self.expected_sha256:
            raise ValueError("gate reply schema pin mismatch")
        schema = json.loads(self.payload, object_pairs_hook=_unique_members)
        Draft202012Validator.check_schema(schema)
        definitions = schema["$defs"]
        validators = {}
        for operation in ("gate_invoke", "gate_readback"):
            name = f"{operation}_reply"
            if name not in definitions:
                raise ValueError("gate reply schema definition missing")
            validators[operation] = Draft202012Validator(
                {"$defs": definitions, "$ref": f"#/$defs/{name}"}, registry=Registry(),
            )
        object.__setattr__(self, "_validators", validators)

    def validate(self, operation: str, value: dict) -> None:
        try:
            self._validators[operation].validate(value)
        except ValidationError:
            raise ValueError("gate reply does not match the verified writer schema") from None


def _verified_audit(value: dict) -> bytes | None:
    records, pending = value["record_count"], value["pending_count"]
    if any(type(count) is not int or count < 0 for count in (records, pending)):
        raise ValueError("invalid gate audit counts")
    if value["bytes_b64"] is None:
        if any(value[key] is not None for key in ("attempt_id", "record_name", "sha256")):
            raise ValueError("invalid absent gate audit metadata")
        return None
    if records != 1 or pending != 0:
        raise ValueError("gate audit requires one committed record and no pending records")
    raw = b64decode(value["bytes_b64"], validate=True)
    audit = _decode_command_line(raw)
    digest = sha256(raw).hexdigest()
    attempt = value["attempt_id"]
    if (
        type(attempt) is not str or not re.fullmatch(r"[0-9a-f]{32}", attempt)
        or audit.get("auditAttemptId") != attempt
        or value["record_name"] != f"{digest}-{attempt}.json" or value["sha256"] != digest
    ):
        raise ValueError("gate audit receipt readback mismatch")
    return raw


@dataclass(frozen=True, slots=True)
class CommandStandingGate:
    """Map protected v1 commands with the receiver's qualified UTC/monotonic tolerance.

    Use the same tolerance in seconds for release and refusal, including historical
    evidence. Historic replies carry the original observation and elapsed window.
    """

    exchange: InitVar[Callable[[bytes, float], CommandReply]]
    schema: GateReplySchema
    timing_witness: InitVar[Callable[[GateRequest], GateClockWitness]]
    clock_tolerance_seconds: float = field(kw_only=True)
    _witness: Callable[[GateRequest], GateClockWitness] = field(init=False, repr=False)
    _transport: Callable[[bytes, float], CommandReply] = field(init=False, repr=False)

    def __post_init__(
        self, exchange: Callable[[bytes, float], CommandReply],
        timing_witness: Callable[[GateRequest], GateClockWitness],
    ) -> None:
        tolerance = self.clock_tolerance_seconds
        if type(tolerance) not in (float, int) or not isfinite(tolerance) or tolerance < 0:
            raise ValueError("invalid qualified Tower clock tolerance")
        object.__setattr__(self, "_transport", exchange)
        object.__setattr__(self, "_witness", timing_witness)

    def _invoke_reserved(
        self, request: GateRequest, *, clock: Callable[[], ClockReading], reservation_verified: Callable[[], bool],
    ) -> GateCommandResult:
        if reservation_verified() is not True:
            raise GateUncertain("standing gate reservation mismatch")
        raw_request = request.encode()
        invocation = sha256(raw_request).hexdigest()
        try:
            witness = self._witness(request)
            sending = clock()
            remaining = witness.remaining(request, sending)
            if remaining <= timedelta(0):
                raise ValueError("standing gate observation expired")
        except Exception as exc:
            raise GateUncertain("standing gate timing unverified before send") from exc
        result = self._exchange("gate_invoke", raw_request, invocation, remaining.total_seconds())
        if result.status not in ("ADMITTED", "REFUSED"):
            return result
        try:
            received = clock()
            if received.monotonic < sending.monotonic or witness.remaining(request, received) < timedelta(0):
                raise ValueError("standing gate response deadline exceeded")
            transport_wall = received.utc - sending.utc
            transport_monotonic = received.monotonic - sending.monotonic
            if (
                min(transport_wall, transport_monotonic) < timedelta(0)
                or abs(transport_wall - transport_monotonic) > timedelta(microseconds=witness.local_step_limit_us)
            ):
                raise ValueError("standing gate PC transport monotonic interval is unverified")
            if result.timing is None or timedelta(microseconds=result.timing.elapsed_us) > (
                transport_monotonic + timedelta(microseconds=witness.local_step_limit_us)
            ):
                raise ValueError("standing gate Tower elapsed time exceeds qualified PC transport")
            witness.verify_exchange(result.tower_arrived_utc, result.tower_response_utc, sending, received)
            if result.status == "ADMITTED":
                audit = _decode_command_line(result.audit_bytes)
                expected = {
                    "packetId": request.packet_id, "slotUtc": request.slot_utc,
                    "canonicalLedgerSha256": request.expected_ledger_sha256,
                    "ledgerReadbackSha256": request.expected_ledger_sha256,
                    "studioPostId": request.studio_post_id, "studioObservedAtUtc": request.studio_observed_at_utc,
                }
                if any(audit.get(field) != value for field, value in expected.items()):
                    raise ValueError("standing gate admission binding mismatch")
                stamp = audit["stampUtc"]
                tower_stamp, _ = _audit_stamp(stamp)
                slot = parse_utc(request.slot_utc)
                if not slot <= tower_stamp < slot + _SLOT_WINDOW:
                    raise ValueError("standing gate audit outside its sealed slot")
                witness.verify_tower(stamp, result.tower_response_utc, received)
            result = replace(result, verified_at_pc_utc=received.utc.isoformat().replace("+00:00", "Z"))
        except Exception as exc:
            raise GateUncertain("standing gate evidence unverified after send") from exc
        return result

    def gate_readback(self, intent_id: str, invocation_sha256: str) -> GateCommandResult:
        if not is_digest(intent_id) or not is_digest(invocation_sha256):
            raise ValueError("invalid standing gate readback key")
        raw = _encode({"schema_version": 1, "operation": "gate_readback", "intent_id": intent_id,
                       "invocation_sha256": invocation_sha256})
        return self._exchange("gate_readback", raw, invocation_sha256, _GATE_OBSERVATION_LIMIT.total_seconds())

    def _exchange(
        self, operation: str, request: bytes, expected_invocation: str, timeout: float,
    ) -> GateCommandResult:
        try:
            reply = self._transport(request, timeout)
        except Exception:
            return GateCommandResult("UNCERTAIN", invocation_sha256=expected_invocation)
        statuses: dict[int, GateCommandStatus] = {
            0: "ADMITTED", 10: "EVIDENCE_ONLY", 2: "REFUSED", 3: "UNCERTAIN", 4: "ABSENT",
        }
        try:
            if type(reply.exit_status) is not int:
                raise ValueError("invalid gate command exit status")
            status = statuses[reply.exit_status]
            readback = operation == "gate_readback"
            if (status == "ADMITTED" and readback) or (status == "ABSENT" and not readback):
                raise ValueError("gate command exit status mismatches operation")
            value = _decode_command_line(reply.stdout)
            self.schema.validate(operation, value)
            if type(value["schema_version"]) is not int or value["operation"] != operation:
                raise ValueError("invalid gate command response shape")
            invocation, exit_status = value["invocation_sha256"], value["gate_exit_status"]
            decision, hold_reason = value["decision"], value["hold_reason"]
            if decision is not None and any(type(reason) is not str for reason in decision["reasons"]):
                raise ValueError("invalid standing gate decision reasons")
            audit_receipt = value["audit"]
            raw = None if audit_receipt is None else _verified_audit(audit_receipt)
            timing = value["timing"]
            response_utc = None if timing is None else timing["tower_response_utc"]
            if (exit_status is not None and type(exit_status) is not int) or (
                hold_reason is not None and not re.fullmatch(r"[A-Z_][A-Z0-9_]*", hold_reason)
            ):
                raise ValueError("invalid standing gate reply scalar")
            if hold_reason == "GATE_VERIFIED_ABSENT" and status != "ABSENT":
                raise ValueError("unexpected verified absence")
            if hold_reason == _GATE_PENDING and status != "UNCERTAIN":
                raise ValueError("pending gate reply cannot be terminal")
            if hold_reason == _GATE_CONFLICT:
                if (
                    readback or status not in ("EVIDENCE_ONLY", "UNCERTAIN")
                    or not is_digest(invocation) or invocation == expected_invocation
                    or raw is not None
                    or (audit_receipt is None and (exit_status is not None or decision is not None))
                    or (decision is not None and (decision["decision"] == "RELEASED" or decision["auditRow"] != {}))
                    or (status == "EVIDENCE_ONLY" and response_utc is None)
                ):
                    raise ValueError("invalid standing gate conflict evidence")
                return GateCommandResult(status, invocation, exit_status, decision, hold_reason=hold_reason)
            if timing is not None and not readback and (
                timing["studio_observed_at_utc"] != json.loads(request)["studio_observed_at_utc"]
            ):
                raise ValueError("standing gate observation mismatch")
            if invocation != expected_invocation and not (status == "UNCERTAIN" and invocation is None):
                raise ValueError("invalid gate command response binding")
            if status in ("ADMITTED", "EVIDENCE_ONLY") and response_utc is None:
                raise ValueError("gate terminal timing missing")
            released = exit_status == 0 and hold_reason is None and _matches_release(decision, raw)
            if status == "ADMITTED" and not released:
                raise ValueError("gate command did not prove original admission")
            child_timing = None
            prechild_refusal = (
                exit_status is None and decision is None and audit_receipt is None and response_utc is not None
                and _prechild_refusal_reason(hold_reason)
                and _prechild_refusal_timing(timing, require_reservation=status == "EVIDENCE_ONLY")
            )
            original_timing = (
                _verify_original_timing(
                    timing, self.clock_tolerance_seconds,
                    allow_outside_window=prechild_refusal and hold_reason == "GATE_OBSERVATION_OUTSIDE_WINDOW",
                )
                if status in ("ADMITTED", "REFUSED", "EVIDENCE_ONLY") else None
            )
            if raw is not None:
                if not released or original_timing is None:
                    raise ValueError("committed audit does not prove a standing release")
                stamp = decision["auditRow"]["stampUtc"]
                if type(stamp) is not str:
                    raise ValueError("standing gate audit stamp missing")
                if observed_time(decision["auditRow"]["studioObservedAtUtc"]) != original_timing.observed_at_utc:
                    raise ValueError("standing gate audit observation mismatch")
                stamp_time, _ = _audit_stamp(stamp)
                slot = parse_utc(decision["auditRow"]["slotUtc"])
                if not slot <= stamp_time < slot + _SLOT_WINDOW:
                    raise ValueError("standing gate historical audit outside its sealed slot")
                child_timing = _verify_child_sequence(timing, original_timing, stamp)
            child_refusal = (
                exit_status == 1 and decision is not None and decision["decision"] == "NEVER_POST"
                and audit_receipt is not None and audit_receipt["pending_count"] == audit_receipt["record_count"] == 0
                and raw is None and decision["auditRow"] == {}
                and hold_reason == "GATE_HELD" and response_utc is not None
            )
            custody_refusal = (
                exit_status == 0 and decision is None and hold_reason is not None and response_utc is not None
                and audit_receipt is not None and raw is None and audit_receipt["pending_count"] == 0
            )
            if original_timing is not None and (child_refusal or custody_refusal):
                child_timing = _verify_child_sequence(timing, original_timing)
            if status == "REFUSED" and custody_refusal and not readback:
                # The gate child ran. The custody fence must be checked before the account can proceed.
                return GateCommandResult("UNCERTAIN", invocation, exit_status, hold_reason=hold_reason)
            if status == "REFUSED" and not (child_refusal or prechild_refusal):
                raise ValueError("gate refusal does not prove non-release")
            if status == "EVIDENCE_ONLY" and not (released or child_refusal or custody_refusal or prechild_refusal):
                raise ValueError("gate readback has no verified terminal evidence")
            if status == "ABSENT" and (
                audit_receipt is not None or decision is not None or exit_status is not None
                or hold_reason != "GATE_VERIFIED_ABSENT" or timing is not None
            ):
                raise ValueError("invalid verified gate absence")
            return GateCommandResult(
                status, expected_invocation, exit_status, decision, raw, hold_reason, response_utc,
                child_timing=child_timing,
                tower_arrived_utc=None if timing is None else timing["tower_arrived_utc"], timing=original_timing,
            )
        except (AttributeError, KeyError, TypeError, ValueError, RecursionError) as exc:
            raise GateUncertain("invalid standing gate command response") from exc
