from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from functools import lru_cache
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
    CommandStandingGate, GateClockWitness, GateReplySchema, GateRequest, LiveSlot, PublishingPorts, ScheduledSlot, SealedSlot,
    invoke_slot_gate, publish_slot, readback_slot_gate,
)
from baloot_platform.publishing.outcome import (
    CommandReply, CustodyUncertain, DayGrantIssue, DayGrantRevocation, DispatchEvidence, FileSlotState,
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


class FixtureCustody:
    def __init__(self):
        self.ready = True
        self.calls = 0
        self.committed = None
        self.readable = True
        self.lose_ack = False

    def check_ready(self, key, expected_ledger_sha256):
        return self.ready and expected_ledger_sha256 == "5" * 64

    def compare_and_append(self, update):
        self.calls += 1
        assert self.committed is None
        self.committed = LedgerReadback(update.sha256, "7" * 64)
        if self.lose_ack:
            self.readable = False
            raise OSError("injected acknowledgement loss")

    def readback(self, update):
        if not self.readable:
            raise OSError("injected readback outage")
        return self.committed


class Harness:
    def __init__(self, tmp_path, slot_utc="2030-01-01T12:00:00Z"):
        self.state = FileSlotState(tmp_path)
        start = datetime.fromisoformat(slot_utc)
        self.now = start + timedelta(seconds=5)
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
            "stampUtc": (start + timedelta(seconds=2)).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        }
        audit = json.dumps(row).encode()
        self.sealed = replace(self.sealed, committed_audit_sha256=sha256(audit).hexdigest())
        self.decision = FixtureDecision(
            self.sealed.gate_invocation_sha256, 0,
            json.dumps({"decision": "RELEASED", "reasons": [], "auditRow": row}).encode(), audit,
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

    def retain_execution_receipt(self, update, raw):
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

    def retain_unknown_receipt(self, update):
        assert update.terminal.status == "UNKNOWN" and update.reconciliation is None
        assert self.unknown_receipts.setdefault(update.sha256, update) == update
        return update.sha256

    def notify_master(self, hold):
        self.master_alerts.append(hold.sha256)
        return True

    def grant_head(self):
        return "8" * 64 if self.revoke_after_press and "press" in self.events else "7" * 64

    def read_grant(self, grant_sha256, *, head_sha256):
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
            verify_no_dispatch_settlement=lambda proof: False,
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
                gate = gate_client(self._gate_exchange)
                self.gate_result = invoke_slot_gate(gate_request_for(self), gate=gate, ports=ports)
                if (admission := self.gate_result.admission) is not None:
                    audit_digest = sha256(admission.committed_audit).hexdigest()
                    self.sealed = replace(
                        self.sealed, committed_audit_sha256=audit_digest, gate_invocation_sha256=admission.invocation_sha256,
                    )
                    self.handoff = replace(self.handoff, gate_audit_sha256=audit_digest)
            decision = self.gate_result
        payload = (handoff or self.handoff).to_json() if wire is None else wire
        return publish_slot(self.schedule, payload, decision, ports=ports)

    def _gate_exchange(self, raw):
        self.gate_calls += 1
        return gate_reply(self, json.loads(raw)["operation"], 0)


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


@pytest.mark.parametrize("failure", ["lost-ack", "wrong-update"])
def test_native_unknown_reopens_original_protected_intake_without_ledger_append(tmp_path, failure):
    harness = Harness(tmp_path)
    harness.mode = "ack_lost"

    def missing_ack(update):
        harness.retain_unknown_receipt(update)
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

    def repeated_delivery(_):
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

    def settle(proof):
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
    assert reopened.run(verify_no_dispatch_settlement=lambda proof: proof == observed[0]).terminal == first.terminal
    assert reopened.native_calls == reopened.writer.calls == 0
    following = Harness(tmp_path, "2030-01-01T13:00:00Z")
    assert following.run().terminal.status == "CONFIRMED"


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
            harness.run(verify_no_dispatch_settlement=lambda proof: True)
    gate = gate_client(lambda raw: gate_reply(harness, "gate_readback", 10))
    ports = harness.ports(verify_no_dispatch_settlement=lambda proof: True)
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
    result = harness.run(verify_no_dispatch_settlement=lambda proof: True)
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


@pytest.mark.parametrize("mode", ["late", "late_crash"])
def test_native_late_receipt_holds_rest_of_day_and_never_replays(tmp_path, mode):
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
    # N+1 is the first call after the interruption and can reopen the durable native receipt for N.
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


def test_standing_gate_command_only_original_verified_invoke_can_admit(tmp_path):
    harness = Harness(tmp_path)
    assert not harness.events
    request = gate_request_for(harness)
    calls = []

    def exchange(raw):
        value = json.loads(raw)
        assert raw == gate_wire(value)[:-1]
        calls.append(value)
        operation = value["operation"]
        return gate_reply(harness, operation, 0 if len(calls) == 1 else 10)

    gate = gate_client(exchange)
    result = invoke_slot_gate(request, gate=gate, ports=harness.ports())
    assert result.status == "ADMITTED"
    assert result.invocation_sha256 == sha256(request.encode()).hexdigest()
    assert result.admission.committed_audit == gate_wire(json.loads(harness.decision.committed_audit))
    audit_digest = sha256(result.admission.committed_audit).hexdigest()
    harness.handoff = replace(harness.handoff, gate_audit_sha256=audit_digest)
    harness.sealed = replace(harness.sealed, committed_audit_sha256=audit_digest, gate_invocation_sha256=result.invocation_sha256)
    publication = publish_slot(harness.schedule, harness.handoff.to_json(), result, ports=harness.ports())
    assert publication.terminal.status == "CONFIRMED"
    duplicate = invoke_slot_gate(request, gate=gate, ports=harness.ports())
    assert duplicate.status == "REFUSED" and duplicate.admission is None
    replay = gate.gate_readback(request.intent_id, result.invocation_sha256)
    assert replay.status == "EVIDENCE_ONLY" and replay.admission is None and replay.audit_bytes == result.audit_bytes
    assert calls == [
        {"schema_version": 1, "operation": "gate_invoke", **asdict(request)},
        {"schema_version": 1, "operation": "gate_readback", "intent_id": request.intent_id,
         "invocation_sha256": result.invocation_sha256},
    ]


@pytest.mark.parametrize(("change", "expected", "sends"), [
    ("exact-boundary", "ADMITTED", 1),
    ("expired-before-send", "UNCERTAIN", 0),
    ("missing-witness", "UNCERTAIN", 0),
    ("monotonic-late", "UNCERTAIN", 1),
    ("wall-late", "UNCERTAIN", 1),
    ("clock-discontinuity", "UNCERTAIN", 1),
    ("offset-outside-bound", "UNCERTAIN", 1),
])
def test_reserved_gate_requires_qualified_observation_to_verification_time(tmp_path, change, expected, sends):
    harness = Harness(tmp_path)
    request = gate_request_for(harness)
    observed = datetime.fromisoformat(request.studio_observed_at_utc)
    sending = clock_sample(observed + timedelta(seconds=4))
    received = clock_sample(observed + timedelta(seconds=20))
    offset_us = 0
    if change == "expired-before-send":
        sending = received
    elif change == "monotonic-late":
        received.monotonic += timedelta(microseconds=1)
    elif change == "wall-late":
        received.utc += timedelta(microseconds=1)
    elif change == "clock-discontinuity":
        received.continuity_id = "other-clock"
    elif change == "offset-outside-bound":
        offset_us = 2_000_000
    witness = GateClockWitness(clock_sample(observed), offset_us, offset_us, local_step_limit_us=1)
    samples = iter((sending, received))
    calls = []

    def exchange(raw, timeout):
        calls.append(timeout)
        assert raw == request.encode()
        return gate_reply(harness, "gate_invoke", 0)

    gate = CommandStandingGate(exchange, fixture_gate_schema(),
                               None if change == "missing-witness" else lambda _: witness)
    result = invoke_slot_gate(request, gate=gate, ports=harness.ports(native_clock=lambda: next(samples)))
    assert result.status == expected
    assert calls == ([16.0] if sends else [])
    if expected == "UNCERTAIN":
        with harness.state.lock(request.intent_id) as slot:
            assert slot.read("terminal")["status"] == "UNKNOWN"
            assert slot.read("gate-admission") is None
        later = Harness(tmp_path, "2030-01-01T13:00:00Z")
        assert later.run().hold_reason == "DAY_HELD_GATE_UNCERTAIN"
        assert later.gate_calls == later.native_calls == later.writer.calls == 0


@pytest.mark.parametrize("refused", [False, True])
def test_gate_recovery_requires_protected_no_dispatch_ack_before_releasing_reservation(tmp_path, refused):
    cases = writer_golden_cases()
    original = cases["gate_finalized_refusal" if refused else "gate_released"]
    readback = cases["gate_finalized_refusal_readback" if refused else "gate_completed_readback"]
    request = GateRequest(**{
        key: value for key, value in json.loads(original["stdin"]).items() if key not in ("schema_version", "operation")
    })
    schedule = ScheduledSlot(request.account_binding_sha256, request.slot_utc)
    harness = Harness(tmp_path, schedule.slot_utc)

    def exchange(raw):
        if raw == original["stdin"].encode("ascii"):
            if not refused:
                raise TimeoutExpired("fixture-gate", 1)
            return CommandReply(original["exit"], original["stdout"].encode("ascii"))
        assert raw == readback["stdin"].encode("ascii")
        return CommandReply(readback["exit"], readback["stdout"].encode("ascii"))

    gate = gate_client(exchange)
    invoked = invoke_slot_gate(request, gate=gate, ports=harness.ports())
    assert invoked.status == "UNCERTAIN"
    with harness.state.lock(request.intent_id) as slot:
        original_terminal = slot.read("terminal")
    proofs = []

    def settle(proof):
        proofs.append(proof)
        if len(proofs) == 1:
            raise OSError("injected protected settlement acknowledgement loss")
        return proof == proofs[0]

    evidence = readback_slot_gate(schedule, gate=gate, ports=harness.ports(verify_no_dispatch_settlement=settle))
    assert evidence.status == "EVIDENCE_ONLY" and evidence.admission is None
    assert evidence.custody_refusal_readback is refused
    with harness.state.lock(schedule.account_hold_key) as account:
        assert account.pending_action().gate_invocation_sha256 == request.invocation_sha256
    with harness.state.lock(request.intent_id) as slot:
        assert slot.read("no-dispatch-proof") == asdict(proofs[0])
    restarted = Harness(tmp_path, schedule.slot_utc)
    readback_slot_gate(schedule, gate=gate, ports=restarted.ports(verify_no_dispatch_settlement=settle))
    with restarted.state.lock(schedule.account_hold_key) as account:
        assert account.pending_action() is None
    with restarted.state.lock(request.intent_id) as slot:
        assert slot.read("terminal") == original_terminal
    assert proofs[0].invocation_sha256 == request.invocation_sha256
    assert restarted.native_calls == restarted.writer.calls == 0


@pytest.mark.parametrize("wrap", ["promoted", "legacy"])
def test_gate_readback_cannot_be_rewrapped_into_a_fresh_admission(tmp_path, wrap):
    harness = Harness(tmp_path)
    key = harness.schedule.intent_id
    request = gate_request_for(harness)
    gate = gate_client(lambda raw: gate_reply(harness, "gate_readback", 10))
    proof = gate.gate_readback(key, request.invocation_sha256)
    assert proof.status == "EVIDENCE_ONLY" and proof.admission is None
    legacy = FixtureDecision(proof.invocation_sha256, proof.gate_exit_status, gate_wire(proof.decision), proof.audit_bytes)
    digest = sha256(proof.audit_bytes).hexdigest()
    harness.sealed = replace(
        harness.sealed, gate_invocation_sha256=proof.invocation_sha256, committed_audit_sha256=digest,
    )
    wire = replace(harness.handoff, gate_audit_sha256=digest).to_json()
    decision = replace(proof, status="ADMITTED") if wrap == "promoted" else legacy
    result = publish_slot(harness.schedule, wire, decision, ports=harness.ports())
    assert result.hold_reason == "RELEASE_EVIDENCE_UNVERIFIED" and harness.native_calls == 0


@pytest.mark.parametrize(("case_name", "expected", "tamper_digest"), [
    ("gate_released", "ADMITTED", False),
    ("gate_released", "UNCERTAIN", True),
    ("gate_completed_readback", "EVIDENCE_ONLY", False),
    ("gate_duplicate", "EVIDENCE_ONLY", False),
    ("gate_held_readback", "EVIDENCE_ONLY", False),
    ("gate_hold", "REFUSED", False),
    ("gate_finalized_refusal", "UNCERTAIN", False),
    ("gate_finalized_refusal_readback", "EVIDENCE_ONLY", False),
    ("gate_pending_conflict", "UNCERTAIN", False),
    ("gate_pending_readback", "UNCERTAIN", False),
    ("gate_unknown", "UNCERTAIN", False),
    ("gate_absent", "ABSENT", False),
])
def test_standing_gate_uses_writer_golden_stdout(tmp_path, case_name, expected, tamper_digest):
    case = writer_golden_cases()[case_name]
    request = json.loads(case["stdin"])
    operation = request.pop("operation")
    assert request.pop("schema_version") == 1
    stdout = case["stdout"].encode("ascii")
    if tamper_digest:
        response = json.loads(stdout)
        response["invocation_sha256"] = "0" * 64
        stdout = gate_wire(response)

    def exchange(raw):
        assert raw == case["stdin"].encode("ascii")
        return CommandReply(case["exit"], stdout)

    gate = gate_client(exchange)
    if operation == "gate_invoke":
        handoff = GateRequest(**request)
        harness = Harness(tmp_path, handoff.slot_utc)
        result = invoke_slot_gate(handoff, gate=gate, ports=harness.ports())
        if expected == "UNCERTAIN":
            with harness.state.lock(handoff.intent_id) as slot:
                assert slot.read("terminal")["status"] == "UNKNOWN"
                assert slot.read("gate-admission") is None
    else:
        result = gate.gate_readback(**request)
    assert result.status == expected
    assert (result.admission is not None) == (expected == "ADMITTED")


@pytest.mark.parametrize("pending", [False, True])
def test_gate_invocation_conflict_reopens_original_read_only_and_keeps_hold(tmp_path, pending):
    cases = writer_golden_cases()
    duplicate = cases["gate_duplicate"]
    original = GateRequest(**{
        key: value for key, value in json.loads(duplicate["stdin"]).items() if key not in ("operation", "schema_version")
    })
    pending_case = cases["gate_pending_conflict"]
    attempted = GateRequest(**{
        key: value for key, value in json.loads(pending_case["stdin"]).items()
        if key not in ("operation", "schema_version")
    })
    schedule = ScheduledSlot(original.account_binding_sha256, original.slot_utc)
    response = json.loads(duplicate["stdout"])
    assert response["invocation_sha256"] == original.invocation_sha256 != attempted.invocation_sha256
    response["hold_reason"] = "GATE_INVOCATION_CONFLICT"
    response["decision"] = None
    response["audit"].update(attempt_id=None, record_name=None, sha256=None, bytes_b64=None)
    readback = cases["gate_completed_readback"]
    calls = []

    def exchange(raw):
        calls.append(raw)
        if len(calls) == 1:
            assert raw == attempted.encode()
            return (
                CommandReply(pending_case["exit"], pending_case["stdout"].encode("ascii"))
                if pending else CommandReply(duplicate["exit"], gate_wire(response))
            )
        assert raw == readback["stdin"].encode("ascii")
        return CommandReply(readback["exit"], readback["stdout"].encode("ascii"))

    gate = gate_client(exchange)
    initial = Harness(tmp_path, original.slot_utc)
    result = invoke_slot_gate(attempted, gate=gate, ports=initial.ports())
    assert result.invocation_conflict and result.invocation_sha256 == original.invocation_sha256
    assert result.admission is None and not result.settled_readback

    restarted = Harness(tmp_path, original.slot_utc)
    terminal = publish_slot(schedule, restarted.handoff.to_json(), result, ports=restarted.ports())
    assert terminal.terminal.status == "UNKNOWN" and terminal.terminal.reason == "GATE_INVOCATION_CONFLICT"
    assert terminal.day_hold.reason == "GATE_INVOCATION_CONFLICT"
    with restarted.state.lock(original.intent_id) as slot:
        assert slot.read("gate-conflict") == {
            "attempted_invocation_sha256": attempted.invocation_sha256,
            "original_invocation_sha256": original.invocation_sha256,
            "hold_reason": "GATE_INVOCATION_CONFLICT",
        }

    evidence = readback_slot_gate(schedule, gate=gate, ports=restarted.ports())
    assert evidence.status == "EVIDENCE_ONLY" and evidence.invocation_sha256 == original.invocation_sha256
    assert evidence.hold_reason == "GATE_INVOCATION_CONFLICT" and not evidence.settled_readback
    with restarted.state.lock(schedule.account_hold_key) as account:
        assert account.pending_action().gate_invocation_sha256 == attempted.invocation_sha256
    assert invoke_slot_gate(attempted, gate=gate, ports=restarted.ports()).status == "REFUSED"
    assert len(calls) == 2 and restarted.native_calls == restarted.writer.calls == 0


@pytest.mark.parametrize("observation", [
    "2030-01-01T12:00:00Z", "2030-01-01T12:00:00.12345Z", "2030-01-01T12:00:00.1234567Z",
    "2030-01-01T12:00:00.123456+00:00",
])
def test_standing_gate_request_requires_six_fractional_utc_digits(tmp_path, observation):
    valid = gate_request_for(Harness(tmp_path))
    with pytest.raises(ValueError):
        replace(valid, studio_observed_at_utc=observation)


@pytest.mark.parametrize(("exit_status", "expected"), [(2, "REFUSED"), (3, "UNCERTAIN"), (4, "ABSENT")])
def test_standing_gate_command_holds_and_readback_absence(tmp_path, exit_status, expected):
    harness = Harness(tmp_path)
    gate = gate_client(lambda raw: gate_reply(harness, json.loads(raw)["operation"], exit_status))
    result = gate.gate_readback(harness.schedule.intent_id, gate_request_for(harness).invocation_sha256)
    assert result.status == expected and result.admission is None and result.audit_bytes is None
    if exit_status == 4:
        assert invoke_slot_gate(gate_request_for(harness), gate=gate, ports=harness.ports()).status == "UNCERTAIN"
    else:
        invoked = invoke_slot_gate(gate_request_for(harness), gate=gate, ports=harness.ports())
        assert invoked.status == expected and invoked.admission is None
        if exit_status == 2:
            assert (harness.schedule.intent_id, "GATE_REFUSED") in harness.alerts
            assert (harness.schedule.intent_id, "GATE_REFUSED") in harness.revoked
            assert harness.run().terminal.status == "NOT_POSTED"
            assert harness.gate_calls == harness.native_calls == harness.writer.calls == 0


def test_gate_refusal_blocks_later_slots_until_grant_revocation_is_verified(tmp_path):
    harness = Harness(tmp_path)
    gate = gate_client(lambda _: gate_reply(harness, "gate_invoke", 2))
    result = invoke_slot_gate(
        gate_request_for(harness), gate=gate, ports=harness.ports(revoke_grant=lambda *_: False),
    )
    assert result.status == "REFUSED" and result.admission is None
    with harness.state.lock(harness.schedule.account_hold_key) as account:
        assert account.pending_action().intent_id == harness.schedule.intent_id
    later = Harness(tmp_path, "2030-01-01T13:00:00Z")
    assert later.run().hold_reason == "PRIOR_OUTCOME_UNRESOLVED"
    assert later.gate_calls == later.native_calls == later.writer.calls == 0
    gate = gate_client(lambda raw: gate_reply(harness, "gate_readback", 4))
    assert readback_slot_gate(harness.schedule, gate=gate, ports=harness.ports()).status == "ABSENT"
    assert harness.run().terminal.status == "NOT_POSTED"
    assert Harness(tmp_path, later.schedule.slot_utc).run().terminal.status == "CONFIRMED"


@pytest.mark.parametrize("change", [
    "audit-digest", "audit-pending", "audit-filename", "audit-attempt-id", "wrong-slot", "readback-zero",
    "wrong-invocation", "different-row", "boolean-confused-row", "empty-timing", "schema-version", "unknown-field",
    "wrong-refusal-invocation", "release-labeled-refusal",
])
def test_standing_gate_refuses_substituted_or_unverified_admission(tmp_path, change):
    harness = Harness(tmp_path)

    def exchange(raw):
        op = json.loads(raw)["operation"]
        reply = gate_reply(harness, op, 0, audit_changes={"slotUtc": "2030-01-01T13:00:00Z"}
                           if change == "wrong-slot" else None)
        body = json.loads(reply.stdout)
        if change in ("audit-digest", "audit-pending", "audit-filename", "audit-attempt-id"):
            key, value = {
                "audit-digest": ("sha256", "9" * 64),
                "audit-pending": ("pending_count", 1),
                "audit-filename": ("record_name", f"{'9' * 64}-{harness.handoff.gate_audit_row_id}.json"),
                "audit-attempt-id": ("attempt_id", "9" * 32),
            }[change]
            body["audit"][key] = value
        if change == "wrong-invocation":
            body["invocation_sha256"] = "9" * 64
        if change == "different-row":
            body["decision"]["auditRow"]["studioPostId"] = "9" * 19
        if change == "boolean-confused-row":
            body["decision"]["auditRow"]["dryRun"] = 0
        if change == "empty-timing":
            body["timing"] = {}
        if change == "schema-version":
            body["schema_version"] = 2
        if change == "unknown-field":
            body["unexpected"] = None
        if change == "wrong-refusal-invocation":
            body = json.loads(gate_reply(harness, op, 2).stdout)
            body["invocation_sha256"] = "9" * 64
        return CommandReply(2 if change.endswith("-refusal") or change == "wrong-refusal-invocation" else 0,
                            gate_wire(body))

    gate = gate_client(exchange)
    if change == "readback-zero":
        with pytest.raises(CustodyUncertain):
            gate.gate_readback(harness.schedule.intent_id, gate_request_for(harness).invocation_sha256)
    else:
        assert invoke_slot_gate(gate_request_for(harness), gate=gate, ports=harness.ports()).status == "UNCERTAIN"


@pytest.mark.parametrize(("failure", "expected"), [
    ("exit-three", "UNCERTAIN"), ("lost-response", "UNCERTAIN"), ("timeout", "UNCERTAIN"),
    ("zero-audit-rows", "UNCERTAIN"), ("two-audit-rows", "UNCERTAIN"), ("blank-refusal", "UNCERTAIN"),
    ("writer-duplicate", "EVIDENCE_ONLY"), ("transport-error", "UNCERTAIN"),
])
def test_uncertain_gate_release_holds_durably_and_retains_original_readback(tmp_path, failure, expected):
    harness = Harness(tmp_path)
    request = gate_request_for(harness)
    invocations = []

    def exchange(raw):
        wire = json.loads(raw)
        invocations.append(wire)
        if wire["operation"] == "gate_invoke":
            if failure == "lost-response":
                raise OSError("injected gate acknowledgement loss")
            if failure == "timeout":
                raise TimeoutExpired("fixture-gate", 1)
            if failure == "transport-error":
                raise RuntimeError("injected post-send transport failure")
            if failure == "blank-refusal":
                return CommandReply(2, b"")
            if failure == "writer-duplicate":
                return gate_reply(harness, "gate_invoke", 10)
            if failure in ("zero-audit-rows", "two-audit-rows"):
                body = json.loads(gate_reply(harness, "gate_invoke", 0).stdout)
                if failure == "zero-audit-rows":
                    body["audit"].update(record_count=0, attempt_id=None, record_name=None, sha256=None, bytes_b64=None)
                else:
                    body["audit"]["record_count"] = 2
                return CommandReply(0, gate_wire(body))
            return gate_reply(harness, "gate_invoke", 3)
        return gate_reply(harness, "gate_readback", 10)

    gate = gate_client(exchange)
    result = invoke_slot_gate(request, gate=gate, ports=harness.ports())
    assert result.status == expected and result.admission is None
    publication = publish_slot(harness.schedule, harness.handoff.to_json(), result, ports=harness.ports())
    assert publication.terminal.status == "UNKNOWN" and publication.day_hold.reason == "GATE_UNCERTAIN"
    next_slot = Harness(tmp_path, "2030-01-01T13:00:00Z")
    assert next_slot.run().hold_reason == "DAY_HELD_GATE_UNCERTAIN"
    assert next_slot.native_calls == harness.native_calls == 0
    readback = readback_slot_gate(harness.schedule, gate=gate, ports=harness.ports())
    assert readback.status == "EVIDENCE_ONLY" and readback.admission is None
    assert invocations[-1] == {
        "schema_version": 1, "operation": "gate_readback", "intent_id": request.intent_id,
        "invocation_sha256": request.invocation_sha256,
    }
    assert harness.run().terminal == publication.terminal
    assert len(invocations) == 2 and harness.writer.calls == 0
    assert not harness.unknown_receipts


def test_gate_crash_blocks_next_slot_before_an_old_intent_is_reopened(tmp_path):
    harness = Harness(tmp_path)

    def interrupted(raw):
        assert json.loads(raw)["operation"] == "gate_invoke"
        raise SimulatedCrash()

    with pytest.raises(SimulatedCrash):
        invoke_slot_gate(gate_request_for(harness), gate=gate_client(interrupted), ports=harness.ports())
    next_slot = Harness(tmp_path, "2030-01-01T13:00:00Z")
    denied = gate_client(lambda _: pytest.fail("later gate reached the transport"))
    assert invoke_slot_gate(gate_request_for(next_slot), gate=denied, ports=next_slot.ports()).status == "REFUSED"
    gate = gate_client(lambda raw: gate_reply(next_slot, json.loads(raw)["operation"], 10))
    assert {name for name in dir(gate) if not name.startswith("_") and callable(getattr(gate, name))} == {"gate_readback"}
    request = gate_request_for(next_slot)
    evidence = gate.gate_readback(request.intent_id, request.invocation_sha256)
    forged = replace(evidence, status="ADMITTED")
    result = publish_slot(next_slot.schedule, next_slot.handoff.to_json(), forged, ports=next_slot.ports())
    assert result.hold_reason == "PRIOR_OUTCOME_UNRESOLVED"
    assert next_slot.run().hold_reason == "PRIOR_OUTCOME_UNRESOLVED"
    assert next_slot.native_calls == 0 and next_slot.writer.calls == 0


@pytest.mark.parametrize("mode", [
    "bare-absence", "verified-absence", "pending-audit", "missing-decision", "known-nonrelease", "interrupted-nonrelease",
])
def test_gate_pending_clears_only_on_verified_terminal_readback(tmp_path, mode):
    cases = writer_golden_cases()
    settled = mode in {"known-nonrelease", "interrupted-nonrelease", "verified-absence"}
    known_hold = mode in {"known-nonrelease", "interrupted-nonrelease", "missing-decision"}
    invoke = cases["gate_hold" if known_hold else "gate_unknown"]
    request = GateRequest(**{
        key: value for key, value in json.loads(invoke["stdin"]).items() if key not in ("operation", "schema_version")
    })
    schedule = ScheduledSlot(request.account_binding_sha256, request.slot_utc)
    harness = Harness(tmp_path, request.slot_utc)

    def exchange(raw):
        op = json.loads(raw)["operation"]
        if op == "gate_invoke":
            assert raw == invoke["stdin"].encode("ascii")
            if mode == "interrupted-nonrelease":
                raise SimulatedCrash()
            if known_hold:
                raise OSError("injected lost gate HOLD acknowledgement")
            return CommandReply(invoke["exit"], invoke["stdout"].encode("ascii"))
        readback = cases["gate_held_readback" if known_hold else "gate_absent"]
        assert raw == readback["stdin"].encode("ascii")
        if mode == "bare-absence":
            return CommandReply(4, b"")
        if settled:
            return CommandReply(readback["exit"], readback["stdout"].encode("ascii"))
        response = json.loads(readback["stdout"])
        if mode == "pending-audit":
            response["audit"] = json.loads(cases["gate_pending_readback"]["stdout"])["audit"]
        else:
            del response["decision"]["reasons"]
        return CommandReply(readback["exit"], gate_wire(response))

    gate = gate_client(exchange)
    if mode == "interrupted-nonrelease":
        with pytest.raises(SimulatedCrash):
            invoke_slot_gate(request, gate=gate, ports=harness.ports())
    else:
        assert invoke_slot_gate(request, gate=gate, ports=harness.ports()).status == "UNCERTAIN"
    result = readback_slot_gate(schedule, gate=gate, ports=harness.ports())
    with harness.state.lock(schedule.account_hold_key) as account:
        assert (account.pending_action() is None) == settled
    assert result.settled_readback == settled
    assert harness.native_calls == 0
    if settled:
        reopened = publish_slot(schedule, harness.handoff.to_json(), None, ports=harness.ports())
        assert reopened.hold_reason == "GATE_REFUSED"
        assert reopened.terminal.status == ("NOT_POSTED" if mode == "interrupted-nonrelease" else "UNKNOWN")
        assert reopened.day_hold is None
        next_utc = (datetime.fromisoformat(request.slot_utc) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        next_request = replace(
            request, slot_utc=next_utc, intent_id=derive_intent_id(request.account_binding_sha256, next_utc),
            studio_observed_at_utc=Harness(tmp_path, next_utc).sealed.studio_observed_at_utc,
        )

        def unavailable(raw):
            assert raw == next_request.encode()
            raise OSError("injected next invocation response loss")

        following = invoke_slot_gate(next_request, gate=gate_client(unavailable), ports=Harness(tmp_path, next_utc).ports())
        assert following.status == "UNCERTAIN"


def test_legacy_exit_three_cannot_supply_a_standing_gate_response(tmp_path):
    harness = Harness(tmp_path)
    harness.decision = replace(harness.decision, exit_status=3)
    result = harness.run()
    assert result.hold_reason == "RELEASE_EVIDENCE_UNVERIFIED"
    assert harness.native_calls == 0 and harness.writer.calls == 0


@lru_cache(maxsize=1)
def fixture_gate_schema():
    schema_path = os.environ.get("BALOOT_TEST_CUSTODY_WIRE_SCHEMA")
    if schema_path is not None:
        return GateReplySchema(Path(schema_path).read_bytes(), os.environ["BALOOT_TEST_CUSTODY_WIRE_SCHEMA_SHA256"])

    def closed_object(properties):
        return {
            "type": "object", "properties": properties, "required": list(properties), "additionalProperties": False,
        }

    def nullable(schema):
        return {"anyOf": [schema, {"type": "null"}]}

    text = {"type": "string"}
    count = {"type": "integer", "minimum": 0}
    decision = closed_object({
        "decision": {"enum": ["RELEASED", "NEVER_POST", "AUDIT_STATE_UNCERTAIN"]},
        "reasons": {"type": "array", "items": text},
        "auditRow": {"type": "object"},
    })
    audit = closed_object({
        "attempt_id": nullable(text), "record_name": nullable(text), "sha256": nullable(text),
        "record_count": count, "pending_count": count, "bytes_b64": nullable(text),
    })
    definitions = {
        f"{operation}_reply": closed_object({
            "schema_version": {"const": 1}, "operation": {"const": operation},
            "invocation_sha256": nullable(text), "gate_exit_status": nullable(count),
            "decision": nullable(decision), "audit": nullable(audit), "hold_reason": nullable(text),
            "timing": nullable({"type": "object"}),
        })
        for operation in ("gate_invoke", "gate_readback")
    }
    payload = gate_wire({"$defs": definitions})
    return GateReplySchema(payload, sha256(payload).hexdigest())


@lru_cache(maxsize=1)
def writer_golden_cases():
    payload = (Path(__file__).parent / "fixtures/publishing/custody-wire-v1.golden.json").read_bytes()
    assert sha256(payload).hexdigest() == "39f9e8197b88dcee7c6e9291c82a1a37a615cc09c3aae928b97a03288f6d712e"
    return json.loads(payload)["cases"]


def gate_client(exchange):
    return CommandStandingGate(lambda raw, timeout: exchange(raw), fixture_gate_schema(), timing_witness)


def timing_witness(request):
    return GateClockWitness(clock_sample(datetime.fromisoformat(request.studio_observed_at_utc)), 0, 0, 0)


def native_outcome(state, reason, *, hold_day=False, notify_master=False):
    return SimpleNamespace(state=state, reason=reason, hold_day=hold_day, notify_master=notify_master)


def test_gate_reply_schema_refuses_wrong_seal():
    with pytest.raises(ValueError, match="schema pin"):
        GateReplySchema(fixture_gate_schema().payload, "0" * 64)


def gate_wire(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode("ascii") + b"\n"


def gate_request_for(harness):
    return GateRequest(
        intent_id=harness.schedule.intent_id, day_grant_sha256=harness.sealed.grant_sha256,
        day_pack_sha256=harness.sealed.day_pack_sha256,
        account_binding_sha256=harness.schedule.account_binding_sha256, slot_utc=harness.schedule.slot_utc,
        packet_id=harness.sealed.packet_id, expected_ledger_sha256=harness.sealed.ledger_preimage_sha256,
        studio_post_id=harness.sealed.studio_post_id, studio_observed_at_utc=harness.sealed.studio_observed_at_utc,
    )


def gate_reply(harness, operation, exit_status, *, audit_changes=None):
    attempt_id = harness.handoff.gate_audit_row_id
    audited = exit_status in (0, 10)
    record = None
    decision = None
    if audited:
        row = {**json.loads(harness.decision.committed_audit), **(audit_changes or {})}
        raw = gate_wire(row)
        digest = sha256(raw).hexdigest()
        decision = {"decision": "RELEASED", "reasons": [], "auditRow": row}
        record = {
            "attempt_id": attempt_id, "record_name": f"{digest}-{attempt_id}.json", "sha256": digest,
            "record_count": 1, "pending_count": 0, "bytes_b64": b64encode(raw).decode("ascii"),
        }
    return CommandReply(exit_status, gate_wire({
        "schema_version": 1, "operation": operation, "invocation_sha256": gate_request_for(harness).invocation_sha256,
        "gate_exit_status": 0 if audited else None, "decision": decision,
        "audit": record, "hold_reason": {
            2: "GATE_VERIFICATION_UNAVAILABLE", 3: "GATE_COMPLETION_UNCERTAIN", 4: "GATE_VERIFIED_ABSENT",
        }.get(exit_status),
        "timing": None if exit_status == 4 else {
            "studio_observed_at_utc": harness.sealed.studio_observed_at_utc,
            "tower_arrived_utc": harness.now.isoformat(timespec="microseconds").replace("+00:00", "Z"),
            "tower_response_utc": harness.now.isoformat(timespec="microseconds").replace("+00:00", "Z"),
        },
    }))
