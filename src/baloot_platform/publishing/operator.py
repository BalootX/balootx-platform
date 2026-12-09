"""Run the protected publishing handoff with explicit runtime capabilities."""

from __future__ import annotations

from base64 import b64decode
from collections.abc import Callable, Sequence
from dataclasses import InitVar, asdict, dataclass, field, replace
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
import re
from typing import TYPE_CHECKING, Final, Literal, Protocol

from jsonschema import Draft202012Validator, ValidationError
from referencing import Registry

from .contracts import SlotHandoff, _PACKET_ID, _SLOT_WINDOW, _unique_members, derive_intent_id, parse_utc
from .outcome import (
    CommandReply, CustodyRefused, CustodyUncertain, CustodyWriter, DayHold, DispatchEvidence, Intent, LedgerUpdate,
    LockedSlot, PendingAction, ProtectedGrantAuthority, Reconciliation, ResolutionEvidence, SlotBusy, SlotState,
    Terminal, _decode_command_line, _encode, history_receipt, is_digest, load_terminal, observed_time,
    reconcile_unknown, record_outcome, record_refusal, require_current_day_grant, sync_custody,
)

if TYPE_CHECKING:
    from .native_submit import ClockReading, NativeDispatchOutcome, NativeEventEvidence, NativeTarget, NativeTransport


Clock = Callable[[], datetime]
Event = Literal["press", "release"]
Checkpoint = Literal["admission", "before_submit", "after_ack"]
Emit = Callable[[str], bool]
AuthorizeEvent = Callable[[Event, Emit], bool]
_APPROVAL_MAX_AGE = timedelta(seconds=60)
_GATE_OBSERVATION_LIMIT = timedelta(seconds=20)
_GATE_CONFLICT: Final = "GATE_INVOCATION_CONFLICT"


@dataclass(frozen=True, slots=True)
class ScheduledSlot:
    account_binding_sha256: str
    slot_utc: str

    @property
    def intent_id(self) -> str:
        return derive_intent_id(self.account_binding_sha256, self.slot_utc)

    @property
    def account_hold_key(self) -> str:
        return sha256(f"balootx/tiktok/day-hold/v1|{self.account_binding_sha256}".encode("ascii")).hexdigest()


