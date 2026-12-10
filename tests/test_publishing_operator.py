from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
from subprocess import TimeoutExpired
from threading import Event
from types import SimpleNamespace

import pytest

from baloot_platform.publishing.contracts import SlotHandoff, derive_intent_id
from baloot_platform.publishing.operator import (
    LiveSlot, PublishingPorts, ScheduledSlot, SealedSlot,
    invoke_slot_gate, publish_slot, readback_slot_gate,
)
from baloot_platform.publishing.outcome import (
    CommandCustodyWriter, CommandReply, DayGrantIssue, DayGrantRevocation, DispatchEvidence, FileSlotState,
    LedgerReadback, LedgerUpdate, PostProof, ResolutionEvidence, VerifiedDayGrant, _FileSlot,
)


class SimulatedCrash(BaseException):
    pass


_CLOCK_EPOCH = datetime.fromisoformat("2000-01-01T00:00:00Z")


def clock_sample(utc):
    return SimpleNamespace(utc=utc, monotonic=utc - _CLOCK_EPOCH, continuity_id="fixture-clock")


@dataclass
class ApprovalRead:
    head_sha256: str
    read_at_utc: datetime


@dataclass(frozen=True)
class FixtureDecision:
    invocation_sha256: str
    exit_status: int
    output: bytes
    committed_audit: bytes
    verified_at_pc_utc: str


@dataclass(frozen=True)
class FixtureGateRequest:
    account_binding_sha256: str
    slot_utc: str
    studio_observed_at_utc: str

    @property
    def intent_id(self):
        return derive_intent_id(self.account_binding_sha256, self.slot_utc)

    @property
    def invocation_sha256(self):
        return sha256(gate_wire(asdict(self))).hexdigest()


@dataclass(frozen=True)
class FixtureGateResult:
    status: str
    invocation_sha256: str
    admission: FixtureDecision | None = None
    decision: dict | None = None
    audit_bytes: bytes | None = None
    hold_reason: str | None = None
    known_nonrelease: bool = False
    custody_refusal_readback: bool = False
    gate_exit_status: int | None = None
    child_timing: SimpleNamespace | None = None
    tower_response_utc: str | None = None

    @property
    def invocation_conflict(self):
        return self.hold_reason == "GATE_INVOCATION_CONFLICT"

    @property
    def settled_readback(self):
        return not self.invocation_conflict and (
            self.known_nonrelease or self.status == "ABSENT" or self.audit_bytes is not None
        )


class FixtureGate:
    def __init__(self, invoke, readback=None):
        self.invoke = invoke
        self.readback = readback

    def _invoke_reserved(self, request, *, clock, reservation_verified):
        assert reservation_verified() is True
        return self.invoke(request)

    def gate_readback(self, intent_id, invocation_sha256):
        return self.readback(intent_id, invocation_sha256)


class FixtureCustody:
    def __init__(self):
        self.ready = True
        self.calls = 0
        self.committed = None
        self.readable = True
        self.lose_ack = False

    def check_ready(self, key, expected_ledger_sha256, *, budget):
        return self.ready and expected_ledger_sha256 == "5" * 64

    def compare_and_append(self, update, *, budget):
        self.calls += 1
        assert self.committed is None
        self.committed = LedgerReadback(update.sha256, "7" * 64)
        if self.lose_ack:
            self.readable = False
            raise OSError("injected acknowledgement loss")

    def readback(self, update, *, budget):
        if not self.readable:
            raise OSError("injected readback outage")
        return self.committed


