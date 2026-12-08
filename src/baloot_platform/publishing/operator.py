"""Run the protected publishing handoff with explicit runtime capabilities."""

from __future__ import annotations

from base64 import b64decode
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
import re
from typing import TYPE_CHECKING, Literal, Protocol

from .contracts import SlotHandoff, _PACKET_ID, _unique_members, derive_intent_id, parse_utc
from .outcome import (
    CommandReply, CustodyUncertain, CustodyWriter, DayHold, DispatchEvidence, Intent, LedgerUpdate, LockedSlot,
    Reconciliation, ResolutionEvidence, SlotBusy, SlotState, Terminal, _decode_command_line, _encode, history_receipt,
    is_digest, load_terminal, observed_time, reconcile_unknown, record_outcome, record_refusal, sync_custody,
)

if TYPE_CHECKING:
    from .native_submit import ClockReading, NativeEventEvidence, NativeTarget, NativeTransport


Clock = Callable[[], datetime]
Event = Literal["press", "release"]
Checkpoint = Literal["admission", "before_submit", "after_ack"]
Emit = Callable[[str], bool]
AuthorizeEvent = Callable[[Event, Emit], bool]
_APPROVAL_MAX_AGE = timedelta(seconds=60)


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
class StandingDecision:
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
        observed_time(self.studio_observed_at_utc)


GateCommandStatus = Literal["ADMITTED", "EVIDENCE_ONLY", "REFUSED", "UNCERTAIN", "ABSENT"]


@dataclass(frozen=True, slots=True)
class GateCommandResult:
    status: GateCommandStatus
    invocation_sha256: str | None = None
    gate_exit_status: int | None = None
    decision: str | None = None
    audit_bytes: bytes | None = None
    hold_reason: str | None = None

    @property
    def admission(self) -> StandingDecision | None:
        if (
            self.status != "ADMITTED" or self.gate_exit_status != 0 or self.decision != "RELEASED"
            or self.invocation_sha256 is None or self.audit_bytes is None
        ):
            return None
        audit = _decode_command_line(self.audit_bytes)
        output = _encode({"decision": self.decision, "reasons": audit["reasons"], "auditRow": audit})
        return StandingDecision(self.invocation_sha256, self.gate_exit_status, output, self.audit_bytes)


def _verified_audit(value: object) -> tuple[bytes, dict]:
    if type(value) is not dict or value.keys() != {
        "attempt_id", "record_name", "sha256", "record_count", "pending_count", "bytes_b64",
    }:
        raise ValueError("invalid gate audit envelope")
    raw = b64decode(value["bytes_b64"], validate=True)
    audit = _decode_command_line(raw)
    digest = sha256(raw).hexdigest()
    attempt = value["attempt_id"]
    if (
        type(attempt) is not str or not re.fullmatch(r"[0-9a-f]{32}", attempt)
        or audit.get("auditAttemptId") != attempt
        or value["record_name"] != f"{digest}-{attempt}.json" or value["sha256"] != digest
        or type(value["record_count"]) is not int or value["record_count"] != 1
        or type(value["pending_count"]) is not int or value["pending_count"] != 0
    ):
        raise ValueError("gate audit receipt readback mismatch")
    return raw, audit


@dataclass(frozen=True, slots=True)
class CommandStandingGate:
    """Map the protected version 1 standing gate commands without replay."""

    exchange: Callable[[bytes], CommandReply]

    def gate_invoke(self, request: GateRequest) -> GateCommandResult:
        result = self._exchange("gate_invoke", asdict(request))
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
        return result

    def gate_readback(self, intent_id: str, invocation_sha256: str) -> GateCommandResult:
        if not is_digest(intent_id) or not is_digest(invocation_sha256):
            raise ValueError("invalid standing gate readback key")
        return self._exchange("gate_readback", {"intent_id": intent_id, "invocation_sha256": invocation_sha256})

    def _exchange(self, operation: str, fields: dict) -> GateCommandResult:
        reply = self.exchange(_encode({"schema_version": 1, "operation": operation, **fields}))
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
            if not reply.stdout and status in ("REFUSED", "UNCERTAIN", "ABSENT"):
                return GateCommandResult(status, invocation_sha256=fields.get("invocation_sha256"))
            value = _decode_command_line(reply.stdout)
            if (
                value.keys() != {
                    "schema_version", "operation", "invocation_sha256", "gate_exit_status", "decision",
                    "audit", "hold_reason", "timing",
                }
                or type(value["schema_version"]) is not int or value["schema_version"] != 1
                or value["operation"] != operation
            ):
                raise ValueError("invalid gate command response shape")
            invocation, exit_status = value["invocation_sha256"], value["gate_exit_status"]
            decision, hold_reason = value["decision"], value["hold_reason"]
            if (
                (invocation is not None and not is_digest(invocation))
                or (readback and invocation != fields["invocation_sha256"])
                or (exit_status is not None and type(exit_status) is not int)
                or (decision is not None and type(decision) is not str)
                or (hold_reason is not None and type(hold_reason) is not str)
                or (value["timing"] is not None and type(value["timing"]) is not dict)
            ):
                raise ValueError("invalid gate command response binding")
            raw, audit = (None, {}) if value["audit"] is None else _verified_audit(value["audit"])
            if status == "ADMITTED" and (
                exit_status != 0 or decision != "RELEASED" or invocation is None or raw is None or hold_reason is not None
                or audit.get("decision") != decision or audit.get("reasons") != []
            ):
                raise ValueError("gate command did not prove original admission")
            if status == "ABSENT" and raw is not None:
                raise ValueError("gate absence contains audit evidence")
            return GateCommandResult(status, invocation, exit_status, decision, raw, hold_reason)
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


