"""Run the protected publishing handoff with explicit runtime capabilities."""

from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from hashlib import sha256
import json
from typing import Literal, Protocol

from .contracts import SlotHandoff, _unique_members, derive_intent_id, parse_utc
from .outcome import (
    CustodyWriter, DispatchEvidence, Intent, LedgerUpdate, LockedSlot, Reconciliation, ResolutionEvidence,
    SlotBusy, SlotState, Terminal, is_digest, load_terminal, observed_time, reconcile_unknown, record_outcome,
    record_refusal, sync_custody,
)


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


@dataclass(frozen=True, slots=True)
class StandingDecision:
    invocation_sha256: str
    exit_status: int
    output: bytes
    committed_audit: bytes | None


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
    target: object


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
        self, handoff: SlotHandoff, *, target: object,
        claim_intent: Callable[[SlotHandoff, object], bool], clock: Clock, transport: object,
    ) -> Literal[0, "UNKNOWN"]: ...


@dataclass(frozen=True, slots=True)
class PublishingPorts:
    clock: Clock
    state: SlotState
    sealed_inputs: Callable[[ScheduledSlot], SealedSlot | None]
    # This port supplies readbacks from an owned document and an active grant.
    verify_live: Callable[[Intent], LiveSlot | None]
    check_account_health: Callable[[SlotHandoff, Checkpoint], bool]
    approval: ApprovalAuthority
    dispatch_once: DispatchOnce
    guarded_transport: Callable[[Intent, AuthorizeEvent], object]
    dispatch_evidence: Callable[[Intent], DispatchEvidence | None]
    observe_read_only: Callable[[Intent, Terminal], ResolutionEvidence | None]
    writer: CustodyWriter
    revoke_grant: Callable[[ScheduledSlot, str], bool]
    alert: Callable[[str, str], bool]


@dataclass(frozen=True, slots=True)
class PublishResult:
    terminal: Terminal | None
    reconciliation: Reconciliation | None = None
    custody_verified: bool = False
    hold_reason: str | None = None
    hold_notification_verified: bool = False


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
        ports.clock, getattr(ports.state, "lock", None), ports.sealed_inputs, ports.verify_live,
        ports.check_account_health, getattr(ports.approval, "verify_current_approval", None),
        getattr(ports.approval, "dispatch_with_current_approval", None),
        getattr(ports.approval, "withdrawal_after_dispatch", None), ports.dispatch_once, ports.guarded_transport,
        ports.dispatch_evidence, ports.observe_read_only, getattr(ports.writer, "check_ready", None),
        getattr(ports.writer, "compare_and_append", None), getattr(ports.writer, "readback", None),
        ports.revoke_grant, ports.alert,
    ))


def _hold(ports: PublishingPorts, schedule: ScheduledSlot, result: PublishResult, reason: str) -> PublishResult:
    try:
        revoked = ports.revoke_grant(schedule, reason) is True
    except Exception:
        revoked = False
    try:
        notified = ports.alert(schedule.intent_id, reason) is True
    except Exception:
        notified = False
    return PublishResult(result.terminal, result.reconciliation, result.custody_verified, reason, revoked and notified)


def _refusal(
    slot: LockedSlot, ports: PublishingPorts, handoff: SlotHandoff | None, reason: str, *, uncertain: bool = False,
) -> PublishResult:
    return PublishResult(
        record_refusal(slot, handoff, _stamp(ports.clock), reason, uncertain=uncertain), hold_reason=reason,
    )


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
    try:
        verified = sync_custody(slot, ports.writer, LedgerUpdate(intent, terminal, reconciliation), read_only=read_only)
    except Exception:
        verified = False
    return PublishResult(terminal, reconciliation, verified, hold_reason or (None if verified else "CUSTODY_UNCERTAIN"))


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
    slot: LockedSlot, ports: PublishingPorts, intent: Intent, terminal: Terminal | None, *, read_only: bool,
) -> PublishResult:
    now = _stamp(ports.clock)
    if terminal is None:
        terminal = record_outcome(slot, intent, None, now, force_unknown="INTERRUPTED_AFTER_INTENT")
    try:
        evidence = terminal.evidence
        withdrawal = (evidence is None or evidence.native_presses != 0) and _withdrawal(slot, intent, ports.approval)
        if terminal.status == "UNKNOWN":
            resolution = reconcile_unknown(slot, intent, ports.observe_read_only, lambda: _stamp(ports.clock))
            if resolution is None:
                return PublishResult(terminal, hold_reason=terminal.reason)
            health_hold = _post_ack_hold(slot, ports, intent) if resolution.status == "CONFIRMED" else None
            return _write_custody(
                slot, ports, intent, terminal, resolution, "LATE_WITHDRAWAL" if withdrawal else health_hold,
                read_only=read_only,
            )
        if withdrawal:
            # Retain the known terminal. The observation can only read the platform.
            ports.observe_read_only(intent, terminal)
            return _write_custody(slot, ports, intent, terminal, hold_reason="LATE_WITHDRAWAL", read_only=True)
        if terminal.status == "CONFIRMED":
            return _write_custody(
                slot, ports, intent, terminal, hold_reason=_post_ack_hold(slot, ports, intent), read_only=read_only,
            )
    except Exception:
        return PublishResult(terminal, hold_reason="RECONCILIATION_UNCERTAIN")
    return _write_custody(slot, ports, intent, terminal, hold_reason=terminal.reason, read_only=read_only)