class Harness:
    def __init__(self, tmp_path, slot_utc="2030-01-01T12:00:00Z", *, tower_ahead=0):
        self.state = FileSlotState(tmp_path)
        start = datetime.fromisoformat(slot_utc)
        self.now = start + timedelta(seconds=5)
        self.tick = 0.0
        self.schedule = ScheduledSlot("a" * 64, slot_utc)
        grant_deadline = f"{slot_utc[:10]}T18:02:00Z"
        self.sealed = SealedSlot(
            day_pack_sha256="b" * 64, packet_id=f"{start:%H%M}-000000001-01",
            clip_sha256="c" * 64, caption_sha256="d" * 64, authority_sha256="e" * 64,
            grant_sha256="f" * 64, grant_expires_utc=grant_deadline,
            last_approved_deadline_utc=grant_deadline,
            document_sha256="2" * 64, permalink_prefix="https://example.test/@fixture-account/video/",
            gate_invocation_sha256="3" * 64, gate_script_sha256="4" * 64, gate_policy_sha256="6" * 64,
            gate_evidence_sha256="8" * 64, gate_input_sha256={"fixture": "8" * 64}, ledger_preimage_sha256="5" * 64,
            studio_post_id="0" * 19,
            studio_observed_at_utc=(start + timedelta(seconds=1)).isoformat(timespec="microseconds").replace("+00:00", "Z"),
            committed_audit_sha256="", target=("owned-tab", "committed-document"),
        )
        row = {
            "schemaVersion": 1, "decision": "RELEASED", "reasons": [], "dryRun": False,
            "evidenceScope": "STANDING_TIKTOK", "auditAttemptId": "1" * 32,
            "packetId": self.sealed.packet_id, "slotUtc": self.schedule.slot_utc,
            "mp4Sha256": self.sealed.clip_sha256, "captionSha256": self.sealed.caption_sha256,
            "canonicalLedgerSha256": self.sealed.ledger_preimage_sha256,
            "ledgerReadbackSha256": self.sealed.ledger_preimage_sha256,
            "gateScriptSha256": self.sealed.gate_script_sha256, "policySha256": self.sealed.gate_policy_sha256,
            "evidenceExpectedSha256": self.sealed.gate_evidence_sha256, "inputSha256": self.sealed.gate_input_sha256,
            "studioPostId": self.sealed.studio_post_id, "studioObservedAtUtc": self.sealed.studio_observed_at_utc,
            "stampUtc": (self.now + timedelta(seconds=tower_ahead)).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        }
        audit = json.dumps(row).encode()
        self.sealed = replace(self.sealed, committed_audit_sha256=sha256(audit).hexdigest())
        self.decision = FixtureDecision(
            self.sealed.gate_invocation_sha256, 0,
            gate_wire({"decision": "RELEASED", "reasons": [], "auditRow": row}), audit, self.stamp(),
        )
        self.original_decision = self.decision
        self.gate_result = None
        self.handoff = SlotHandoff(
            schema_version=1, slot_utc=self.schedule.slot_utc,
            deadline_utc=(start + timedelta(minutes=2)).isoformat().replace("+00:00", "Z"),
            account_binding_sha256=self.schedule.account_binding_sha256, day_pack_sha256=self.sealed.day_pack_sha256,
            packet_id=self.sealed.packet_id, clip_sha256=self.sealed.clip_sha256,
            caption_sha256=self.sealed.caption_sha256, gate_decision="RELEASED", gate_audit_row_id="1" * 32,
            gate_audit_sha256=self.sealed.committed_audit_sha256, approval_authority_sha256=self.sealed.authority_sha256,
            intent_id=self.schedule.intent_id,
        )
        self.writer = FixtureCustody()
        self.execution_receipts = []
        self.staged_updates = {}
        self.unknown_receipts = {}
        self.gate_calls = 0
        self.mode = "success"
        self.native_calls = 0
        self.events = []
        self.checkpoints = []
        self.denied_checkpoints = set()
        self.live = LiveSlot(
            self.schedule.account_binding_sha256, self.sealed.document_sha256, self.sealed.clip_sha256,
            self.sealed.caption_sha256, self.sealed.grant_sha256, self.sealed.ledger_preimage_sha256, True,
        )
        self.approved = True
        self.edge_approved = True
        self.withdrawn = False
        self.revoke_after_press = False
        self.revoked = []
        self.alerts = []
        self.master_alerts = []
        self.owner_clearances = set()
        self.observations = 0
        self.resolve_read_only = False
        self.claimed = Event()
        self.continue_dispatch = Event()

    def stamp(self):
        return self.now.isoformat().replace("+00:00", "Z")

    def health(self, handoff, checkpoint):
        self.checkpoints.append(checkpoint)
        return checkpoint not in self.denied_checkpoints

    def verify_current_approval(self, handoff, *, grant_authority_sha256, clock):
        if self.approved:
            return ApprovalRead(self.sealed.authority_sha256, clock())
        return None

    def dispatch_with_current_approval(self, handoff, *, grant_authority_sha256, clock, emit):
        if not self.edge_approved:
            return False
        return emit(ApprovalRead(self.sealed.authority_sha256, clock()))

    def withdrawal_after_dispatch(self, intent):
        return "9" * 64 if self.withdrawn else None

    def dispatch(self, handoff, *, target, claim_intent, clock, transport):
        self.native_calls += 1
        authorize, day_is_open, hold_day = transport
        day = datetime.fromisoformat(handoff.slot_utc).date()
        if self.mode == "crash_before_intent":
            raise SimulatedCrash()
        if not claim_intent(handoff, target):
            return native_outcome("UNKNOWN", "INTENT_UNAVAILABLE")
        assert clock().utc == self.now
        assert day_is_open(day)
        self.record_evidence(handoff.intent_id, None, "CLOCK_VERIFIED")
        assert not claim_intent(handoff, target)
        assert any(self.state.root.glob("*.intent.json"))
        if self.mode == "crash_after_intent":
            raise SimulatedCrash()
        if self.mode == "concurrent":
            self.claimed.set()
            assert self.continue_dispatch.wait(5)
        if not authorize("press", lambda digest: self.emit("press", digest)):
            self.record_evidence(handoff.intent_id, "press", "GUARD_BLOCKED")
            return native_outcome(0, "GUARD_BLOCKED")
        self.record_evidence(handoff.intent_id, "press", "ENQUEUED")
        if self.mode == "partial":
            self.now = datetime.fromisoformat(handoff.deadline_utc)
        if not authorize("release", lambda digest: self.emit("release", digest)):
            self.record_evidence(handoff.intent_id, "release", "GUARD_BLOCKED")
            return native_outcome("UNKNOWN", "GUARD_BLOCKED")
        self.record_evidence(handoff.intent_id, "release", "ENQUEUED")
        if self.mode in {"late", "late_crash"}:
            receipt = self.record_evidence(handoff.intent_id, "release", "LATE_POSSIBLE")
            if self.mode == "late_crash":
                raise SimulatedCrash()
            try:
                hold_day(day, handoff.intent_id, receipt)
            except OSError:
                pass
            return native_outcome("UNKNOWN", "LATE_POSSIBLE", hold_day=True, notify_master=True)
        if self.mode == "returned_late":
            return native_outcome("UNKNOWN", "LATE_POSSIBLE", hold_day=True, notify_master=True)
        if self.mode == "near_cutoff":
            return native_outcome("UNKNOWN", "NEAR_CUTOFF")
        if self.mode == "crash_after_dispatch":
            raise SimulatedCrash()
        return native_outcome("UNKNOWN", "RECONCILE")

    def record_evidence(self, key, event, state):
        value = {
            "event": event, "state": state, "utc": self.stamp(), "monotonic": 0,
            "frame_id": "fixture-frame", "guard_log_ref": "fixture-guard-log",
        }
        with (self.state.root / f"{key}.native.jsonl").open("ab") as output:
            output.write(gate_wire(value))
            output.flush()
            os.fsync(output.fileno())
        return SimpleNamespace(**value)

    def read_evidence(self, key):
        path = self.state.root / f"{key}.native.jsonl"
        if not path.exists():
            return ()
        return tuple(SimpleNamespace(**json.loads(line)) for line in path.read_bytes().splitlines())

    def emit(self, event, digest):
        assert digest == self.handoff.approval_authority_sha256
        self.events.append(event)
        return True

    def dispatch_proof(self, intent):
        presses = self.events.count("press")
        pairs = self.events.count("release")
        ack = pairs == 1 and self.mode != "ack_lost"
        post = self.post(intent) if ack else None
        return DispatchEvidence(intent.sha256, "1" * 64, presses, pairs, ack, intent.created_at_utc, self.stamp(), post)

    def post(self, intent):
        post_id = "2" * 19
        return PostProof(post_id, self.sealed.permalink_prefix + post_id, self.schedule.account_binding_sha256,
                         intent.handoff.caption_sha256)

    def observe(self, intent, terminal):
        self.observations += 1
        if self.resolve_read_only:
            post = self.post(intent)
            proof = DispatchEvidence(intent.sha256, "0" * 64, 1, 1, None, intent.created_at_utc, self.stamp(), post)
            return ResolutionEvidence("9" * 64, proof)
        return None

    def revoke(self, schedule, reason):
        self.revoked.append((schedule.intent_id, reason))
        return True

    def alert(self, key, reason):
        self.alerts.append((key, reason))
        return True

    def retain_execution_receipt(self, update, raw, budget):
        packet = self.state.root / update.intent.handoff.packet_id
        evidence = packet / "evidence"
        evidence.mkdir(parents=True, exist_ok=True)
        root_pin = packet / "ROOT-EXECUTION-PIN.json"
        root_pin.write_text(json.dumps({"packetId": update.intent.handoff.packet_id, "intentSha256": update.intent.sha256}))
        receipt = evidence / "terminal.json"
        receipt.write_bytes(raw)
        committed = receipt.read_bytes()
        self.execution_receipts.append(json.loads(committed))
        self.staged_updates[update.sha256] = update
        return sha256(committed).hexdigest()

    def retain_unknown_receipt(self, update, budget):
        assert update.terminal.status == "UNKNOWN" and update.reconciliation is None
        assert self.unknown_receipts.setdefault(update.sha256, update) == update
        return update.sha256

    def notify_master(self, hold):
        self.master_alerts.append(hold.sha256)
        return True

    def grant_head(self, *, timeout_seconds=None):
        return "8" * 64 if self.revoke_after_press and "press" in self.events else "7" * 64

    def read_grant(self, grant_sha256, *, head_sha256, timeout_seconds):
        assert (grant_sha256, head_sha256) == (self.sealed.grant_sha256, self.grant_head())
        issue = DayGrantIssue(
            "7" * 64, "3" * 64, self.sealed.grant_sha256, self.schedule.account_binding_sha256,
            self.sealed.day_pack_sha256, (self.schedule.slot_utc,), self.sealed.grant_expires_utc,
        )
        revoked = DayGrantRevocation(head_sha256, issue.entry_sha256) if head_sha256 != issue.entry_sha256 else None
        return VerifiedDayGrant(head_sha256, issue, revoked)

    def ports(self, **changes):
        ports = PublishingPorts(
            clock=lambda: self.now, native_clock=lambda: clock_sample(self.now),
            clock_tolerance_seconds=0.05, custody_tick=lambda: self.tick,
            state=self.state, sealed_inputs=lambda schedule: self.sealed,
            verify_live=lambda intent: self.live, check_account_health=self.health, approval=self,
            dispatch_attempt=self.dispatch, guarded_transport=lambda intent, *hooks: hooks,
            dispatch_evidence=self.read_evidence, post_evidence=self.dispatch_proof,
            observe_read_only=self.observe, writer=self.writer,
            grants=SimpleNamespace(
                master_issuer_sha256="3" * 64, current_head_sha256=self.grant_head, read_verified=self.read_grant,
            ),
            retain_execution_receipt=self.retain_execution_receipt,
            retain_unknown_receipt=self.retain_unknown_receipt,
            verify_no_dispatch_settlement=lambda proof, budget: False,
            owner_cleared=lambda hold: hold.sha256 in self.owner_clearances, notify_master=self.notify_master,
            revoke_grant=self.revoke, alert=self.alert,
        )
        return replace(ports, **changes)

    def run(self, handoff=None, *, wire=None, **port_changes):
        ports = self.ports(**port_changes)
        decision = self.decision
        if (
            wire is None and self.decision == self.original_decision
            and (handoff is None or handoff.gate_decision == "RELEASED")
        ):
            if self.gate_result is None:
                gate = FixtureGate(self._gate_invoke)
                self.gate_result = invoke_slot_gate(self.gate_request(), gate=gate, ports=ports)
                if (admission := self.gate_result.admission) is not None:
                    audit_digest = sha256(admission.committed_audit).hexdigest()
                    self.sealed = replace(
                        self.sealed, committed_audit_sha256=audit_digest, gate_invocation_sha256=admission.invocation_sha256,
                    )
                    self.handoff = replace(self.handoff, gate_audit_sha256=audit_digest)
            decision = self.gate_result
        payload = (handoff or self.handoff).to_json() if wire is None else wire
        return publish_slot(self.schedule, payload, decision, ports=ports)

    def gate_request(self):
        return FixtureGateRequest(
            self.schedule.account_binding_sha256, self.schedule.slot_utc, self.sealed.studio_observed_at_utc,
        )

    def _gate_invoke(self, request):
        self.gate_calls += 1
        admission = replace(self.decision, invocation_sha256=request.invocation_sha256)
        return FixtureGateResult("ADMITTED", request.invocation_sha256, admission=admission)

    def read_gate_release(self, intent_id, invocation_sha256):
        assert intent_id == self.schedule.intent_id
        return FixtureGateResult("EVIDENCE_ONLY", invocation_sha256, audit_bytes=self.decision.committed_audit)


def test_known_success_and_repeated_receipt_use_one_pair_and_ledger_mutation(tmp_path):
    harness = Harness(tmp_path)
    result = harness.run()
    assert result.terminal.status == "CONFIRMED"
    assert result.custody_verified
    assert harness.events == ["press", "release"]
    assert harness.checkpoints == ["admission", "before_submit", "after_ack"]
    assert not harness.revoked
    assert harness.run() == result
    assert harness.native_calls == harness.writer.calls == 1