class DispatchOnce(Protocol):
    def __call__(
        self, handoff: SlotHandoff, *, target: NativeTarget,
        claim_intent: Callable[[SlotHandoff, NativeTarget], bool],
        clock: Callable[[], ClockReading], transport: NativeTransport,
    ) -> Literal[0, "UNKNOWN"]: ...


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
    dispatch_once: DispatchOnce
    guarded_transport: Callable[
        [Intent, AuthorizeEvent, Callable[[date], bool], Callable[[date, str, NativeEventEvidence], None]],
        NativeTransport,
    ]
    # Reopen the transport's durable records directly, keyed by its intent ID.
    dispatch_evidence: Callable[[str], Sequence[NativeEventEvidence]]
    post_evidence: Callable[[Intent], DispatchEvidence | None]
    observe_read_only: Callable[[Intent, Terminal], ResolutionEvidence | None]
    writer: CustodyWriter
    # Commit and read back the gate receipt under the independently verified execution pin.
    retain_execution_receipt: Callable[[LedgerUpdate, bytes], str]
    # Both ports bind their receipts to the immutable hold digest.
    owner_cleared: Callable[[DayHold], bool]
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


def _join_release(handoff: SlotHandoff, sealed: SealedSlot, decision: StandingDecision, now: str) -> bool:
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
        result != {"decision": "RELEASED", "reasons": [], "auditRow": audit}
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
        getattr(ports.approval, "withdrawal_after_dispatch", None), ports.dispatch_once, ports.guarded_transport,
        ports.dispatch_evidence, ports.post_evidence, ports.observe_read_only, getattr(ports.writer, "check_ready", None),
        getattr(ports.writer, "compare_and_append", None), getattr(ports.writer, "readback", None),
        ports.retain_execution_receipt, ports.owner_cleared, ports.notify_master, ports.revoke_grant, ports.alert,
    ))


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
            if ports.notify_master(result.day_hold) is not True:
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


def _hold_late_day(account: LockedSlot, ports: PublishingPorts, intent: Intent) -> DayHold:
    handoff = intent.handoff
    hold = DayHold(handoff.account_binding_sha256, handoff.slot_utc, handoff.intent_id)
    cleared = next((
        old for old in account.day_holds()
        if old.utc_day == hold.utc_day and old.slot_utc < hold.slot_utc and ports.owner_cleared(old) is True
    ), None)
    return account.hold_day(hold, cleared=cleared)


def _active_hold(account: LockedSlot, ports: PublishingPorts, schedule: ScheduledSlot) -> DayHold | None:
    for hold in account.day_holds():
        if hold.account_binding_sha256 != schedule.account_binding_sha256:
            raise ValueError("day hold account mismatch")
        if ports.owner_cleared(hold) is not True:
            return hold
    return None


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
        if not read_only:
            raw = history_receipt(update)
            if ports.retain_execution_receipt(update, raw) != sha256(raw).hexdigest():
                raise OSError("execution receipt readback mismatch")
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


