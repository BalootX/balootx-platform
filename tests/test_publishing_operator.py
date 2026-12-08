from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from baloot_platform.publishing.contracts import SlotHandoff, derive_intent_id
from baloot_platform.publishing.operator import (
    CommandStandingGate, GateRequest, LiveSlot, PublishingPorts, ScheduledSlot, SealedSlot, StandingDecision,
    invoke_slot_gate, publish_slot, readback_slot_gate,
)
from baloot_platform.publishing.outcome import (
    CommandReply, CustodyUncertain, DispatchEvidence, FileSlotState, Intent, LedgerReadback, LedgerUpdate, PostProof,
    ResolutionEvidence, _FileSlot,
)


class SimulatedCrash(BaseException):
    pass


@dataclass
class ApprovalRead:
    head_sha256: str
    read_at_utc: datetime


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
            document_sha256="2" * 64, permalink_prefix="https://example.test/post/",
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
        self.decision = StandingDecision(
            self.sealed.gate_invocation_sha256, 0,
            json.dumps({"decision": "RELEASED", "reasons": [], "auditRow": row}).encode(), audit,
        )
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
        self.revoked = []
        self.alerts = []
        self.master_alerts = set()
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
            return "UNKNOWN"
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
            return 0
        self.record_evidence(handoff.intent_id, "press", "ENQUEUED")
        if self.mode == "partial":
            self.now = datetime.fromisoformat(handoff.deadline_utc)
        if not authorize("release", lambda digest: self.emit("release", digest)):
            self.record_evidence(handoff.intent_id, "release", "GUARD_BLOCKED")
            return "UNKNOWN"
        self.record_evidence(handoff.intent_id, "release", "ENQUEUED")
        if self.mode in {"late", "late_crash"}:
            receipt = self.record_evidence(handoff.intent_id, "release", "LATE_POSSIBLE")
            if self.mode == "late_crash":
                raise SimulatedCrash()
            hold_day(day, handoff.intent_id, receipt)
        if self.mode == "crash_after_dispatch":
            raise SimulatedCrash()
        return "UNKNOWN"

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
        return sha256(committed).hexdigest()

    def notify_master(self, hold):
        self.master_alerts.add(hold.sha256)
        return True

    def ports(self, **changes):
        ports = PublishingPorts(
            clock=lambda: self.now, native_clock=lambda: SimpleNamespace(
                utc=self.now, monotonic=timedelta(0), continuity_id="fixture-clock",
            ), state=self.state, sealed_inputs=lambda schedule: self.sealed,
            verify_live=lambda intent: self.live, check_account_health=self.health, approval=self,
            dispatch_once=self.dispatch, guarded_transport=lambda intent, *hooks: hooks,
            dispatch_evidence=self.read_evidence, post_evidence=self.dispatch_proof,
            observe_read_only=self.observe, writer=self.writer,
            retain_execution_receipt=self.retain_execution_receipt,
            owner_cleared=lambda hold: hold.sha256 in self.owner_clearances, notify_master=self.notify_master,
            revoke_grant=self.revoke, alert=self.alert,
        )
        return replace(ports, **changes)

    def run(self, handoff=None, *, wire=None, **port_changes):
        payload = (handoff or self.handoff).to_json() if wire is None else wire
        return publish_slot(self.schedule, payload, self.decision, ports=self.ports(**port_changes))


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


@pytest.mark.parametrize("missing", ["approval", "check_account_health", "dispatch_once", "writer", "revoke_grant"])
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
    assert account_unavailable.terminal == first.terminal
    assert account_unavailable.custody_status == "UNKNOWN"
    assert (harness.schedule.intent_id, "CUSTODY_UNKNOWN") in harness.alerts

    harness.writer.readable = True
    assert harness.run().custody_verified
    assert harness.native_calls == harness.writer.calls == 1


def test_later_slot_holds_when_unknown_notification_is_interrupted(tmp_path):
    harness = Harness(tmp_path)
    harness.mode = "ack_lost"

    def interrupted(*args):
        raise SimulatedCrash()

    with pytest.raises(SimulatedCrash):
        harness.run(revoke_grant=interrupted)
    following = Harness(tmp_path, "2030-01-01T13:00:00Z")
    result = following.run()
    assert result.hold_reason == "PRIOR_OUTCOME_UNRESOLVED"
    assert harness.native_calls == 1 and harness.writer.calls == 0
    assert following.native_calls == 0 and following.writer.calls == 0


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
    assert result.day_hold.sha256 in harness.master_alerts
    assert all(held.day_hold == result.day_hold for held in results)
    assert all(result.day_hold.sha256 in slot.master_alerts for slot in later)
    assert harness.native_calls == 1 and harness.writer.calls == 0

    intent_path = tmp_path / f"{harness.schedule.intent_id}.intent.json"
    intent = Intent.from_record(json.loads(intent_path.read_bytes()))
    update = LedgerUpdate(intent, result.terminal, result.reconciliation)
    harness.writer.committed = LedgerReadback(update.sha256, "7" * 64)
    assert harness.run().custody_verified

    tomorrow = Harness(tmp_path, "2030-01-02T12:00:00Z")
    held = tomorrow.run()
    assert held.hold_reason == "DAY_HELD_LATE_POSSIBLE"
    assert held.day_hold == result.day_hold
    assert tomorrow.native_calls == 0
    tomorrow.owner_clearances.add(result.day_hold.sha256)
    cleared = tomorrow.run()
    assert cleared.terminal.status == "CONFIRMED"
    assert tomorrow.native_calls == 1 and tomorrow.writer.calls == 1
    assert len(list(tmp_path.glob("*.day-hold-*.json"))) == 1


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

    gate = CommandStandingGate(exchange)
    result = invoke_slot_gate(request, gate=gate, ports=harness.ports())
    assert result.status == "ADMITTED"
    assert result.invocation_sha256 == sha256(request.encode()).hexdigest()
    assert result.admission.committed_audit == gate_wire(json.loads(harness.decision.committed_audit))
    audit_digest = sha256(result.admission.committed_audit).hexdigest()
    harness.handoff = replace(harness.handoff, gate_audit_sha256=audit_digest)
    harness.sealed = replace(harness.sealed, committed_audit_sha256=audit_digest, gate_invocation_sha256=result.invocation_sha256)
    publication = publish_slot(harness.schedule, harness.handoff.to_json(), result, ports=harness.ports())
    assert publication.terminal.status == "CONFIRMED"
    duplicate = gate.gate_invoke(request)
    assert duplicate.status == "EVIDENCE_ONLY" and duplicate.admission is None
    replay = gate.gate_readback(request.intent_id, result.invocation_sha256)
    assert replay.status == "EVIDENCE_ONLY" and replay.admission is None and replay.audit_bytes == result.audit_bytes
    assert calls == [
        {"schema_version": 1, "operation": "gate_invoke", **asdict(request)},
        {"schema_version": 1, "operation": "gate_invoke", **asdict(request)},
        {"schema_version": 1, "operation": "gate_readback", "intent_id": request.intent_id,
         "invocation_sha256": result.invocation_sha256},
    ]