def test_appended_revocation_stops_native_release_after_verified_press(tmp_path):
    harness = Harness(tmp_path)
    harness.revoke_after_press = True
    result = harness.run()
    assert harness.events == ["press"]
    assert result.terminal.status == "UNKNOWN"
    assert harness.writer.calls == 0
    assert harness.run().terminal == result.terminal
    assert harness.native_calls == 1


@pytest.mark.parametrize(("decision", "status"), [
    ("NEVER_POST", "NOT_POSTED"), ("NOT_RUN", "NOT_POSTED"), ("AUDIT_STATE_UNCERTAIN", "UNKNOWN"),
])
def test_held_gate_has_no_intent_or_native_capability(tmp_path, decision, status):
    harness = Harness(tmp_path)
    row = "1" * 32 if status == "UNKNOWN" else None
    held = replace(harness.handoff, gate_decision=decision, gate_audit_sha256=None, gate_audit_row_id=row)
    result = harness.run(held)
    assert result.terminal.status == status
    assert result.terminal.gate_audit_row_id == row
    assert result.hold_reason == decision and result.hold_notification_verified
    assert not list(tmp_path.glob("*.intent.json"))
    assert harness.native_calls == harness.writer.calls == 0


@pytest.mark.parametrize("change", [
    "wire", "account", "clip", "caption", "response", "audit", "exit", "invocation", "grant-extended",
])
def test_rejects_unmatched_scheduled_route_and_standing_decision(tmp_path, change):
    harness = Harness(tmp_path)
    handoff = harness.handoff
    wire = None
    if change == "wire":
        wire = b"{}"
    elif change == "account":
        binding = "9" * 64
        handoff = replace(handoff, account_binding_sha256=binding, intent_id=derive_intent_id(binding, handoff.slot_utc))
    elif change in {"clip", "caption"}:
        handoff = replace(handoff, **{f"{change}_sha256": "9" * 64})
    elif change == "grant-extended":
        harness.sealed = replace(harness.sealed, grant_expires_utc="2030-01-01T19:00:00Z")
    else:
        field, value = {
            "response": ("output", harness.decision.output.replace(b"1200-", b"1300-")),
            "audit": ("committed_audit", harness.decision.committed_audit + b"\n"),
            "exit": ("exit_status", 1),
            "invocation": ("invocation_sha256", "9" * 64),
        }[change]
        harness.decision = replace(harness.decision, **{field: value})
    result = harness.run(handoff, wire=wire)
    assert result.terminal.status == "NOT_POSTED"
    assert result.terminal.intent_id == harness.schedule.intent_id
    assert result.terminal.handoff_sha256 is None
    assert not list(tmp_path.glob("*.intent.json"))
    assert harness.native_calls == 0


@pytest.mark.parametrize("case", [
    "stale-ledger", "writer-role", "account-hold", "withdrawn", "wrong-document", "wrong-account",
    "changed-composer", "unresolved-predecessor", "revoked-grant",
])
def test_denied_admission_has_zero_native_invocations(tmp_path, case):
    harness = Harness(tmp_path)
    if case == "account-hold":
        harness.denied_checkpoints.add("admission")
    elif case == "writer-role":
        harness.writer.ready = False
    elif case == "withdrawn":
        harness.approved = False
    elif case == "revoked-grant":
        harness.live = None
    else:
        field, value = {
            "stale-ledger": ("ledger_preimage_sha256", "9" * 64),
            "wrong-document": ("document_sha256", "9" * 64),
            "wrong-account": ("account_binding_sha256", "9" * 64),
            "changed-composer": ("caption_sha256", "9" * 64),
            "unresolved-predecessor": ("prior_slots_resolved", False),
        }[case]
        harness.live = replace(harness.live, **{field: value})
    result = harness.run()
    assert result.hold_reason == "DISPATCH_ADMISSION_HELD"
    assert result.terminal.status == "NOT_POSTED"
    assert harness.native_calls == 0


@pytest.mark.parametrize("missing", [
    "approval", "check_account_health", "dispatch_attempt", "writer", "revoke_grant", "retain_unknown_receipt",
    "verify_no_dispatch_settlement",
])
def test_missing_required_capability_holds_before_dispatch(tmp_path, missing):
    harness = Harness(tmp_path)
    result = harness.run(**{missing: None})
    assert result.hold_reason == "MISSING_RUNTIME_CAPABILITY"
    assert harness.native_calls == 0


@pytest.mark.parametrize("checkpoint", ["account", "approval"])
def test_live_guard_proves_zero_and_preserves_terminal(tmp_path, checkpoint):
    harness = Harness(tmp_path)
    if checkpoint == "account":
        harness.denied_checkpoints.add("before_submit")
    else:
        harness.edge_approved = False
    result = harness.run()
    assert result.terminal.status == "NOT_POSTED"
    assert result.terminal.evidence.native_presses == result.terminal.evidence.native_press_pairs == 0
    assert result.custody_verified
    assert harness.execution_receipts == [{
        "platform": "TikTok", "slotUtc": harness.handoff.slot_utc, "packetId": harness.handoff.packet_id,
        "status": "NOT_POSTED", "utc": harness.stamp(), "artifactSha256": harness.handoff.clip_sha256,
        "captionSha256": harness.handoff.caption_sha256, "nativeSubmitPresses": 0, "nativeSubmitPressPairs": 0,
    }]
    assert harness.run() == result
    assert harness.events == []
    assert harness.native_calls == harness.writer.calls == 1


def test_post_ack_hold_preserves_confirmed_post_and_survives_restart(tmp_path):
    harness = Harness(tmp_path)
    harness.denied_checkpoints.add("after_ack")
    result = harness.run()
    assert result.terminal.status == "CONFIRMED" and result.custody_verified
    assert result.hold_reason == "ACCOUNT_HEALTH_HOLD"
    assert harness.run() == result
    assert harness.checkpoints.count("after_ack") == 1
    assert harness.native_calls == 1


@pytest.mark.parametrize("mode", ["partial", "ack_lost", "crash_after_intent", "crash_after_dispatch"])
def test_interrupted_or_unacknowledged_dispatch_has_no_native_replay(tmp_path, mode):
    harness = Harness(tmp_path)
    harness.mode = mode
    if mode.startswith("crash"):
        with pytest.raises(SimulatedCrash):
            harness.run()
    else:
        assert harness.run().terminal.status == "UNKNOWN"
    result = harness.run()
    assert result.terminal.status == "UNKNOWN"
    assert result.reconciliation is None
    assert harness.native_calls == 1 and harness.writer.calls == 0
    assert len(harness.events) == {"partial": 1, "ack_lost": 2, "crash_after_intent": 0, "crash_after_dispatch": 2}[mode]


def test_crash_before_intent_can_restart_inside_same_sealed_window(tmp_path):
    harness = Harness(tmp_path)
    harness.mode = "crash_before_intent"
    with pytest.raises(SimulatedCrash):
        harness.run()
    assert not list(tmp_path.glob("*.intent.json"))
    harness.mode = "success"
    assert harness.run().terminal.status == "CONFIRMED"
    assert harness.events == ["press", "release"]


def test_concurrent_call_cannot_replace_inflight_terminal_or_emit(tmp_path):
    harness = Harness(tmp_path)
    harness.mode = "concurrent"
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(harness.run)
        try:
            assert harness.claimed.wait(5)
            repeated = harness.run()
            assert repeated.hold_reason == "SLOT_BUSY"
            assert not list(tmp_path.glob("*.terminal.json"))
        finally:
            harness.continue_dispatch.set()
        assert pending.result(timeout=5).terminal.status == "CONFIRMED"
    assert harness.native_calls == harness.writer.calls == 1


def test_repacketized_restart_reconciles_only_the_original_intent(tmp_path):
    harness = Harness(tmp_path)
    harness.mode = "ack_lost"
    first = harness.run()
    harness.resolve_read_only = True
    harness.now = datetime.fromisoformat("2030-01-01T12:10:00Z")
    replaced = harness.run(replace(harness.handoff, packet_id="1200-000000002-02"))
    assert harness.writer.calls == 0
    original = harness.run()
    assert first.terminal == original.terminal == replaced.terminal
    assert first.terminal.status == "UNKNOWN"
    assert original.reconciliation.status == "CONFIRMED"
    assert original.custody_status == "UNKNOWN" and replaced.hold_reason == "HANDOFF_CHANGED"
    assert harness.native_calls == 1 and harness.writer.calls == 0


def test_late_withdrawal_preserves_unknown_and_reconciles_read_only(tmp_path):
    harness = Harness(tmp_path)
    harness.withdrawn = True
    first = harness.run()
    assert first.terminal.status == "UNKNOWN" and first.hold_reason == "LATE_WITHDRAWAL"
    assert list(tmp_path.glob("*.withdrawal.json"))
    harness.resolve_read_only = True
    harness.now = datetime.fromisoformat("2030-01-01T12:10:00Z")
    result = harness.run()
    assert result.terminal == first.terminal and result.reconciliation.status == "CONFIRMED"
    assert result.hold_reason == "LATE_WITHDRAWAL" and result.custody_status == "UNKNOWN"
    assert harness.native_calls == 1 and harness.writer.calls == 0