def _resume(
    slot: LockedSlot, account: LockedSlot, ports: PublishingPorts, intent: Intent, terminal: Terminal | None,
) -> PublishResult:
    now = _stamp(ports.clock)
    late_reason = None
    day_hold = None
    try:
        day_hold = next((hold for hold in account.day_holds() if hold.intent_id == slot.intent_id), None)
        if day_hold is not None:
            late_reason = "LATE_POSSIBLE"
        if any(receipt.state == "LATE_POSSIBLE" for receipt in ports.dispatch_evidence(intent.handoff.intent_id)):
            late_reason = "LATE_POSSIBLE"
            day_hold = day_hold or _hold_late_day(account, ports, intent)
    except Exception:
        reason = late_reason or "NATIVE_EVIDENCE_READBACK_UNCERTAIN"
        terminal = terminal or record_outcome(slot, intent, None, now, force_unknown=reason)
        return PublishResult(terminal, hold_reason=reason)
    if terminal is None:
        terminal = record_outcome(slot, intent, None, now, force_unknown=late_reason or "INTERRUPTED_AFTER_INTENT")
    try:
        evidence = terminal.evidence
        withdrawal = (evidence is None or evidence.native_presses != 0) and _withdrawal(slot, intent, ports.approval)
        if terminal.status == "UNKNOWN":
            resolution = reconcile_unknown(slot, intent, ports.observe_read_only, lambda: _stamp(ports.clock))
            if resolution is None:
                return PublishResult(terminal, hold_reason=late_reason or terminal.reason, day_hold=day_hold)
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
        return PublishResult(terminal, hold_reason=late_reason or "RECONCILIATION_UNCERTAIN", day_hold=day_hold)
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
                or not _in_window(handoff, _stamp(ports.clock))
                or ("press", "release")[len(events):] != remaining
            ):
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
        if ports.notify_master(day_hold) is not True:
            raise OSError("Master notification readback missing")

    native_failed = False
    try:
        transport = ports.guarded_transport(intent, authorize, day_is_open, mark_late)
        if transport is None:
            return _refusal(slot, ports, handoff, "MISSING_NATIVE_TRANSPORT")
        native_result = ports.dispatch_once(
            handoff, target=target, clock=ports.native_clock, claim_intent=claim, transport=transport,
        )
        proven_zero = type(native_result) is int and native_result == 0
        native_failed = not proven_zero and native_result != "UNKNOWN"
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
            day_hold = day_hold or _hold_late_day(account, ports, intent)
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
    terminal = record_outcome(slot, intent, evidence, _stamp(ports.clock), force_unknown=forced)
    if terminal.status == "UNKNOWN":
        if terminal.evidence is not None and terminal.evidence.acknowledged is True:
            try:
                _post_ack_hold(slot, ports, intent)
            except Exception:
                reason = "LATE_POSSIBLE" if late else "ACCOUNT_HEALTH_UNCERTAIN"
                return PublishResult(terminal, hold_reason=reason, day_hold=day_hold)
        return PublishResult(terminal, hold_reason=terminal.reason, day_hold=day_hold)
    try:
        reason = _post_ack_hold(slot, ports, intent) if terminal.status == "CONFIRMED" else terminal.reason
    except Exception:
        reason = "ACCOUNT_HEALTH_UNCERTAIN"
    return _write_custody(slot, ports, intent, terminal, hold_reason=reason)


def _publish_locked(
    slot: LockedSlot, account: LockedSlot, ports: PublishingPorts, schedule: ScheduledSlot,
    payload: bytes | str, decision: StandingDecision | None,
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
        result = _resume(slot, account, ports, intent, terminal)
        if not same_handoff:
            if result.hold_reason == "LATE_POSSIBLE":
                return result
            return replace(result, hold_reason="HANDOFF_CHANGED")
        return result
    active = _active_hold(account, ports, schedule)
    if active is not None:
        return PublishResult(terminal, hold_reason="DAY_HELD_LATE_POSSIBLE", day_hold=active)
    if terminal is not None:
        return PublishResult(terminal, hold_reason=terminal.reason)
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

    now = _stamp(ports.clock)
    try:
        sealed = ports.sealed_inputs(schedule)
        verified = sealed is not None and decision is not None and _join_release(handoff, sealed, decision, now)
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
    return _dispatch(slot, account, ports, schedule, intent, sealed.target)


def publish_slot(
    schedule: ScheduledSlot, payload: bytes | str, decision: StandingDecision | None, *, ports: PublishingPorts,
) -> PublishResult:
    """Run one sealed slot or reopen its immutable intent for read-only recovery."""
    key = schedule.intent_id
    if not _has_capabilities(ports):
        return _hold(ports, schedule, PublishResult(None), "MISSING_RUNTIME_CAPABILITY")
    try:
        with ports.state.lock(schedule.account_hold_key) as account, ports.state.lock(key) as slot:
            result = _publish_locked(slot, account, ports, schedule, payload, decision)
    except SlotBusy:
        return PublishResult(None, hold_reason="SLOT_BUSY")
    except Exception:
        return _hold(ports, schedule, PublishResult(None), "OPERATOR_STATE_UNCERTAIN")
    if result.hold_reason is not None:
        return _hold(ports, schedule, result, result.hold_reason)
    return result