@dataclass(frozen=True, slots=True)
class _GateAdmission:
    invocation_sha256: str
    exit_status: int
    output: bytes
    committed_audit: bytes | None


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

    def verify_tower(self, stamp: str, response_utc: str, received: ClockReading) -> None:
        # Gate stamps may be truncated to milliseconds. Include that precision in the upper bound.
        sampled = observed_time(stamp)
        response = observed_time(response_utc)
        lower = timedelta(microseconds=self.tower_minus_pc_min_us)
        upper = timedelta(microseconds=self.tower_minus_pc_max_us)
        if (
            sampled - upper < self.observation.utc
            or response < sampled
            or response - lower > min(received.utc, self.observation.utc + _GATE_OBSERVATION_LIMIT)
            or sampled - lower + timedelta(microseconds=999) > self.observation.utc + _GATE_OBSERVATION_LIMIT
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

    @property
    def invocation_conflict(self) -> bool:
        return self.status in ("EVIDENCE_ONLY", "UNCERTAIN") and self.hold_reason == _GATE_CONFLICT

    @property
    def admission(self) -> _GateAdmission | None:
        if (
            self.status != "ADMITTED" or self.gate_exit_status != 0 or self.decision is None
            or self.invocation_sha256 is None or self.audit_bytes is None
        ):
            return None
        if (
            self.decision.keys() != {"decision", "reasons", "auditRow"} or self.decision["decision"] != "RELEASED"
            or self.decision["reasons"] != [] or _encode(self.decision["auditRow"]) + b"\n" != self.audit_bytes
        ):
            return None
        return _GateAdmission(self.invocation_sha256, self.gate_exit_status, _encode(self.decision), self.audit_bytes)

    @property
    def known_nonrelease(self) -> bool:
        return (
            self.status == "EVIDENCE_ONLY" and self.hold_reason != _GATE_CONFLICT and self.gate_exit_status == 1
            and self.decision is not None and self.decision["decision"] == "NEVER_POST"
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
        if self.status == "ABSENT":
            return True
        if self.status != "EVIDENCE_ONLY" or self.decision is None:
            return False
        return self.known_nonrelease or (
            self.hold_reason is None and self.gate_exit_status == 0 and self.decision["decision"] == "RELEASED"
            and self.audit_bytes is not None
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
    """Map the protected version 1 standing gate commands without replay."""

    exchange: InitVar[Callable[[bytes, float], CommandReply]]
    schema: GateReplySchema
    timing_witness: Callable[[GateRequest], GateClockWitness]
    _transport: Callable[[bytes, float], CommandReply] = field(init=False, repr=False)

    def __post_init__(self, exchange: Callable[[bytes, float], CommandReply]) -> None:
        object.__setattr__(self, "_transport", exchange)

    def _invoke_reserved(
        self, request: GateRequest, account: LockedSlot, pending: PendingAction, clock: Callable[[], ClockReading],
    ) -> GateCommandResult:
        if pending != account.pending_action() or pending.stage != "GATE" or (
            pending.intent_id, pending.gate_invocation_sha256,
        ) != (request.intent_id, request.invocation_sha256):
            raise CustodyUncertain("standing gate reservation mismatch")
        try:
            witness = self.timing_witness(request)
            sending = clock()
            remaining = witness.remaining(request, sending)
            if remaining <= timedelta(0):
                raise ValueError("standing gate observation expired")
        except Exception as exc:
            raise CustodyUncertain("standing gate timing unverified before send") from exc
        result = self._exchange("gate_invoke", request.encode(), request.invocation_sha256, remaining.total_seconds())
        if result.status == "ADMITTED":
            audit = _decode_command_line(result.audit_bytes)
            expected = {
                "packetId": request.packet_id, "slotUtc": request.slot_utc,
                "canonicalLedgerSha256": request.expected_ledger_sha256,
                "ledgerReadbackSha256": request.expected_ledger_sha256,
                "studioPostId": request.studio_post_id, "studioObservedAtUtc": request.studio_observed_at_utc,
            }
            if any(audit.get(field) != value for field, value in expected.items()):
                raise CustodyUncertain("standing gate admission binding mismatch")
            try:
                received = clock()
                if (
                    received.utc < sending.utc or received.monotonic < sending.monotonic
                    or witness.remaining(request, received) < timedelta(0)
                ):
                    raise ValueError("standing gate response deadline exceeded")
                witness.verify_tower(audit["stampUtc"], result.tower_response_utc, received)
            except Exception as exc:
                raise CustodyUncertain("standing gate timing unverified after send") from exc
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
            if type(value["schema_version"]) is not int:
                raise ValueError("invalid gate command response shape")
            invocation, exit_status = value["invocation_sha256"], value["gate_exit_status"]
            decision, hold_reason = value["decision"], value["hold_reason"]
            if decision is not None and any(type(reason) is not str for reason in decision["reasons"]):
                raise ValueError("invalid standing gate decision reasons")
            audit_receipt = value["audit"]
            raw = None if audit_receipt is None else _verified_audit(audit_receipt)
            timing = value["timing"]
            response_utc = None if timing is None else timing["tower_response_utc"]
            if timing is not None and not readback and (
                timing["studio_observed_at_utc"] != json.loads(request)["studio_observed_at_utc"]
            ):
                raise ValueError("standing gate observation mismatch")
            if (exit_status is not None and type(exit_status) is not int) or (
                hold_reason is not None and not re.fullmatch(r"[A-Z_][A-Z0-9_]*", hold_reason)
            ):
                raise ValueError("invalid standing gate reply scalar")
            if hold_reason == "GATE_VERIFIED_ABSENT" and status != "ABSENT":
                raise ValueError("unexpected verified absence")
            if hold_reason == _GATE_CONFLICT:
                if (
                    readback or status not in ("EVIDENCE_ONLY", "UNCERTAIN")
                    or not is_digest(invocation) or invocation == expected_invocation
                    or audit_receipt is None or raw is not None
                    or (decision is not None and (decision["decision"] == "RELEASED" or decision["auditRow"] != {}))
                    or (status == "EVIDENCE_ONLY" and response_utc is None)
                ):
                    raise ValueError("invalid standing gate conflict evidence")
                return GateCommandResult(status, invocation, exit_status, decision, hold_reason=hold_reason)
            if invocation != expected_invocation and not (status == "UNCERTAIN" and invocation is None):
                raise ValueError("invalid gate command response binding")
            if status in ("ADMITTED", "EVIDENCE_ONLY") and response_utc is None:
                raise ValueError("gate terminal timing missing")
            if status == "ADMITTED" and (
                exit_status != 0 or raw is None or hold_reason is not None
                or decision is None or decision["decision"] != "RELEASED" or decision["reasons"] != []
            ):
                raise ValueError("gate command did not prove original admission")
            if raw is not None and (decision is None or _encode(decision["auditRow"]) + b"\n" != raw):
                raise ValueError("gate decision does not match the committed row")
            child_refusal = (
                exit_status == 1 and decision is not None and decision["decision"] == "NEVER_POST"
                and audit_receipt is not None and audit_receipt["pending_count"] == audit_receipt["record_count"] == 0
                and raw is None and decision["auditRow"] == {}
                and hold_reason is not None and response_utc is not None
            )
            custody_refusal = (
                exit_status == 0 and decision is None and hold_reason is not None and response_utc is not None
                and audit_receipt is not None and raw is None and audit_receipt["pending_count"] == 0
            )
            if status == "REFUSED" and custody_refusal and not readback:
                # The gate child ran. The custody fence must be checked before the account can proceed.
                return GateCommandResult("UNCERTAIN", invocation, exit_status, hold_reason=hold_reason)
            if status == "REFUSED" and not (
                hold_reason is not None and (
                    child_refusal
                    or (exit_status is None and decision is None and audit_receipt is None)
                )
            ):
                raise ValueError("gate refusal does not prove non-release")
            if status == "EVIDENCE_ONLY" and not (
                exit_status == 0 and decision is not None and decision["decision"] == "RELEASED"
                and decision["reasons"] == [] and raw is not None and hold_reason is None
                or child_refusal
                or custody_refusal
            ):
                raise ValueError("gate readback has no verified terminal evidence")
            if status == "ABSENT" and (
                audit_receipt is not None or decision is not None or exit_status is not None
                or hold_reason != "GATE_VERIFIED_ABSENT" or timing is not None
            ):
                raise ValueError("invalid verified gate absence")
            return GateCommandResult(status, expected_invocation, exit_status, decision, raw, hold_reason, response_utc)
        except (AttributeError, KeyError, TypeError, ValueError, RecursionError) as exc:
            raise CustodyUncertain("invalid standing gate command response") from exc


@dataclass(frozen=True, slots=True)
class SealedSlot:
    """Measurements from the protected inputs and independent audit custody."""

    day_pack_sha256: str
    packet_id: str
    clip_sha256: str
    caption_sha256: str
    authority_sha256: str
    grant_sha256: str
    grant_expires_utc: str
    last_approved_deadline_utc: str
    document_sha256: str
    permalink_prefix: str
    gate_invocation_sha256: str
    gate_script_sha256: str
    gate_policy_sha256: str
    gate_evidence_sha256: str
    gate_input_sha256: dict[str, str]
    ledger_preimage_sha256: str
    studio_post_id: str
    studio_observed_at_utc: str
    committed_audit_sha256: str
    target: NativeTarget


@dataclass(frozen=True, slots=True)
class LiveSlot:
    account_binding_sha256: str
    document_sha256: str
    clip_sha256: str
    caption_sha256: str
    grant_sha256: str
    ledger_preimage_sha256: str
    prior_slots_resolved: bool


class ApprovalProof(Protocol):
    head_sha256: str
    read_at_utc: datetime | str


class ApprovalAuthority(Protocol):
    def verify_current_approval(
        self, handoff: SlotHandoff, *, grant_authority_sha256: str, clock: Clock,
    ) -> ApprovalProof | None: ...

    def dispatch_with_current_approval(
        self, handoff: SlotHandoff, *, grant_authority_sha256: str, clock: Clock,
        emit: Callable[[ApprovalProof], bool],
    ) -> bool:
        """Run emit within the final authoritative withdrawal/dispatch ordering boundary."""
        ...

    def withdrawal_after_dispatch(self, intent: Intent) -> str | None:
        """Return independently verified late-withdrawal evidence digest, if present."""
        ...


class DispatchAttempt(Protocol):
    def __call__(
        self, handoff: SlotHandoff, *, target: NativeTarget,
        claim_intent: Callable[[SlotHandoff, NativeTarget], bool],
        clock: Callable[[], ClockReading], transport: NativeTransport,
    ) -> NativeDispatchOutcome: ...


@dataclass(frozen=True, slots=True)
class NoDispatchProof:
    intent_id: str
    slot_utc: str
    invocation_sha256: str
    terminal_sha256: str


@dataclass(frozen=True, slots=True)
class PublishingPorts:
    clock: Clock
    native_clock: Callable[[], ClockReading]
    state: SlotState
    sealed_inputs: Callable[[ScheduledSlot], SealedSlot | None]
    # This port supplies readbacks from an owned document and an active grant.
    verify_live: Callable[[Intent], LiveSlot | None]
    check_account_health: Callable[[SlotHandoff, Checkpoint], bool]
    approval: ApprovalAuthority
    dispatch_attempt: DispatchAttempt
    guarded_transport: Callable[
        [Intent, AuthorizeEvent, Callable[[date], bool], Callable[[date, str, NativeEventEvidence], None]],
        NativeTransport,
    ]
    # Reopen the transport's durable records directly, keyed by its intent ID.
    dispatch_evidence: Callable[[str], Sequence[NativeEventEvidence]]
    post_evidence: Callable[[Intent], DispatchEvidence | None]
    observe_read_only: Callable[[Intent, Terminal], ResolutionEvidence | None]
    writer: CustodyWriter
    grants: ProtectedGrantAuthority
    # Commit and read back the gate receipt under the independently verified execution pin.
    retain_execution_receipt: Callable[[LedgerUpdate, bytes], str]
    # Return the update digest after the protected receipt service confirms durable UNKNOWN intake.
    retain_unknown_receipt: Callable[[LedgerUpdate], str]
    # Verify the bound protected acknowledgement after independent no-dispatch verification.
    verify_no_dispatch_settlement: Callable[[NoDispatchProof], bool]
    # Verify explicit owner clearance for hold.sha256.
    owner_cleared: Callable[[DayHold], bool]
    # Deliver idempotently by hold.sha256 and return True after verified acceptance.
    notify_master: Callable[[DayHold], bool]
    revoke_grant: Callable[[ScheduledSlot, str], bool]
    alert: Callable[[str, str], bool]


@dataclass(frozen=True, slots=True)
class PublishResult:
    terminal: Terminal | None
    reconciliation: Reconciliation | None = None
    custody_status: Literal["NOT_REQUESTED", "VERIFIED", "UNKNOWN", "REFUSED"] = "NOT_REQUESTED"
    hold_reason: str | None = None
    hold_notification_verified: bool = False
    day_hold: DayHold | None = None

    @property
    def custody_verified(self) -> bool:
        return self.custody_status == "VERIFIED"


def _stamp(clock: Clock) -> str:
    moment = clock()
    if moment.utcoffset() != timedelta(0):
        raise ValueError("clock must be UTC")
    return moment.isoformat().replace("+00:00", "Z")


def _in_window(handoff: SlotHandoff, now: str) -> bool:
    return parse_utc(handoff.slot_utc) <= observed_time(now) < parse_utc(handoff.deadline_utc)


def _fresh(proof: ApprovalProof | None, handoff: SlotHandoff, clock: Clock) -> bool:
    if getattr(proof, "head_sha256", None) != handoff.approval_authority_sha256:
        return False
    read_at = proof.read_at_utc
    if isinstance(read_at, str):
        read_at = observed_time(read_at)
    return timedelta(0) <= observed_time(_stamp(clock)) - read_at <= _APPROVAL_MAX_AGE


def _live_matches(ports: PublishingPorts, intent: Intent) -> bool:
    handoff = intent.handoff
    live = ports.verify_live(intent)
    return live is not None and live.prior_slots_resolved is True and live == LiveSlot(
        handoff.account_binding_sha256, intent.document_sha256, handoff.clip_sha256, handoff.caption_sha256,
        intent.grant_sha256, intent.ledger_preimage_sha256, True,
    )


def _join_release(handoff: SlotHandoff, sealed: SealedSlot, decision: _GateAdmission, now: str) -> bool:
    audit_bytes = decision.committed_audit
    if (
        type(decision.exit_status) is not int or decision.exit_status != 0 or type(audit_bytes) is not bytes
        or sha256(audit_bytes).hexdigest() != handoff.gate_audit_sha256
        or sealed.committed_audit_sha256 != handoff.gate_audit_sha256
        or sealed.gate_invocation_sha256 != decision.invocation_sha256
        or sealed.grant_expires_utc != sealed.last_approved_deadline_utc
        or parse_utc(sealed.grant_expires_utc) < parse_utc(handoff.deadline_utc)
        or (handoff.day_pack_sha256, handoff.packet_id, handoff.clip_sha256, handoff.caption_sha256,
            handoff.approval_authority_sha256)
        != (sealed.day_pack_sha256, sealed.packet_id, sealed.clip_sha256, sealed.caption_sha256,
            sealed.authority_sha256)
    ):
        return False
    result = json.loads(decision.output.decode("utf-8"), object_pairs_hook=_unique_members)
    audit = json.loads(audit_bytes.decode("utf-8"), object_pairs_hook=_unique_members)
    expected = {
        "decision": "RELEASED",
        "reasons": [],
        "evidenceScope": "STANDING_TIKTOK",
        "auditAttemptId": handoff.gate_audit_row_id,
        "packetId": handoff.packet_id,
        "slotUtc": handoff.slot_utc,
        "mp4Sha256": handoff.clip_sha256,
        "captionSha256": handoff.caption_sha256,
        "canonicalLedgerSha256": sealed.ledger_preimage_sha256,
        "ledgerReadbackSha256": sealed.ledger_preimage_sha256,
        "gateScriptSha256": sealed.gate_script_sha256,
        "policySha256": sealed.gate_policy_sha256,
        "evidenceExpectedSha256": sealed.gate_evidence_sha256,
        "inputSha256": sealed.gate_input_sha256,
        "studioPostId": sealed.studio_post_id,
        "studioObservedAtUtc": sealed.studio_observed_at_utc,
    }
    if (
        _encode(result) != _encode({"decision": "RELEASED", "reasons": [], "auditRow": audit})
        or type(audit.get("schemaVersion")) is not int or audit["schemaVersion"] != 1
        or audit.get("dryRun") is not False or any(audit.get(key) != value for key, value in expected.items())
    ):
        return False
    stamp = audit["stampUtc"]
    return _in_window(handoff, stamp) and observed_time(stamp) <= observed_time(now)


def _has_capabilities(ports: PublishingPorts) -> bool:
    return all(callable(capability) for capability in (
        ports.clock, ports.native_clock, getattr(ports.state, "lock", None), ports.sealed_inputs, ports.verify_live,
        ports.check_account_health, getattr(ports.approval, "verify_current_approval", None),
        getattr(ports.approval, "dispatch_with_current_approval", None),
        getattr(ports.approval, "withdrawal_after_dispatch", None), ports.dispatch_attempt, ports.guarded_transport,
        ports.dispatch_evidence, ports.post_evidence, ports.observe_read_only, getattr(ports.writer, "check_ready", None),
        getattr(ports.writer, "compare_and_append", None), getattr(ports.writer, "readback", None),
        getattr(ports.grants, "current_head_sha256", None), getattr(ports.grants, "read_verified", None),
        ports.retain_execution_receipt, ports.retain_unknown_receipt, ports.verify_no_dispatch_settlement,
        ports.owner_cleared, ports.notify_master, ports.revoke_grant, ports.alert,
    ))


def _notify_master_once(ports: PublishingPorts, hold: DayHold) -> bool:
    key = hold.sha256
    record = {"hold_sha256": key}
    with ports.state.lock(key) as notice:
        saved = notice.read("master-notice")
        if saved is None:
            if ports.notify_master(hold) is not True:
                return False
            saved = notice.commit_once("master-notice", record).value
        return saved == record


def _hold(ports: PublishingPorts, schedule: ScheduledSlot, result: PublishResult, reason: str) -> PublishResult:
    try:
        revoked = ports.revoke_grant(schedule, reason) is True
    except Exception:
        revoked = False
    reasons = {reason}
    if result.custody_status in ("UNKNOWN", "REFUSED"):
        reasons.add(f"CUSTODY_{result.custody_status}")
    notified = True
    for item in sorted(reasons):
        try:
            if ports.alert(schedule.intent_id, item) is not True:
                notified = False
        except Exception:
            notified = False
    if result.day_hold is not None:
        try:
            if not _notify_master_once(ports, result.day_hold):
                notified = False
        except Exception:
            notified = False
    return replace(result, hold_reason=reason, hold_notification_verified=revoked and notified)


def _refusal(
    slot: LockedSlot, ports: PublishingPorts, handoff: SlotHandoff | None, reason: str, *, uncertain: bool = False,
) -> PublishResult:
    return PublishResult(
        record_refusal(slot, handoff, _stamp(ports.clock), reason, uncertain=uncertain), hold_reason=reason,
    )


def _hold_cleared(ports: PublishingPorts, hold: DayHold) -> bool:
    if hold.reason == "GATE_UNCERTAIN":
        try:
            with ports.state.lock(hold.sha256) as resolution:
                if resolution.read("gate-hold-resolved") == {"hold_sha256": hold.sha256}:
                    return True
        except (OSError, ValueError, SlotBusy):
            pass
    return ports.owner_cleared(hold) is True


def _retain_day_hold(account: LockedSlot, ports: PublishingPorts, hold: DayHold) -> DayHold:
    cleared = next((
        old for old in account.day_holds()
        if old.utc_day == hold.utc_day and old.slot_utc < hold.slot_utc and _hold_cleared(ports, old)
    ), None)
    return account.hold_day(hold, cleared=cleared)


def _hold_late_day(account: LockedSlot, ports: PublishingPorts, intent: Intent) -> DayHold:
    handoff = intent.handoff
    return _retain_day_hold(account, ports, DayHold(handoff.account_binding_sha256, handoff.slot_utc, handoff.intent_id))


def _active_hold(account: LockedSlot, ports: PublishingPorts, schedule: ScheduledSlot) -> DayHold | None:
    for hold in account.day_holds():
        if hold.account_binding_sha256 != schedule.account_binding_sha256:
            raise ValueError("day hold account mismatch")
        if not _hold_cleared(ports, hold):
            return hold
    return None


def _pending_hold(
    account: LockedSlot, ports: PublishingPorts, schedule: ScheduledSlot, pending: PendingAction | None,
) -> PublishResult | None:
    active = _active_hold(account, ports, schedule)
    if active is not None:
        return PublishResult(None, hold_reason=f"DAY_HELD_{active.reason}", day_hold=active)
    if pending is None or pending.intent_id == schedule.intent_id:
        return None
    if pending.account_binding_sha256 != schedule.account_binding_sha256:
        raise ValueError("pending publication account mismatch")
    if pending.stage == "NATIVE":
        try:
            late = any(receipt.state == "LATE_POSSIBLE" for receipt in ports.dispatch_evidence(pending.intent_id))
        except Exception:
            late = False
        try:
            if not late:
                with ports.state.lock(pending.intent_id) as previous:
                    raw = previous.read("intent")
                    terminal = None if raw is None else load_terminal(previous, Intent.from_record(raw))
                    late = terminal is not None and terminal.reason == "LATE_POSSIBLE"
            if late:
                hold = DayHold(pending.account_binding_sha256, pending.slot_utc, pending.intent_id)
                stored = _retain_day_hold(account, ports, hold)
                return PublishResult(None, hold_reason=f"DAY_HELD_{stored.reason}", day_hold=stored)
        except Exception:
            # The pending action remains in force when its evidence cannot be verified.
            return PublishResult(None, hold_reason="PRIOR_OUTCOME_UNRESOLVED")
    return PublishResult(None, hold_reason="PRIOR_OUTCOME_UNRESOLVED")


def _hold_gate(
    slot: LockedSlot, account: LockedSlot, ports: PublishingPorts, pending: PendingAction,
) -> PublishResult:
    current = account.pending_action()
    if current is None:
        account.set_pending_action(None, pending)
    elif current != pending:
        raise ValueError("standing gate pending identity mismatch")
    reason = _GATE_CONFLICT if _original_gate_invocation(slot, pending) is not None else "GATE_UNCERTAIN"
    hold = DayHold(pending.account_binding_sha256, pending.slot_utc, pending.intent_id, reason)
    day_hold = _retain_day_hold(account, ports, hold)
    result = _refusal(slot, ports, None, reason, uncertain=True)
    return replace(result, day_hold=day_hold)


def _record_gate_conflict(slot: LockedSlot, pending: PendingAction, original: str | None) -> None:
    if not is_digest(original) or original == pending.gate_invocation_sha256:
        raise ValueError("invalid standing gate conflict identity")
    record = {
        "attempted_invocation_sha256": pending.gate_invocation_sha256,
        "original_invocation_sha256": original,
        "hold_reason": _GATE_CONFLICT,
    }
    if slot.commit_once("gate-conflict", record).value != record:
        raise OSError("standing gate conflict readback mismatch")


def _original_gate_invocation(slot: LockedSlot, pending: PendingAction) -> str | None:
    record = slot.read("gate-conflict")
    if record is None:
        return None
    original = record.get("original_invocation_sha256")
    if (
        record != {"attempted_invocation_sha256": pending.gate_invocation_sha256,
                   "original_invocation_sha256": original, "hold_reason": _GATE_CONFLICT}
        or not is_digest(original) or original == pending.gate_invocation_sha256
    ):
        raise ValueError("standing gate conflict receipt mismatch")
    return original


def _settle_gate_nonrelease(
    slot: LockedSlot, account: LockedSlot, ports: PublishingPorts, schedule: ScheduledSlot,
    pending: PendingAction, result: GateCommandResult,
) -> None:
    if result.decision is None and result.status != "ABSENT":
        raise ValueError("gate non-release decision missing")
    proof = {
        "invocation_sha256": pending.gate_invocation_sha256,
        "decision_sha256": sha256(_encode(result.decision)).hexdigest() if result.decision is not None else None,
        "audit_sha256": sha256(result.audit_bytes).hexdigest() if result.audit_bytes is not None else None,
    }
    if slot.commit_once("gate-nonrelease", proof).value != proof:
        raise OSError("gate non-release evidence readback mismatch")
    refusal = _refusal(slot, ports, None, "GATE_REFUSED")
    if not _hold(ports, schedule, refusal, "GATE_REFUSED").hold_notification_verified:
        return
    _clear_gate_hold(account, ports, pending)
    account.set_pending_action(pending, None)


def _clear_gate_hold(account: LockedSlot, ports: PublishingPorts, pending: PendingAction) -> None:
    for hold in account.day_holds():
        if hold.intent_id == pending.intent_id and hold.reason == "GATE_UNCERTAIN":
            mark = {"hold_sha256": hold.sha256}
            with ports.state.lock(hold.sha256) as resolution:
                if resolution.commit_once("gate-hold-resolved", mark).value != mark:
                    raise OSError("gate HOLD resolution readback mismatch")


def _settle_custody(account: LockedSlot, key: str, result: PublishResult) -> PublishResult:
    if result.custody_verified:
        pending = account.pending_action()
        if pending is not None and pending.intent_id == key and pending.stage == "NATIVE":
            account.set_pending_action(pending, None)
    return result


def _settle_without_native(
    slot: LockedSlot, account: LockedSlot, ports: PublishingPorts, schedule: ScheduledSlot,
    pending: PendingAction, result: PublishResult,
) -> PublishResult:
    terminal = result.terminal
    if terminal is None or terminal.intent_sha256 is not None or slot.read("intent") is not None:
        raise ValueError("no-dispatch settlement requires a terminal without a native intent")
    proof = NoDispatchProof(slot.intent_id, schedule.slot_utc, pending.gate_invocation_sha256, terminal.sha256)
    try:
        mark = asdict(proof)
        if slot.commit_once("no-dispatch-proof", mark).value != mark:
            raise OSError("no-dispatch proof readback mismatch")
        verified = ports.verify_no_dispatch_settlement(proof) is True
    except Exception:
        verified = False
    disposition = "VERIFIED" if verified else "UNKNOWN"
    result = _hold(ports, schedule, replace(result, custody_status=disposition), result.hold_reason or terminal.reason)
    if verified and result.hold_notification_verified:
        _clear_gate_hold(account, ports, pending)
        account.set_pending_action(pending, None)
    return result


def _gate_admission_record(admission: _GateAdmission) -> dict:
    return {
        "invocation_sha256": admission.invocation_sha256,
        "audit_sha256": sha256(admission.committed_audit).hexdigest(),
        "output_sha256": sha256(admission.output).hexdigest(),
    }


def invoke_slot_gate(request: GateRequest, *, gate: CommandStandingGate, ports: PublishingPorts) -> GateCommandResult:
    """Reserve this account before invoking the standing gate for the first time."""
    schedule = ScheduledSlot(request.account_binding_sha256, request.slot_utc)
    pending = PendingAction(
        schedule.account_binding_sha256, schedule.slot_utc, schedule.intent_id, request.invocation_sha256, "GATE",
    )
    outcome = None
    with ports.state.lock(schedule.account_hold_key) as account, ports.state.lock(schedule.intent_id) as slot:
        previous = account.pending_action()
        outcome = _pending_hold(account, ports, schedule, previous)
        if outcome is not None:
            result = GateCommandResult("REFUSED", pending.gate_invocation_sha256, hold_reason=outcome.hold_reason)
        elif previous is not None or slot.read("terminal") is not None or slot.read("intent") is not None:
            result = GateCommandResult("REFUSED", pending.gate_invocation_sha256, hold_reason="GATE_READBACK_REQUIRED")
        else:
            account.set_pending_action(None, pending)
            try:
                result = gate._invoke_reserved(request, account, pending, ports.native_clock)
            except (OSError, CustodyUncertain):
                result = GateCommandResult("UNCERTAIN", pending.gate_invocation_sha256)
            if result.status == "REFUSED":
                outcome = _refusal(slot, ports, None, "GATE_REFUSED")
                outcome = _hold(ports, schedule, outcome, "GATE_REFUSED")
                if outcome.hold_notification_verified:
                    account.set_pending_action(pending, None)
                return result
            elif (admission := result.admission) is not None:
                record = _gate_admission_record(admission)
                committed = slot.commit_once("gate-admission", record)
                if not committed.created or committed.value != record:
                    outcome = _hold_gate(slot, account, ports, pending)
                    result = GateCommandResult("UNCERTAIN", pending.gate_invocation_sha256)
            else:
                if result.invocation_conflict:
                    _record_gate_conflict(slot, pending, result.invocation_sha256)
                outcome = _hold_gate(slot, account, ports, pending)
    if outcome is not None:
        _hold(ports, schedule, outcome, outcome.hold_reason)
    return result


def readback_slot_gate(
    schedule: ScheduledSlot, *, gate: CommandStandingGate, ports: PublishingPorts,
) -> GateCommandResult:
    """Reopen the original gate invocation without allowing it to admit a dispatch."""
    with ports.state.lock(schedule.account_hold_key) as account, ports.state.lock(schedule.intent_id) as slot:
        pending = account.pending_action()
        if pending is None or pending.stage != "GATE" or pending.intent_id != slot.intent_id:
            raise ValueError("no standing gate action awaits readback")
        terminal = load_terminal(slot, None)
        local_admission = slot.read("gate-admission")
        original = _original_gate_invocation(slot, pending)
        invocation = original or pending.gate_invocation_sha256
        try:
            result = gate.gate_readback(pending.intent_id, invocation)
        except (OSError, CustodyUncertain):
            result = GateCommandResult("UNCERTAIN", invocation)
        if original is None and result.invocation_conflict:
            _record_gate_conflict(slot, pending, result.invocation_sha256)
            original = result.invocation_sha256
        if original is None and local_admission is None and result.invocation_sha256 == invocation and (
            result.known_nonrelease or result.status == "ABSENT"
        ):
            _settle_gate_nonrelease(slot, account, ports, schedule, pending, result)
            return result
        if original is None and (
            (terminal is not None and terminal.status == "NOT_POSTED" and local_admission is not None)
            or (result.invocation_sha256 == invocation and (result.settled_readback or result.custody_refusal_readback)
                and result.status == "EVIDENCE_ONLY")
        ):
            outcome = PublishResult(terminal) if terminal is not None else _hold_gate(slot, account, ports, pending)
            _settle_without_native(slot, account, ports, schedule, pending, outcome)
            return result
        outcome = _hold_gate(slot, account, ports, pending)
        if original is not None:
            if result.invocation_sha256 != original:
                result = GateCommandResult("UNCERTAIN", original)
            result = replace(result, hold_reason=_GATE_CONFLICT)
    if outcome is not None:
        _hold(ports, schedule, outcome, outcome.hold_reason)
    return result


def _withdrawal(slot: LockedSlot, intent: Intent, approval: ApprovalAuthority) -> bool:
    saved = slot.read("withdrawal")
    if saved is None:
        digest = approval.withdrawal_after_dispatch(intent)
        if digest is None:
            return False
        if not is_digest(digest):
            raise ValueError("invalid withdrawal evidence")
        saved = slot.commit_once("withdrawal", {"intent_sha256": intent.sha256, "withdrawal_sha256": digest}).value
    if saved.get("intent_sha256") != intent.sha256 or not is_digest(saved.get("withdrawal_sha256")):
        raise ValueError("withdrawal readback mismatch")
    return True


def _write_custody(
    slot: LockedSlot, ports: PublishingPorts, intent: Intent, terminal: Terminal,
    reconciliation: Reconciliation | None = None, hold_reason: str | None = None,
    *, read_only: bool = False,
) -> PublishResult:
    update = LedgerUpdate(intent, terminal, reconciliation)
    try:
        mark = {"update_sha256": update.sha256}
        if slot.commit_once("custody-check", mark).value != mark:
            raise OSError("custody check binding mismatch")
        staged = slot.read("custody-staged")
        if staged is None:
            raw = history_receipt(update)
            if ports.retain_execution_receipt(update, raw) != sha256(raw).hexdigest():
                raise OSError("execution receipt readback mismatch")
            staged = slot.commit_once("custody-staged", mark).value
        if staged != mark:
            raise OSError("custody evidence binding mismatch")
        status = sync_custody(slot, ports.writer, update, read_only=read_only)
    except Exception:
        status = "UNKNOWN"
    return PublishResult(
        terminal, reconciliation, status, hold_reason or (None if status == "VERIFIED" else f"CUSTODY_{status}"),
    )


def _post_ack_hold(slot: LockedSlot, ports: PublishingPorts, intent: Intent) -> str | None:
    saved = slot.read("post-ack-health")
    if saved is None:
        try:
            clear = ports.check_account_health(intent.handoff, "after_ack") is True
        except Exception:
            clear = False
        saved = slot.commit_once("post-ack-health", {"intent_sha256": intent.sha256, "clear": clear}).value
    if saved.get("intent_sha256") != intent.sha256 or type(saved.get("clear")) is not bool:
        raise ValueError("post-ack health readback mismatch")
    return None if saved["clear"] else "ACCOUNT_HEALTH_HOLD"


def _retain_unknown_receipt(slot: LockedSlot, ports: PublishingPorts, intent: Intent, terminal: Terminal) -> bool:
    if terminal.status != "UNKNOWN":
        return True
    update = LedgerUpdate(intent, terminal, None)
    update_sha = update.sha256
    mark = {"update_sha256": update_sha}
    try:
        saved = slot.read("custody-unknown-intake")
        if saved is None:
            confirmed = ports.retain_unknown_receipt(update)
            if type(confirmed) is not str or confirmed != update_sha:
                return False
            saved = slot.commit_once("custody-unknown-intake", mark).value
        return saved == mark
    except Exception:
        return False


def _resume(
    slot: LockedSlot, account: LockedSlot, ports: PublishingPorts, intent: Intent, terminal: Terminal | None,
) -> PublishResult:
    now = _stamp(ports.clock)
    late_reason = "LATE_POSSIBLE" if terminal is not None and terminal.reason == "LATE_POSSIBLE" else None
    day_hold = None
    custody_status = "NOT_REQUESTED"
    try:
        if slot.read("custody-refusal") is not None:
            custody_status = "REFUSED"
        elif (
            slot.read("custody-check") is not None or slot.read("custody-attempt") is not None
            or (terminal is not None and terminal.status != "UNKNOWN")
        ):
            custody_status = "UNKNOWN"
    except Exception:
        custody_status = "UNKNOWN"
    try:
        day_hold = next((hold for hold in account.day_holds() if hold.intent_id == slot.intent_id), None)
        if day_hold is not None:
            late_reason = "LATE_POSSIBLE"
        elif late_reason is not None:
            day_hold = _hold_late_day(account, ports, intent)
        if any(receipt.state == "LATE_POSSIBLE" for receipt in ports.dispatch_evidence(intent.handoff.intent_id)):
            late_reason = "LATE_POSSIBLE"
            day_hold = day_hold or _hold_late_day(account, ports, intent)
    except Exception:
        reason = late_reason or "NATIVE_EVIDENCE_READBACK_UNCERTAIN"
        terminal = terminal or record_outcome(slot, intent, None, now, force_unknown=reason)
        if not _retain_unknown_receipt(slot, ports, intent, terminal):
            custody_status = "UNKNOWN"
        return PublishResult(terminal, custody_status=custody_status, hold_reason=reason, day_hold=day_hold)
    if terminal is None:
        terminal = record_outcome(slot, intent, None, now, force_unknown=late_reason or "INTERRUPTED_AFTER_INTENT")
    intake_verified = _retain_unknown_receipt(slot, ports, intent, terminal)
    if not intake_verified:
        custody_status = "UNKNOWN"
    try:
        evidence = terminal.evidence
        withdrawal = (evidence is None or evidence.native_presses != 0) and _withdrawal(slot, intent, ports.approval)
        if terminal.status == "UNKNOWN":
            resolution = reconcile_unknown(slot, intent, ports.observe_read_only, lambda: _stamp(ports.clock))
            if resolution is None or not intake_verified:
                return PublishResult(
                    terminal, resolution, custody_status=custody_status,
                    hold_reason=late_reason or terminal.reason, day_hold=day_hold,
                )
            health_hold = _post_ack_hold(slot, ports, intent) if resolution.status == "CONFIRMED" else None
            result = _write_custody(
                slot, ports, intent, terminal, resolution, late_reason or ("LATE_WITHDRAWAL" if withdrawal else health_hold),
                read_only=True,
            )
            return replace(result, day_hold=day_hold)
        if withdrawal:
            # Retain the known terminal. The observation can only read the platform.
            ports.observe_read_only(intent, terminal)
            result = _write_custody(
                slot, ports, intent, terminal, hold_reason=late_reason or "LATE_WITHDRAWAL", read_only=True,
            )
            return replace(result, day_hold=day_hold)
        if terminal.status == "CONFIRMED":
            result = _write_custody(
                slot, ports, intent, terminal, hold_reason=late_reason or _post_ack_hold(slot, ports, intent),
                read_only=True,
            )
            return replace(result, day_hold=day_hold)
    except Exception:
        return PublishResult(
            terminal, custody_status=custody_status, hold_reason=late_reason or "RECONCILIATION_UNCERTAIN",
            day_hold=day_hold,
        )
    result = _write_custody(slot, ports, intent, terminal, hold_reason=late_reason or terminal.reason, read_only=True)
    return replace(result, day_hold=day_hold)


def _dispatch(
    slot: LockedSlot, account: LockedSlot, ports: PublishingPorts, schedule: ScheduledSlot, intent: Intent,
    target: NativeTarget,
) -> PublishResult:
    handoff = intent.handoff
    claimed = claim_failed = False
    events: list[Event] = []
    late = False
    day_hold: DayHold | None = None

    def claim(candidate: SlotHandoff, candidate_target: NativeTarget) -> bool:
        nonlocal claimed, claim_failed
        if claimed or claim_failed or candidate != handoff or candidate_target != target:
            return False
        try:
            if not _in_window(handoff, _stamp(ports.clock)) or slot.read("intent") is not None:
                return False
            pending = account.pending_action()
            gate_pending = PendingAction(
                schedule.account_binding_sha256, schedule.slot_utc, slot.intent_id, intent.gate_invocation_sha256, "GATE",
            )
            if pending is not None and pending != gate_pending:
                return False
            account.set_pending_action(pending, replace(gate_pending, stage="NATIVE"))
            receipt = slot.commit_once("intent", asdict(intent))
            claimed = receipt.created and receipt.value == asdict(intent)
            claim_failed = not claimed
            return claimed
        except Exception:
            claim_failed = True
            return False

    def authorize(event: Event, emit: Emit) -> bool:
        remaining = ("press", "release")[len(events):]
        if not claimed or not remaining or event != remaining[0]:
            return False

        def emit_with_proof(proof: ApprovalProof) -> bool:
            if (
                not _fresh(proof, handoff, ports.clock)
                or not _in_window(handoff, _stamp(ports.clock))
                or not _live_matches(ports, intent)
                or (event == "press" and ports.check_account_health(handoff, "before_submit") is not True)
                or ("press", "release")[len(events):] != remaining
            ):
                return False
            try:
                require_current_day_grant(ports.grants, intent, ports.clock)
            except (CustodyRefused, OSError, ValueError):
                return False
            if not _in_window(handoff, _stamp(ports.clock)):
                return False
            events.append(event)
            return emit(proof.head_sha256)

        return ports.approval.dispatch_with_current_approval(
            handoff, grant_authority_sha256=handoff.approval_authority_sha256, clock=ports.clock, emit=emit_with_proof,
        ) is True

    def day_is_open(utc_day: date) -> bool:
        return utc_day == parse_utc(schedule.slot_utc).date() and _active_hold(account, ports, schedule) is None

    def mark_late(utc_day: date, key: str, receipt: NativeEventEvidence) -> None:
        nonlocal late, day_hold
        if (
            not claimed or key != slot.intent_id or utc_day != parse_utc(schedule.slot_utc).date()
            or receipt.state != "LATE_POSSIBLE"
        ):
            raise ValueError("native hold receipt binding mismatch")
        late = True
        day_hold = _hold_late_day(account, ports, intent)
        if not _notify_master_once(ports, day_hold):
            raise OSError("Master notification readback missing")

    native_failed = near_cutoff = False
    try:
        transport = ports.guarded_transport(intent, authorize, day_is_open, mark_late)
        if transport is None:
            return _refusal(slot, ports, handoff, "MISSING_NATIVE_TRANSPORT")
        native_result = ports.dispatch_attempt(
            handoff, target=target, clock=ports.native_clock, claim_intent=claim, transport=transport,
        )
        late = late or native_result.hold_day is True or native_result.notify_master is True
        near_cutoff = native_result.reason == "NEAR_CUTOFF"
        state = native_result.state
        proven_zero = type(state) is int and state == 0 and not late and not near_cutoff
        native_failed = not proven_zero and state != "UNKNOWN"
    except Exception:
        proven_zero = False
        native_failed = True
    if claim_failed:
        return PublishResult(None, hold_reason="INTENT_READBACK_UNCERTAIN")
    if not claimed:
        return _refusal(slot, ports, handoff, "NATIVE_GUARD_HELD", uncertain=not proven_zero)

    evidence = None
    forced = "NATIVE_RESULT_UNCERTAIN" if native_failed else None
    try:
        receipts = ports.dispatch_evidence(handoff.intent_id)
        if any(receipt.state == "LATE_POSSIBLE" for receipt in receipts):
            late = True
        evidence = ports.post_evidence(intent)
        enqueued = tuple(receipt.event for receipt in receipts if receipt.state == "ENQUEUED")
        if not receipts:
            forced = "NATIVE_EVIDENCE_READBACK_UNCERTAIN"
        if evidence is not None and (
            (evidence.native_presses == 0 and (enqueued or not proven_zero))
            or (evidence.native_press_pairs == 1 and (enqueued != ("press", "release") or proven_zero))
        ):
            forced = "NATIVE_COUNTERS_UNCERTAIN"
        if not proven_zero and _withdrawal(slot, intent, ports.approval):
            forced = "LATE_WITHDRAWAL"
    except Exception:
        forced = "POST_DISPATCH_EVIDENCE_UNCERTAIN"
    if late:
        forced = "LATE_POSSIBLE"
        try:
            day_hold = day_hold or _hold_late_day(account, ports, intent)
        except Exception:
            # Keep the late terminal and the pending action if the day hold cannot be read back.
            pass
    elif near_cutoff:
        forced = "NEAR_CUTOFF"
    terminal = record_outcome(slot, intent, evidence, _stamp(ports.clock), force_unknown=forced)
    if terminal.status == "UNKNOWN":
        custody_status = "NOT_REQUESTED" if _retain_unknown_receipt(slot, ports, intent, terminal) else "UNKNOWN"
        if terminal.evidence is not None and terminal.evidence.acknowledged is True:
            try:
                _post_ack_hold(slot, ports, intent)
            except Exception:
                reason = "LATE_POSSIBLE" if late else "ACCOUNT_HEALTH_UNCERTAIN"
                return PublishResult(terminal, custody_status=custody_status, hold_reason=reason, day_hold=day_hold)
        return PublishResult(terminal, custody_status=custody_status, hold_reason=terminal.reason, day_hold=day_hold)
    try:
        reason = _post_ack_hold(slot, ports, intent) if terminal.status == "CONFIRMED" else terminal.reason
    except Exception:
        reason = "ACCOUNT_HEALTH_UNCERTAIN"
    return _write_custody(slot, ports, intent, terminal, hold_reason=reason)


def _publish_locked(
    slot: LockedSlot, account: LockedSlot, ports: PublishingPorts, schedule: ScheduledSlot,
    payload: bytes | str, decision: GateCommandResult | None,
) -> PublishResult:
    raw = slot.read("intent")
    intent = None if raw is None else Intent.from_record(raw)
    terminal = load_terminal(slot, intent)
    if intent is not None:
        if intent.handoff.intent_id != slot.intent_id:
            raise ValueError("intent stored under the wrong slot key")
        try:
            same_handoff = SlotHandoff.from_json(payload) == intent.handoff
        except ValueError:
            same_handoff = False
        result = _settle_custody(account, slot.intent_id, _resume(slot, account, ports, intent, terminal))
        if not same_handoff:
            if result.hold_reason == "LATE_POSSIBLE":
                return result
            return replace(result, hold_reason="HANDOFF_CHANGED")
        return result
    pending = account.pending_action()
    blocked = _pending_hold(account, ports, schedule, pending)
    if blocked is not None:
        return replace(blocked, terminal=terminal)
    if terminal is not None:
        reason = "GATE_REFUSED" if slot.read("gate-nonrelease") is not None else terminal.reason
        return PublishResult(terminal, hold_reason=reason)
    if pending is not None and pending.stage == "NATIVE":
        return _refusal(slot, ports, None, "INTENT_VERIFIED_ABSENT")
    if isinstance(decision, GateCommandResult):
        if decision.status == "UNCERTAIN" and is_digest(decision.invocation_sha256):
            gate_pending = PendingAction(
                schedule.account_binding_sha256, schedule.slot_utc, slot.intent_id, decision.invocation_sha256, "GATE",
            )
            return _hold_gate(slot, account, ports, gate_pending)
        admission = decision.admission
        if pending is not None and admission is None:
            return _hold_gate(slot, account, ports, pending)
    else:
        admission = None
    try:
        handoff = SlotHandoff.from_json(payload)
    except ValueError:
        return _refusal(slot, ports, None, "INVALID_HANDOFF")
    if handoff.intent_id != slot.intent_id:
        return _refusal(slot, ports, None, "SCHEDULE_BINDING_MISMATCH")
    if handoff.gate_decision != "RELEASED":
        return _refusal(
            slot, ports, handoff, handoff.gate_decision, uncertain=handoff.gate_decision == "AUDIT_STATE_UNCERTAIN",
        )

    if (
        admission is None or pending is None or admission.invocation_sha256 != pending.gate_invocation_sha256
        or slot.read("gate-admission") != _gate_admission_record(admission)
    ):
        return _refusal(slot, ports, None, "RELEASE_EVIDENCE_UNVERIFIED")
    now = _stamp(ports.clock)
    try:
        sealed = ports.sealed_inputs(schedule)
        verified = sealed is not None and _join_release(handoff, sealed, admission, now)
    except Exception:
        verified = False
    if not verified:
        return _refusal(slot, ports, None, "RELEASE_EVIDENCE_UNVERIFIED")
    if not _in_window(handoff, now):
        return _refusal(slot, ports, handoff, "OUTSIDE_SLOT_WINDOW")
    intent = Intent(
        handoff, sealed.grant_sha256, sealed.document_sha256, sealed.gate_invocation_sha256,
        sealed.ledger_preimage_sha256, sealed.permalink_prefix, now,
    )
    try:
        require_current_day_grant(ports.grants, intent, ports.clock)
        proof = ports.approval.verify_current_approval(
            handoff, grant_authority_sha256=sealed.authority_sha256, clock=ports.clock,
        )
        ready = (
            _fresh(proof, handoff, ports.clock)
            and ports.check_account_health(handoff, "admission") is True
            and _live_matches(ports, intent)
            and ports.writer.check_ready(slot.intent_id, sealed.ledger_preimage_sha256) is True
            and sealed.target is not None
        )
    except Exception:
        ready = False
    if not ready:
        return _refusal(slot, ports, handoff, "DISPATCH_ADMISSION_HELD")
    result = _dispatch(slot, account, ports, schedule, intent, sealed.target)
    return _settle_custody(account, slot.intent_id, result)


def publish_slot(
    schedule: ScheduledSlot, payload: bytes | str, decision: GateCommandResult | None,
    *, ports: PublishingPorts,
) -> PublishResult:
    """Run one sealed slot or reopen its immutable intent for read-only recovery."""
    key = schedule.intent_id
    if not _has_capabilities(ports):
        return _hold(ports, schedule, PublishResult(None), "MISSING_RUNTIME_CAPABILITY")
    try:
        with ports.state.lock(schedule.account_hold_key) as account, ports.state.lock(key) as slot:
            result = _publish_locked(slot, account, ports, schedule, payload, decision)
            terminal = result.terminal
            pending = account.pending_action()
            if (
                terminal is not None and terminal.status == "NOT_POSTED" and terminal.intent_sha256 is None
                and pending is not None and pending.intent_id == key
                and (pending.stage == "NATIVE" or slot.read("gate-admission") is not None)
            ):
                return _settle_without_native(slot, account, ports, schedule, pending, result)
    except SlotBusy:
        return PublishResult(None, hold_reason="SLOT_BUSY")
    except Exception:
        return _hold(ports, schedule, PublishResult(None, custody_status="UNKNOWN"), "OPERATOR_STATE_UNCERTAIN")
    if result.hold_reason is not None:
        return _hold(ports, schedule, result, result.hold_reason)
    return result