@pytest.mark.parametrize("health_hold", [False, True])
def test_lost_writer_ack_holds_until_exact_readback_without_replay(tmp_path, monkeypatch, health_hold):
    harness = Harness(tmp_path)
    harness.writer.lose_ack = True
    if health_hold:
        harness.denied_checkpoints.add("after_ack")
    first = harness.run()
    assert first.terminal.status == "CONFIRMED" and first.custody_status == "UNKNOWN"
    assert first.hold_reason == ("ACCOUNT_HEALTH_HOLD" if health_hold else "CUSTODY_UNKNOWN")
    assert (harness.schedule.intent_id, "CUSTODY_UNKNOWN") in harness.alerts

    def unavailable(*args):
        raise OSError("injected unavailable state")

    harness.alerts.clear()
    native_unavailable = harness.run(dispatch_evidence=unavailable)
    assert native_unavailable.terminal == first.terminal
    assert native_unavailable.custody_status == "UNKNOWN"
    assert (harness.schedule.intent_id, "CUSTODY_UNKNOWN") in harness.alerts
    harness.alerts.clear()
    with monkeypatch.context() as faults:
        faults.setattr(_FileSlot, "day_holds", unavailable)
        account_unavailable = harness.run()
        assert (harness.schedule.intent_id, "CUSTODY_UNKNOWN") in harness.alerts
        harness.alerts.clear()
        both_unavailable = harness.run(dispatch_evidence=unavailable)
        assert (harness.schedule.intent_id, "CUSTODY_UNKNOWN") in harness.alerts
    for unresolved in (account_unavailable, both_unavailable):
        assert unresolved.terminal == first.terminal and unresolved.custody_status == "UNKNOWN"

    harness.writer.readable = True
    assert harness.run().custody_verified
    assert harness.native_calls == harness.writer.calls == 1


@pytest.mark.parametrize("stalled_operation", ["readback", "compare_and_append"])
def test_custody_timeout_releases_reserved_slot_for_read_only_recovery(tmp_path, stalled_operation):
    harness = Harness(tmp_path)
    deadline = datetime.fromisoformat(harness.handoff.deadline_utc)
    harness.now = deadline - timedelta(seconds=1)
    invoked = []
    update_digest = None

    def blocked_exchange(raw, timeout):
        nonlocal update_digest
        request = json.loads(raw)
        operation = request["operation"]
        invoked.append(operation)
        assert timeout == 1
        if operation == "check_ready":
            return CommandReply(0, gate_wire({"ready": True}))
        update_digest = sha256(gate_wire(request["update"])[:-1]).hexdigest()
        if operation == stalled_operation:
            harness.now = deadline
            raise TimeoutExpired("fixture-custody", timeout)
        assert operation == "readback"
        return CommandReply(4, gate_wire({"present": False, "update_sha256": update_digest}))

    harness.writer = CommandCustodyWriter(blocked_exchange, harness.ports().grants, lambda: harness.now)
    held = harness.run()
    assert held.terminal.status == "CONFIRMED"
    assert held.custody_status == "UNKNOWN" and held.hold_reason == "CUSTODY_UNKNOWN"
    assert (harness.schedule.intent_id, "CUSTODY_UNKNOWN") in harness.alerts
    expected_calls = ["check_ready", "readback"]
    if stalled_operation == "compare_and_append":
        expected_calls.append("compare_and_append")
    assert invoked == expected_calls
    with harness.state.lock(harness.schedule.account_hold_key) as account:
        assert account.pending_action().intent_id == harness.schedule.intent_id
    with harness.state.lock(harness.schedule.intent_id) as slot:
        assert slot.read("custody-check") == {"update_sha256": update_digest}
        attempt = slot.read("custody-attempt")
        assert attempt == ({"update_sha256": update_digest} if stalled_operation == "compare_and_append" else None)

    restarted = Harness(tmp_path)
    restarted.now = deadline + timedelta(seconds=1)

    def canonical_readback(raw, timeout):
        request = json.loads(raw)
        invoked.append(request["operation"])
        assert request["operation"] == "readback" and timeout == 20
        assert sha256(gate_wire(request["update"])[:-1]).hexdigest() == update_digest
        return CommandReply(10, gate_wire({"update_sha256": update_digest, "committed_ledger_sha256": "7" * 64}))

    restarted.writer = CommandCustodyWriter(canonical_readback, restarted.ports().grants, lambda: restarted.now)
    recovered = publish_slot(
        harness.schedule, harness.handoff.to_json(), None, ports=restarted.ports(),
    )
    assert recovered.terminal == held.terminal and recovered.custody_verified
    assert restarted.native_calls == restarted.gate_calls == 0
    assert invoked.count("compare_and_append") == int(stalled_operation == "compare_and_append")
    with restarted.state.lock(harness.schedule.account_hold_key) as account:
        assert account.pending_action() is None


def test_backward_wall_step_cannot_extend_custody_past_slot_cutoff(tmp_path):
    harness = Harness(tmp_path)
    deadline = datetime.fromisoformat(harness.handoff.deadline_utc)
    harness.now = deadline - timedelta(seconds=1)
    operations = []

    def exchange(raw, timeout):
        request = json.loads(raw)
        operation = request["operation"]
        operations.append(operation)
        assert timeout == 1
        if operation == "check_ready":
            return CommandReply(0, gate_wire({"ready": True}))
        assert operation == "readback"
        harness.now -= timedelta(seconds=30)
        harness.tick += 2
        update_digest = sha256(gate_wire(request["update"])[:-1]).hexdigest()
        return CommandReply(4, gate_wire({"present": False, "update_sha256": update_digest}))

    harness.writer = CommandCustodyWriter(exchange, harness.ports().grants, lambda: harness.now)
    result = harness.run()
    assert result.terminal.status == "CONFIRMED" and result.custody_status == "UNKNOWN"
    assert operations == ["check_ready", "readback"]
    with harness.state.lock(harness.schedule.intent_id) as slot:
        assert slot.read("custody-attempt") is None
    with harness.state.lock(harness.schedule.account_hold_key) as account:
        assert account.pending_action().intent_id == harness.schedule.intent_id


def test_grant_read_timeout_preserves_custody_attempt_without_sending_append(tmp_path):
    harness = Harness(tmp_path)
    deadline = datetime.fromisoformat(harness.handoff.deadline_utc)
    harness.now = deadline - timedelta(seconds=1)
    operations = []

    def exchange(raw, timeout):
        request = json.loads(raw)
        operation = request["operation"]
        operations.append(operation)
        if operation == "check_ready":
            return CommandReply(0, gate_wire({"ready": True}))
        assert operation == "readback"
        harness.tick += 0.25
        update_digest = sha256(gate_wire(request["update"])[:-1]).hexdigest()
        return CommandReply(4, gate_wire({"present": False, "update_sha256": update_digest}))

    def stalled_grant(*, timeout_seconds):
        assert timeout_seconds == 0.75
        harness.tick += timeout_seconds
        raise TimeoutExpired("fixture-journal", timeout_seconds)

    grants = harness.ports().grants
    grants.current_head_sha256 = stalled_grant
    harness.writer = CommandCustodyWriter(exchange, grants, lambda: harness.now)
    result = harness.run()
    assert result.terminal.status == "CONFIRMED" and result.custody_status == "UNKNOWN"
    assert operations == ["check_ready", "readback"] and harness.tick == 1
    with harness.state.lock(harness.schedule.intent_id) as slot:
        assert slot.read("custody-attempt") == slot.read("custody-check")
        assert slot.read("custody-attempt") is not None
    with harness.state.lock(harness.schedule.account_hold_key) as account:
        assert account.pending_action().intent_id == harness.schedule.intent_id


def test_post_slot_unknown_intake_and_readback_share_one_recovery_budget(tmp_path):
    harness = Harness(tmp_path)
    harness.mode = "ack_lost"
    harness.resolve_read_only = True

    def intake_lost(*_):
        raise TimeoutExpired("fixture-intake", 20)

    original = harness.run(retain_unknown_receipt=intake_lost)
    first_recovery = harness.run(retain_unknown_receipt=intake_lost)
    assert first_recovery.reconciliation.status == "CONFIRMED"
    harness.now = datetime.fromisoformat(harness.handoff.deadline_utc) + timedelta(seconds=1)
    remaining = []

    def intake(update, budget):
        remaining.append(budget.remaining_seconds())
        harness.tick += 13
        return harness.retain_unknown_receipt(update, budget)

    def stage(update, raw, budget):
        remaining.append(budget.remaining_seconds())
        harness.tick += 4
        return harness.retain_execution_receipt(update, raw, budget)

    def exchange(raw, timeout):
        request = json.loads(raw)
        assert request["operation"] == "readback"
        remaining.append(timeout)
        harness.tick += timeout
        raise TimeoutExpired("fixture-readback", timeout)

    harness.writer = CommandCustodyWriter(exchange, harness.ports().grants, lambda: harness.now)
    recovered = harness.run(retain_unknown_receipt=intake, retain_execution_receipt=stage)
    assert recovered.terminal == original.terminal and recovered.reconciliation == first_recovery.reconciliation
    assert recovered.custody_status == "UNKNOWN" and remaining == [20, 7, 3] and harness.tick == 20
    with harness.state.lock(harness.schedule.account_hold_key) as account:
        assert account.pending_action().intent_id == harness.schedule.intent_id