@pytest.mark.parametrize(("exit_status", "expected"), [(2, "REFUSED"), (3, "UNCERTAIN"), (4, "ABSENT")])
def test_standing_gate_command_holds_and_readback_absence(tmp_path, exit_status, expected):
    harness = Harness(tmp_path)
    gate = CommandStandingGate(lambda raw: gate_reply(harness, json.loads(raw)["operation"], exit_status))
    result = gate.gate_readback(harness.schedule.intent_id, gate_request_for(harness).invocation_sha256)
    assert result.status == expected and result.admission is None and result.audit_bytes is None
    if exit_status == 4:
        with pytest.raises(CustodyUncertain):
            gate.gate_invoke(gate_request_for(harness))
    else:
        assert gate.gate_invoke(gate_request_for(harness)).admission is None


@pytest.mark.parametrize("change", [
    "audit-digest", "audit-pending", "audit-count", "wrong-slot", "readback-zero", "wrong-invocation", "different-row",
])
def test_standing_gate_refuses_substituted_or_unverified_admission(tmp_path, change):
    harness = Harness(tmp_path)

    def exchange(raw):
        op = json.loads(raw)["operation"]
        reply = gate_reply(harness, op, 0, audit_changes={"slotUtc": "2030-01-01T13:00:00Z"}
                           if change == "wrong-slot" else None)
        body = json.loads(reply.stdout)
        if change in ("audit-digest", "audit-pending", "audit-count"):
            key, value = {
                "audit-digest": ("sha256", "9" * 64),
                "audit-pending": ("pending_count", 1),
                "audit-count": ("record_count", 2),
            }[change]
            body["audit"][key] = value
        if change == "wrong-invocation":
            body["invocation_sha256"] = "9" * 64
        if change == "different-row":
            body["decision"]["auditRow"]["studioPostId"] = "9" * 19
        return CommandReply(0, gate_wire(body))

    gate = CommandStandingGate(exchange)
    with pytest.raises(CustodyUncertain):
        if change == "readback-zero":
            gate.gate_readback(harness.schedule.intent_id, gate_request_for(harness).invocation_sha256)
        else:
            gate.gate_invoke(gate_request_for(harness))


@pytest.mark.parametrize("failure", ["exit-three", "lost-response"])
def test_uncertain_gate_release_holds_durably_and_retains_original_readback(tmp_path, failure):
    harness = Harness(tmp_path)
    request = gate_request_for(harness)
    invocations = []

    def exchange(raw):
        wire = json.loads(raw)
        invocations.append(wire)
        if wire["operation"] == "gate_invoke":
            if failure == "lost-response":
                raise OSError("injected gate acknowledgement loss")
            return gate_reply(harness, "gate_invoke", 3)
        return gate_reply(harness, "gate_readback", 10)

    gate = CommandStandingGate(exchange)
    result = gate.gate_invoke(request)
    assert result.status == "UNCERTAIN"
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


def test_gate_crash_blocks_next_slot_before_an_old_intent_is_reopened(tmp_path):
    harness = Harness(tmp_path)

    def interrupted(raw):
        assert json.loads(raw)["operation"] == "gate_invoke"
        raise SimulatedCrash()

    with pytest.raises(SimulatedCrash):
        invoke_slot_gate(gate_request_for(harness), gate=CommandStandingGate(interrupted), ports=harness.ports())
    next_slot = Harness(tmp_path, "2030-01-01T13:00:00Z")
    assert next_slot.run().hold_reason == "PRIOR_OUTCOME_UNRESOLVED"
    assert next_slot.native_calls == 0 and next_slot.writer.calls == 0


def test_legacy_exit_three_retains_gate_invocation_in_the_account_hold(tmp_path):
    harness = Harness(tmp_path)
    harness.decision = replace(harness.decision, exit_status=3)
    result = harness.run()
    assert result.terminal.status == "UNKNOWN" and result.day_hold.reason == "GATE_UNCERTAIN"
    with harness.state.lock(harness.schedule.account_hold_key) as account:
        assert account.pending_action().gate_invocation_sha256 == harness.decision.invocation_sha256
    assert harness.native_calls == 0 and harness.writer.calls == 0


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
        "audit": record, "hold_reason": None, "timing": {},
    }))