def _dispatch(slot: LockedSlot, ports: PublishingPorts, intent: Intent, target: object) -> PublishResult:
    handoff = intent.handoff
    claimed = claim_failed = False
    events: list[Event] = []

    def claim(candidate: SlotHandoff, candidate_target: object) -> bool:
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

    native_failed = False
    try:
        transport = ports.guarded_transport(intent, authorize)
        if transport is None:
            return _refusal(slot, ports, handoff, "MISSING_NATIVE_TRANSPORT")
        native_result = ports.dispatch_once(
            handoff, target=target, clock=ports.clock, claim_intent=claim, transport=transport,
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
        evidence = ports.dispatch_evidence(intent)
        if evidence is not None and (
            (evidence.native_presses == 0 and (events or not proven_zero))
            or (evidence.native_press_pairs == 1 and (events != ["press", "release"] or proven_zero))
        ):
            forced = "NATIVE_COUNTERS_UNCERTAIN"
        if not proven_zero and _withdrawal(slot, intent, ports.approval):
            forced = "LATE_WITHDRAWAL"
    except Exception:
        forced = "POST_DISPATCH_EVIDENCE_UNCERTAIN"
    terminal = record_outcome(slot, intent, evidence, _stamp(ports.clock), force_unknown=forced)
    if terminal.status == "UNKNOWN":
        if terminal.evidence is not None and terminal.evidence.acknowledged is True:
            try:
                _post_ack_hold(slot, ports, intent)
            except Exception:
                return PublishResult(terminal, hold_reason="ACCOUNT_HEALTH_UNCERTAIN")
        return PublishResult(terminal, hold_reason=terminal.reason)
    try:
        reason = _post_ack_hold(slot, ports, intent) if terminal.status == "CONFIRMED" else terminal.reason
    except Exception:
        reason = "ACCOUNT_HEALTH_UNCERTAIN"
    return _write_custody(slot, ports, intent, terminal, hold_reason=reason)


def _publish_locked(
    slot: LockedSlot, ports: PublishingPorts, payload: bytes | str, decision: StandingDecision | None,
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
        result = _resume(slot, ports, intent, terminal, read_only=not same_handoff)
        if not same_handoff:
            return PublishResult(result.terminal, result.reconciliation, result.custody_verified, "HANDOFF_CHANGED")
        return result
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

    schedule = ScheduledSlot(handoff.account_binding_sha256, handoff.slot_utc)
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
    return _dispatch(slot, ports, intent, sealed.target)


def publish_slot(
    schedule: ScheduledSlot, payload: bytes | str, decision: StandingDecision | None, *, ports: PublishingPorts,
) -> PublishResult:
    """Run one sealed slot or reopen its immutable intent for read-only recovery."""
    key = schedule.intent_id
    if not _has_capabilities(ports):
        return _hold(ports, schedule, PublishResult(None), "MISSING_RUNTIME_CAPABILITY")
    try:
        with ports.state.lock(key) as slot:
            result = _publish_locked(slot, ports, payload, decision)
    except SlotBusy:
        return PublishResult(None, hold_reason="SLOT_BUSY")
    except Exception:
        return _hold(ports, schedule, PublishResult(None), "OPERATOR_STATE_UNCERTAIN")
    if result.hold_reason is not None:
        return _hold(ports, schedule, result, result.hold_reason)
    return result