@pytest.mark.parametrize("failure", ["lost-ack", "wrong-update"])
def test_native_unknown_reopens_original_protected_intake_without_ledger_append(tmp_path, failure):
    harness = Harness(tmp_path)
    harness.mode = "ack_lost"

    def missing_ack(update, budget):
        harness.retain_unknown_receipt(update, budget)
        if failure == "lost-ack":
            raise OSError("injected lost intake acknowledgement")
        return "0" * 64

    held = harness.run(retain_unknown_receipt=missing_ack)
    assert held.terminal.status == "UNKNOWN" and held.custody_status == "UNKNOWN"
    assert (harness.schedule.intent_id, "CUSTODY_UNKNOWN") in harness.alerts
    original, = harness.unknown_receipts.values()
    assert original.terminal == held.terminal and original.reconciliation is None
    with harness.state.lock(harness.schedule.intent_id) as slot:
        assert slot.read("custody-unknown-intake") is None

    harness.resolve_read_only = True
    unresolved = harness.run(retain_unknown_receipt=missing_ack)
    assert unresolved.reconciliation.status == "CONFIRMED" and unresolved.custody_status == "UNKNOWN"
    assert not harness.staged_updates
    recovered = harness.run()
    assert recovered.terminal == held.terminal and recovered.reconciliation == unresolved.reconciliation
    assert list(harness.unknown_receipts.values()) == [original]
    with harness.state.lock(harness.schedule.intent_id) as slot:
        assert slot.read("custody-unknown-intake") == {"update_sha256": original.sha256}

    def repeated_delivery(*_):
        pytest.fail("the verified UNKNOWN receipt was sent again")

    assert harness.run(retain_unknown_receipt=repeated_delivery).terminal == held.terminal
    assert harness.native_calls == 1 and harness.writer.calls == 0


@pytest.mark.parametrize("next_slot_utc", ["2030-01-01T13:00:00Z", "2030-01-02T12:00:00Z"])
@pytest.mark.parametrize("writer_ack_lost", [False, True])
def test_later_slot_holds_when_unknown_notification_is_interrupted(tmp_path, next_slot_utc, writer_ack_lost):
    harness = Harness(tmp_path)
    if writer_ack_lost:
        harness.writer.lose_ack = True
    else:
        harness.mode = "ack_lost"

    def interrupted(*args):
        raise SimulatedCrash()

    with pytest.raises(SimulatedCrash):
        harness.run(revoke_grant=interrupted)
    following = Harness(tmp_path, next_slot_utc)
    result = following.run()
    assert result.hold_reason == "PRIOR_OUTCOME_UNRESOLVED"
    assert harness.native_calls == 1 and harness.writer.calls == int(writer_ack_lost)
    assert following.gate_calls == following.native_calls == following.writer.calls == 0


def test_known_admission_denial_requires_protected_settlement(tmp_path):
    harness = Harness(tmp_path)
    harness.denied_checkpoints.add("admission")
    observed = []

    def settle(proof, budget):
        observed.append(proof)
        return False

    first = harness.run(verify_no_dispatch_settlement=settle)
    assert first.terminal.status == "NOT_POSTED" and harness.native_calls == 0
    assert first.custody_status == "UNKNOWN"
    assert observed[0].terminal_sha256 == first.terminal.sha256
    with harness.state.lock(harness.schedule.intent_id) as slot:
        assert slot.read("no-dispatch-proof") == asdict(observed[0])
        assert slot.read("intent") is None
    assert not list(tmp_path.glob("*.day-hold-*.json"))
    following = Harness(tmp_path, "2030-01-01T13:00:00Z")
    assert following.run().hold_reason == "PRIOR_OUTCOME_UNRESOLVED"
    assert following.gate_calls == following.native_calls == following.writer.calls == 0
    reopened = Harness(tmp_path)
    assert reopened.run(verify_no_dispatch_settlement=lambda proof, budget: proof == observed[0]).terminal == first.terminal
    assert reopened.native_calls == reopened.writer.calls == 0
    following = Harness(tmp_path, "2030-01-01T13:00:00Z")
    assert following.run().terminal.status == "CONFIRMED"


def test_settlement_timeout_delivers_revocation_and_alert_outside_both_locks(tmp_path):
    harness = Harness(tmp_path)
    harness.denied_checkpoints.add("admission")
    calls = []

    def settle(proof, budget):
        raise TimeoutExpired("fixture-settlement", budget.remaining_seconds())

    def verify_unlocked(reason):
        with harness.state.lock(harness.schedule.account_hold_key) as account:
            assert account.pending_action().intent_id == harness.schedule.intent_id
            with harness.state.lock(harness.schedule.intent_id) as slot:
                assert slot.read("terminal")["status"] == "NOT_POSTED"
                assert slot.read("intent") is None
        calls.append(reason)
        return True

    result = harness.run(
        verify_no_dispatch_settlement=settle, revoke_grant=lambda _, reason: verify_unlocked(reason),
        alert=lambda _, reason: verify_unlocked(reason),
    )
    assert result.custody_status == "UNKNOWN" and result.hold_notification_verified
    assert calls.count(result.hold_reason) == 2 and "CUSTODY_UNKNOWN" in calls
    following = Harness(tmp_path, "2030-01-01T13:00:00Z")
    assert following.run().hold_reason == "PRIOR_OUTCOME_UNRESOLVED"
    assert following.gate_calls == following.native_calls == following.writer.calls == 0


def test_gate_readback_after_interrupted_denial_keeps_the_known_terminal(tmp_path, monkeypatch):
    harness = Harness(tmp_path)
    harness.denied_checkpoints.add("admission")
    original = _FileSlot.set_pending_action

    def stop_before_settlement(account, expected, action):
        if expected is not None and expected.stage == "GATE" and action is None:
            raise SimulatedCrash()
        return original(account, expected, action)

    with monkeypatch.context() as faults:
        faults.setattr(_FileSlot, "set_pending_action", stop_before_settlement)
        with pytest.raises(SimulatedCrash):
            harness.run(verify_no_dispatch_settlement=lambda proof, budget: True)
    gate = FixtureGate(None, harness.read_gate_release)
    ports = harness.ports(verify_no_dispatch_settlement=lambda proof, budget: True)
    assert readback_slot_gate(harness.schedule, gate=gate, ports=ports).settled_readback
    assert harness.run().terminal.status == "NOT_POSTED"
    assert not list(tmp_path.glob("*.day-hold-*.json"))
    assert Harness(tmp_path, "2030-01-01T13:00:00Z").run().terminal.status == "CONFIRMED"


def test_verified_absent_intent_settles_interrupted_native_reservation(tmp_path, monkeypatch):
    harness = Harness(tmp_path)
    original = _FileSlot.commit_once

    def stop_before_intent(slot, record, value):
        if record == "intent":
            raise SimulatedCrash()
        return original(slot, record, value)

    with monkeypatch.context() as faults:
        faults.setattr(_FileSlot, "commit_once", stop_before_intent)
        with pytest.raises(SimulatedCrash):
            harness.run()
    slot_utc = "2030-01-01T13:00:00Z"
    held = Harness(tmp_path, slot_utc)
    assert held.run().hold_reason == "PRIOR_OUTCOME_UNRESOLVED"
    result = harness.run(verify_no_dispatch_settlement=lambda proof, budget: True)
    assert result.hold_reason == "INTENT_VERIFIED_ABSENT" and result.terminal.status == "NOT_POSTED"
    assert harness.events == [] and harness.writer.calls == 0
    assert Harness(tmp_path, slot_utc).run().terminal.status == "CONFIRMED"


@pytest.mark.parametrize(("packet_id", "reason"), [
    ("1200-000000001-01", "NEVER_POST"),
    ("1200-00000000１-01", "INVALID_HANDOFF"),
])
def test_gate_hold_with_malformed_packet_uses_trusted_refusal_key(tmp_path, packet_id, reason):
    harness = Harness(tmp_path)
    wire = json.loads(harness.handoff.to_json())
    wire.update(packet_id=packet_id, gate_decision="NEVER_POST", gate_audit_row_id=None, gate_audit_sha256=None)
    result = harness.run(wire=json.dumps(wire))
    assert result.hold_reason == reason
    receipt = tmp_path / f"{harness.schedule.intent_id}.terminal.json"
    assert json.loads(receipt.read_bytes())["intent_id"] == harness.schedule.intent_id
    assert json.loads(receipt.read_bytes())["reason"] == reason
    assert not list(tmp_path.glob("*.intent.json"))
    assert harness.native_calls == 0


@pytest.mark.parametrize("record", ["intent", "terminal"])
def test_linked_record_with_lost_readback_cannot_trigger_replay(tmp_path, monkeypatch, record):
    harness = Harness(tmp_path)
    original = Path.read_bytes

    def interrupted_readback(path):
        if path.name.endswith(f".{record}.json") and path.exists():
            raise OSError("injected lost readback after link")
        return original(path)

    with monkeypatch.context() as faults:
        faults.setattr(Path, "read_bytes", interrupted_readback)
        result = harness.run()
        assert result.hold_reason in ("INTENT_READBACK_UNCERTAIN", "OPERATOR_STATE_UNCERTAIN")
    assert harness.writer.calls == 0
    assert list(tmp_path.glob(f"*.{record}.json"))
    restored = harness.run()
    assert harness.native_calls == 1
    if record == "intent":
        assert harness.events == [] and restored.terminal.status == "UNKNOWN"
    else:
        assert harness.events == ["press", "release"]
        assert restored.terminal.status == "CONFIRMED" and restored.custody_status == "UNKNOWN"
        assert harness.writer.calls == 0


@pytest.mark.parametrize(("mode", "rollover_first"), [("late", False), ("late_crash", False), ("late_crash", True)])
def test_native_late_receipt_holds_rest_of_day_and_never_replays(tmp_path, monkeypatch, mode, rollover_first):
    harness = Harness(tmp_path)
    harness.mode = mode
    if mode == "late_crash":
        with pytest.raises(SimulatedCrash):
            harness.run()
    else:
        assert harness.run().terminal.status == "UNKNOWN"
    later = [
        Harness(tmp_path, slot_utc)
        for slot_utc in ("2030-01-01T13:00:00Z", "2030-01-01T15:00:00Z", "2030-01-01T18:00:00Z")
    ]
    if rollover_first:
        assert not list(tmp_path.glob("*.day-hold-*.json"))
        later.insert(0, Harness(tmp_path, "2030-01-02T12:00:00Z"))
    results = [slot.run() for slot in later]
    assert all(held.hold_reason == "DAY_HELD_LATE_POSSIBLE" for held in results)
    assert all(slot.native_calls == 0 and slot.writer.calls == 0 for slot in later)

    harness.resolve_read_only = True
    result = harness.run()
    assert result.terminal.status == "UNKNOWN"
    assert result.hold_reason == "LATE_POSSIBLE"
    assert result.reconciliation.status == "CONFIRMED"
    assert (harness.schedule.intent_id, "LATE_POSSIBLE") in harness.alerts
    assert all(held.day_hold == result.day_hold for held in results)
    notice = result.day_hold.sha256
    sender = later[0] if mode == "late_crash" else harness
    assert sender.master_alerts == [notice]
    assert sum(slot.master_alerts.count(notice) for slot in [harness, *later]) == 1
    assert harness.native_calls == 1 and harness.writer.calls == 0
    assert result.custody_status == "UNKNOWN"
    harness.alerts.clear()

    def unavailable(*args):
        raise OSError("injected unavailable native evidence after reconciliation")

    reopened = harness.run(dispatch_evidence=unavailable)
    assert reopened.terminal == result.terminal and reopened.custody_status == "UNKNOWN"
    assert (harness.schedule.intent_id, "CUSTODY_UNKNOWN") in harness.alerts
    harness.alerts.clear()
    with monkeypatch.context() as faults:
        faults.setattr(_FileSlot, "day_holds", unavailable)
        reopened = harness.run()
    assert reopened.terminal == result.terminal and reopened.custody_status == "UNKNOWN"
    assert (harness.schedule.intent_id, "CUSTODY_UNKNOWN") in harness.alerts

    update, = harness.staged_updates.values()
    assert update.terminal == result.terminal and update.reconciliation == result.reconciliation
    # Model exact readback after protected resolution of the staged update.
    assert (harness.schedule.intent_id, "LATE_POSSIBLE") in harness.revoked
    harness.writer.committed = LedgerReadback(update.sha256, "7" * 64)
    assert harness.run().custody_verified and harness.writer.calls == 0

    tomorrow = Harness(tmp_path, "2030-01-02T12:00:00Z")
    held = tomorrow.run()
    assert held.hold_reason == "DAY_HELD_LATE_POSSIBLE"
    assert held.day_hold == result.day_hold
    assert tomorrow.gate_calls == tomorrow.native_calls == 0
    assert not tomorrow.master_alerts

    # The held invocation never reached the gate. Reopen the slot after clearance.
    reopened_slot = Harness(tmp_path, tomorrow.schedule.slot_utc)
    reopened_slot.owner_clearances.add(result.day_hold.sha256)
    cleared = reopened_slot.run()
    assert cleared.terminal.status == "CONFIRMED"
    assert reopened_slot.gate_calls == reopened_slot.native_calls == reopened_slot.writer.calls == 1
    assert len(list(tmp_path.glob("*.day-hold-*.json"))) == 1


def test_structured_late_outcome_holds_even_without_transport_evidence(tmp_path):
    harness = Harness(tmp_path)
    harness.mode = "returned_late"

    def unavailable(*_):
        raise OSError("injected unavailable transport evidence or notice")

    result = harness.run(dispatch_evidence=unavailable, notify_master=unavailable)
    assert result.terminal.status == "UNKNOWN" and result.terminal.reason == "LATE_POSSIBLE"
    assert result.day_hold.reason == "LATE_POSSIBLE" and not result.hold_notification_verified
    assert not any(receipt.state == "LATE_POSSIBLE" for receipt in harness.read_evidence(harness.schedule.intent_id))
    restarted = Harness(tmp_path, "2030-01-02T12:00:00Z")
    held = restarted.run(dispatch_evidence=unavailable)
    assert held.hold_reason == "DAY_HELD_LATE_POSSIBLE" and held.day_hold == result.day_hold
    assert held.day_hold.sha256 in restarted.master_alerts
    assert restarted.gate_calls == restarted.native_calls == restarted.writer.calls == 0


def test_master_notice_acknowledgement_lost_reuses_hold_identity_across_restart(tmp_path):
    first = Harness(tmp_path)
    first.mode = "late"
    delivered = set()
    calls = []

    def deliver(hold):
        calls.append(hold.sha256)
        delivered.add(hold.sha256)
        if len(calls) == 1:
            raise SimulatedCrash()
        return True

    with pytest.raises(SimulatedCrash):
        first.run(notify_master=deliver)
    key, = delivered
    with first.state.lock(key) as notice:
        assert notice.read("master-notice") is None

    restarted = Harness(tmp_path, "2030-01-01T13:00:00Z")
    held = restarted.run(notify_master=deliver)
    assert held.hold_reason == "DAY_HELD_LATE_POSSIBLE" and held.hold_notification_verified
    assert calls == [key, key] and delivered == {key}
    with restarted.state.lock(key) as notice:
        assert notice.read("master-notice") == {"hold_sha256": key}

    tomorrow = Harness(tmp_path, "2030-01-02T12:00:00Z")
    assert tomorrow.run(notify_master=deliver).hold_reason == "DAY_HELD_LATE_POSSIBLE"
    assert len(calls) == 2
    assert restarted.native_calls == tomorrow.native_calls == 0


def test_concurrent_slots_share_one_master_notice_attempt(tmp_path):
    first = Harness(tmp_path)
    first.mode = "returned_late"
    started, finish = Event(), Event()
    calls = []

    def deliver(hold):
        calls.append(hold.sha256)
        started.set()
        assert finish.wait(5)
        return True

    later = Harness(tmp_path, "2030-01-01T13:00:00Z")
    with ThreadPoolExecutor(max_workers=1) as executor:
        publishing = executor.submit(first.run, notify_master=deliver)
        try:
            assert started.wait(5)
            held = later.run(notify_master=deliver)
            assert held.hold_reason == "DAY_HELD_LATE_POSSIBLE" and not held.hold_notification_verified
        finally:
            finish.set()
        result = publishing.result(timeout=5)
    assert result.hold_notification_verified and result.day_hold == held.day_hold
    assert calls == [result.day_hold.sha256] and later.native_calls == 0


def test_next_slot_reopens_late_terminal_when_initial_day_hold_write_fails(tmp_path, monkeypatch):
    harness = Harness(tmp_path)
    harness.mode = "returned_late"

    def fail_hold(*_):
        raise OSError("injected interrupted day hold write")

    with monkeypatch.context() as faults:
        faults.setattr(_FileSlot, "hold_day", fail_hold)
        result = harness.run()
    assert result.terminal.status == "UNKNOWN" and result.terminal.reason == "LATE_POSSIBLE"
    assert result.day_hold is None
    following = Harness(tmp_path, "2030-01-01T13:00:00Z")
    held = following.run()
    assert held.hold_reason == "DAY_HELD_LATE_POSSIBLE"
    assert held.day_hold.intent_id == harness.schedule.intent_id
    assert following.gate_calls == following.native_calls == following.writer.calls == 0


def test_near_cutoff_outcome_requires_read_only_reconciliation(tmp_path):
    harness = Harness(tmp_path)
    harness.mode = "near_cutoff"
    result = harness.run()
    assert result.terminal.status == "UNKNOWN" and result.terminal.reason == "NEAR_CUTOFF"
    assert harness.run().terminal == result.terminal
    assert harness.native_calls == 1 and harness.writer.calls == 0


@pytest.mark.parametrize("press", [False, True])
def test_native_unknown_zero_requires_proof_and_protected_canonical_readback(tmp_path, press):
    original = Harness(tmp_path)
    original.mode = "crash_after_dispatch" if press else "crash_after_intent"
    with pytest.raises(SimulatedCrash):
        original.run()

    restarted = Harness(tmp_path)
    initial = restarted.run()
    assert initial.terminal.status == "UNKNOWN"
    assert original.events == (["press", "release"] if press else [])
    assert (restarted.schedule.intent_id, "INTERRUPTED_AFTER_INTENT") in restarted.revoked

    def observe_zero(intent, terminal):
        observation = DispatchEvidence(intent.sha256, "f" * 64, 0, 0, False,
                                       intent.created_at_utc, restarted.stamp())
        return ResolutionEvidence("9" * 64, observation)

    resolved = restarted.run(observe_read_only=observe_zero)
    assert resolved.terminal == initial.terminal
    assert restarted.gate_calls == restarted.native_calls == restarted.writer.calls == 0
    later = Harness(tmp_path, "2030-01-01T13:00:00Z")
    assert later.run().hold_reason == "PRIOR_OUTCOME_UNRESOLVED"
    if press:
        assert resolved.reconciliation is None and not restarted.staged_updates
        return

    assert resolved.reconciliation.status == "NOT_POSTED" and resolved.custody_status == "UNKNOWN"
    update, = restarted.staged_updates.values()
    receipt, = restarted.execution_receipts
    assert receipt["status"] == "NOT_POSTED" and receipt["nativeSubmitPresses"] == 0
    assert update.terminal == initial.terminal and update.reconciliation == resolved.reconciliation
    restarted.writer.committed = LedgerReadback(update.sha256, "7" * 64)
    verified = restarted.run(observe_read_only=lambda *_: pytest.fail("reconciled evidence was reacquired"))
    assert verified.custody_verified and verified.terminal == initial.terminal
    assert restarted.native_calls == restarted.writer.calls == 0
    assert Harness(tmp_path, later.schedule.slot_utc).run().terminal.status == "CONFIRMED"



def test_nonzero_tower_offset_reaches_native_dispatch_and_custody(tmp_path):
    harness = Harness(tmp_path, tower_ahead=1)
    result = harness.run()
    assert result.terminal.status == "CONFIRMED" and result.custody_verified
    assert harness.events == ["press", "release"] and harness.writer.calls == 1
    admission = harness.gate_result.admission
    assert datetime.fromisoformat(json.loads(admission.committed_audit)["stampUtc"]) > harness.now
    assert admission.verified_at_pc_utc == harness.stamp()


def test_gate_crash_blocks_next_slot_before_an_old_intent_is_reopened(tmp_path):
    harness = Harness(tmp_path)

    def interrupted(request):
        assert request == harness.gate_request()
        raise SimulatedCrash()

    with pytest.raises(SimulatedCrash):
        invoke_slot_gate(harness.gate_request(), gate=FixtureGate(interrupted), ports=harness.ports())
    later = Harness(tmp_path, "2030-01-01T13:00:00Z")
    gate = FixtureGate(lambda _: pytest.fail("later gate reached the command"), later.read_gate_release)
    assert invoke_slot_gate(later.gate_request(), gate=gate, ports=later.ports()).status == "REFUSED"
    result = gate.gate_readback(later.schedule.intent_id, later.gate_request().invocation_sha256)
    promoted = replace(result, status="ADMITTED", admission=later.decision)
    publication = publish_slot(later.schedule, later.handoff.to_json(), promoted, ports=later.ports())
    assert publication.hold_reason == "PRIOR_OUTCOME_UNRESOLVED"
    assert later.native_calls == later.writer.calls == 0


def test_gate_readback_alone_cannot_supply_fresh_dispatch(tmp_path):
    harness = Harness(tmp_path)
    readback = harness.read_gate_release(harness.schedule.intent_id, harness.gate_request().invocation_sha256)
    promoted = replace(readback, status="ADMITTED", admission=harness.decision)
    result = publish_slot(harness.schedule, harness.handoff.to_json(), promoted, ports=harness.ports())
    assert result.hold_reason == "RELEASE_EVIDENCE_UNVERIFIED"
    assert harness.native_calls == harness.writer.calls == 0


@pytest.mark.parametrize("outcome", ["timeout", "uncertain", "duplicate"])
def test_uncertain_gate_result_records_alert_and_preserves_original_readback(tmp_path, outcome):
    harness = Harness(tmp_path)
    request = harness.gate_request()
    lookups = []

    def invoke(candidate):
        if outcome == "timeout":
            raise TimeoutExpired("fixture-gate", 1)
        status = "UNCERTAIN" if outcome == "uncertain" else "EVIDENCE_ONLY"
        return FixtureGateResult(status, candidate.invocation_sha256)

    def readback(key, invocation):
        lookups.append((key, invocation))
        return harness.read_gate_release(key, invocation)

    gate = FixtureGate(invoke, readback)
    invoked = invoke_slot_gate(request, gate=gate, ports=harness.ports())
    result = publish_slot(harness.schedule, harness.handoff.to_json(), invoked, ports=harness.ports())
    assert result.terminal.status == "UNKNOWN" and result.day_hold.reason == "GATE_UNCERTAIN"
    assert (harness.schedule.intent_id, "GATE_UNCERTAIN") in harness.alerts
    assert harness.master_alerts == [result.day_hold.sha256]
    assert readback_slot_gate(harness.schedule, gate=gate, ports=harness.ports()).status == "EVIDENCE_ONLY"
    assert lookups == [(request.intent_id, request.invocation_sha256)]
    assert harness.native_calls == harness.writer.calls == 0


@pytest.mark.parametrize("shape", ["pending", "completed", "completed-child-refusal"])
@pytest.mark.parametrize("first_seen", ["invoke", "readback"])
def test_gate_conflict_recovers_original_invocation_without_replay(tmp_path, shape, first_seen):
    harness = Harness(tmp_path)
    request = harness.gate_request()
    original = "4" * 64
    called = []

    conflict = FixtureGateResult(
        "UNCERTAIN" if shape == "pending" else "EVIDENCE_ONLY", original,
        hold_reason="GATE_INVOCATION_CONFLICT",
    )
    if shape == "completed-child-refusal":
        conflict = replace(conflict, gate_exit_status=1, decision={"decision": "NEVER_POST"})

    def invoke(candidate):
        called.append("invoke")
        if first_seen == "readback":
            raise TimeoutExpired("fixture-gate", 1)
        return conflict

    def readback(key, invocation):
        called.append(invocation)
        if first_seen == "readback" and invocation == request.invocation_sha256:
            return conflict
        assert invocation == original
        return harness.read_gate_release(key, invocation)

    gate = FixtureGate(invoke, readback)
    result = invoke_slot_gate(request, gate=gate, ports=harness.ports())
    if first_seen == "readback":
        assert result.status == "UNCERTAIN"
        result = readback_slot_gate(harness.schedule, gate=gate, ports=harness.ports())
    assert result.invocation_conflict and result.invocation_sha256 == original
    restarted = Harness(tmp_path)
    evidence = readback_slot_gate(restarted.schedule, gate=gate, ports=restarted.ports())
    assert evidence.invocation_conflict and not evidence.settled_readback
    assert invoke_slot_gate(request, gate=gate, ports=restarted.ports()).status == "REFUSED"
    assert called == (["invoke", request.invocation_sha256, original] if first_seen == "readback" else ["invoke", original])
    assert restarted.native_calls == restarted.writer.calls == 0


def fixture_child_refusal(harness, status, invocation):
    time = harness.now
    return FixtureGateResult(
        status, invocation, decision={"decision": "NEVER_POST", "reasons": ["FIXTURE_HELD"], "auditRow": {}},
        hold_reason="GATE_HELD", known_nonrelease=status == "EVIDENCE_ONLY", gate_exit_status=1,
        child_timing=SimpleNamespace(
            arrived_at_utc=time, reserved_at_utc=time, launched_at_utc=time, exited_at_utc=time,
            audit_read_at_utc=time, responded_at_utc=time,
            observed_at_utc=datetime.fromisoformat(harness.sealed.studio_observed_at_utc), elapsed_us=0,
        ),
        tower_response_utc=harness.stamp(),
    )


@pytest.mark.parametrize("when", ["invoke", "readback"])
@pytest.mark.parametrize("evidence", [
    "missing", "out-of-order", "pre-observation", "observation-mismatch", "late-response", "elapsed-mismatch",
])
def test_unproved_child_refusal_cannot_clear_account_hold(tmp_path, when, evidence):
    harness = Harness(tmp_path)
    request = harness.gate_request()

    def unproved(status):
        refused = fixture_child_refusal(harness, status, request.invocation_sha256)
        timing = refused.child_timing
        if evidence == "out-of-order":
            timing.exited_at_utc = timing.audit_read_at_utc + timedelta(microseconds=1)
        elif evidence == "pre-observation":
            timing.arrived_at_utc = timing.observed_at_utc - timedelta(milliseconds=1)
            timing.elapsed_us = (timing.responded_at_utc - timing.arrived_at_utc) // timedelta(microseconds=1)
        elif evidence == "observation-mismatch":
            timing.observed_at_utc -= timedelta(seconds=1)
        elif evidence == "late-response":
            timing.responded_at_utc = timing.observed_at_utc + timedelta(seconds=21)
            timing.elapsed_us = (timing.responded_at_utc - timing.arrived_at_utc) // timedelta(microseconds=1)
            refused = replace(refused, tower_response_utc=timing.responded_at_utc.isoformat().replace("+00:00", "Z"))
        elif evidence == "elapsed-mismatch":
            timing.elapsed_us = 1_000_000
        return replace(refused, child_timing=None if evidence == "missing" else timing)

    def invoke(candidate):
        if when == "readback":
            raise TimeoutExpired("fixture-gate", 1)
        return unproved("REFUSED")

    def readback(key, invocation):
        assert (key, invocation) == (request.intent_id, request.invocation_sha256)
        result = unproved("EVIDENCE_ONLY")
        assert result.known_nonrelease
        return result

    gate = FixtureGate(invoke, readback)
    invoked = invoke_slot_gate(request, gate=gate, ports=harness.ports())
    assert invoked.status == "UNCERTAIN"
    if when == "readback":
        restarted = Harness(tmp_path)
        recovered = readback_slot_gate(restarted.schedule, gate=gate, ports=restarted.ports())
        assert recovered.status == "UNCERTAIN" and not recovered.settled_readback
    with harness.state.lock(request.intent_id) as slot:
        assert slot.read("terminal")["status"] == "UNKNOWN"
        assert slot.read("gate-nonrelease") is None
    with harness.state.lock(harness.schedule.account_hold_key) as account:
        assert account.pending_action().gate_invocation_sha256 == request.invocation_sha256
    later = Harness(tmp_path, "2030-01-01T13:00:00Z")
    assert later.run().hold_reason == "DAY_HELD_GATE_UNCERTAIN"
    assert later.gate_calls == later.native_calls == later.writer.calls == 0


@pytest.mark.parametrize("settlement", ["verified-absence", "prechild-refusal", "child-refusal"])
@pytest.mark.parametrize("lost_reply", [False, True])
def test_gate_nonrelease_recovers_after_lost_reply_or_revocation(tmp_path, settlement, lost_reply):
    harness = Harness(tmp_path)
    request = harness.gate_request()
    status = "ABSENT" if settlement == "verified-absence" else "EVIDENCE_ONLY"

    def reply(status):
        if settlement == "child-refusal":
            return fixture_child_refusal(harness, status, request.invocation_sha256)
        return FixtureGateResult(status, request.invocation_sha256, known_nonrelease=status == "EVIDENCE_ONLY")

    def invoke(candidate):
        if lost_reply:
            raise TimeoutExpired("fixture-gate", 1)
        return reply("REFUSED")

    def readback(key, invocation):
        assert (key, invocation) == (request.intent_id, request.invocation_sha256)
        return reply(status)

    gate = FixtureGate(invoke, readback)
    invoked = invoke_slot_gate(request, gate=gate, ports=harness.ports(revoke_grant=lambda *_: False))
    assert invoked.status == ("UNCERTAIN" if lost_reply else "REFUSED")
    with harness.state.lock(request.intent_id) as slot:
        first = slot.read("terminal")
    assert first["status"] == ("UNKNOWN" if lost_reply else "NOT_POSTED")
    later = Harness(tmp_path, "2030-01-01T13:00:00Z")
    assert later.run().hold_reason in {"PRIOR_OUTCOME_UNRESOLVED", "DAY_HELD_GATE_UNCERTAIN"}
    assert later.gate_calls == later.native_calls == 0
    if status == "ABSENT":
        harness.now = datetime.fromisoformat(harness.handoff.deadline_utc)
    reopened = readback_slot_gate(
        harness.schedule, gate=gate, ports=harness.ports(verify_no_dispatch_settlement=lambda *_: True),
    )
    assert reopened.status == status and reopened.admission is None
    with harness.state.lock(request.intent_id) as slot:
        assert slot.read("terminal") == first
    assert Harness(tmp_path, later.schedule.slot_utc).run().terminal.status == "CONFIRMED"


def test_early_gate_absence_cannot_clear_pending_invoke(tmp_path):
    harness = Harness(tmp_path)
    request = harness.gate_request()
    settlement_calls = []

    def in_flight(candidate):
        raise TimeoutExpired("fixture-gate", 1)

    def readback(key, digest):
        assert (key, digest) == (request.intent_id, request.invocation_sha256)
        return FixtureGateResult("ABSENT", digest)

    def settle(proof, budget):
        settlement_calls.append(proof)
        return True

    gate = FixtureGate(in_flight, readback)
    ports = harness.ports(verify_no_dispatch_settlement=settle)
    assert invoke_slot_gate(request, gate=gate, ports=ports).status == "UNCERTAIN"
    early = readback_slot_gate(harness.schedule, gate=gate, ports=ports)
    assert early.status == "UNCERTAIN" and not early.settled_readback
    assert not settlement_calls
    with harness.state.lock(harness.schedule.account_hold_key) as account:
        assert account.pending_action().gate_invocation_sha256 == request.invocation_sha256
    later = Harness(tmp_path, "2030-01-01T13:00:00Z")
    assert later.run().hold_reason == "DAY_HELD_GATE_UNCERTAIN"
    assert later.gate_calls == later.native_calls == 0

    harness.now = datetime.fromisoformat(harness.handoff.deadline_utc)
    unacknowledged = readback_slot_gate(harness.schedule, gate=gate, ports=harness.ports())
    assert unacknowledged.status == "UNCERTAIN"
    assert readback_slot_gate(harness.schedule, gate=gate, ports=ports).status == "ABSENT"
    proof, = settlement_calls
    with harness.state.lock(request.intent_id) as slot:
        assert slot.read("terminal")["status"] == "UNKNOWN"
        assert slot.read("no-dispatch-proof") == asdict(proof)
    with harness.state.lock(harness.schedule.account_hold_key) as account:
        assert account.pending_action() is None


@pytest.mark.parametrize("refused", [False, True])
def test_gate_recovery_requires_protected_no_dispatch_ack_before_releasing_reservation(tmp_path, refused):
    harness = Harness(tmp_path)
    request = harness.gate_request()

    def invoke(candidate):
        raise TimeoutExpired("fixture-gate", 1)

    def readback(key, invocation):
        assert (key, invocation) == (request.intent_id, request.invocation_sha256)
        if refused:
            return FixtureGateResult("EVIDENCE_ONLY", invocation, custody_refusal_readback=True)
        return harness.read_gate_release(key, invocation)

    gate = FixtureGate(invoke, readback)
    invoked = invoke_slot_gate(request, gate=gate, ports=harness.ports())
    assert invoked.status == "UNCERTAIN"
    with harness.state.lock(request.intent_id) as slot:
        first = slot.read("terminal")
    proofs = []

    def settle(proof, budget):
        proofs.append(proof)
        if len(proofs) == 1:
            raise OSError("injected protected settlement acknowledgement loss")
        return proof == proofs[0]

    readback_slot_gate(harness.schedule, gate=gate, ports=harness.ports(verify_no_dispatch_settlement=settle))
    with harness.state.lock(harness.schedule.account_hold_key) as account:
        assert account.pending_action().gate_invocation_sha256 == request.invocation_sha256
    with harness.state.lock(request.intent_id) as slot:
        assert slot.read("no-dispatch-proof") == asdict(proofs[0])
    restarted = Harness(tmp_path)
    readback_slot_gate(restarted.schedule, gate=gate, ports=restarted.ports(verify_no_dispatch_settlement=settle))
    with restarted.state.lock(harness.schedule.account_hold_key) as account:
        assert account.pending_action() is None
    with restarted.state.lock(request.intent_id) as slot:
        assert slot.read("terminal") == first
    assert proofs[0].invocation_sha256 == request.invocation_sha256
    assert restarted.native_calls == restarted.writer.calls == 0


def native_outcome(state, reason, *, hold_day=False, notify_master=False):
    return SimpleNamespace(state=state, reason=reason, hold_day=hold_day, notify_master=notify_master)


def gate_wire(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode("ascii") + b"\n"
