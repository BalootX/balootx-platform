"""Synthetic acceptance cases for the publishing account-health boundary."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import hashlib
import hmac
import os
from pathlib import Path
import stat
import tempfile
from threading import Lock

from hypothesis import given, settings, strategies as st
import pytest

from baloot_platform.publishing.account_health import (
    Acknowledgement,
    AlertReceipt,
    AlertStatus,
    CancellationState,
    Checkpoint,
    CheckpointBinding,
    ClassifierRule,
    DurabilityError,
    FileHealthStore,
    HealthPolicy,
    HealthState,
    ItemRead,
    Observation,
    ReadBinding,
    Readiness,
    Reason,
    Role,
    SignalKind,
    Signer,
    Source,
    SourceRead,
    UploadDocument,
    cancel_pending_on_hold,
    check_account_health,
    health_handoff_sha256,
)
from baloot_platform.publishing.contracts import SlotHandoff, derive_intent_id


def digest(label):
    return hashlib.sha256(label.encode()).hexdigest()


SLOT = datetime(2030, 1, 1, tzinfo=UTC)
ACCOUNT = digest("fixture-account")
MARKER_ROWS = {
    "sample-a": (Source.STUDIO, SignalKind.VIOLATION),
    "sample-b": (Source.NOTIFICATIONS, SignalKind.STRIKE),
    "sample-c": (Source.UPLOAD, SignalKind.RESTRICTION),
    "sample-d": (Source.FYF, SignalKind.REACH),
    "sample-e": (Source.PROFILE, SignalKind.REMOVAL),
    "sample-f": (Source.STUDIO, SignalKind.UNDER_REVIEW),
}
SIGNERS = {role: digest(f"fixture-signer-{role}") for role in Role}
KEYS = {signer: f"fixture-only-{role}".encode() for role, signer in SIGNERS.items()}


def signature(signer, message):
    return hmac.digest(KEYS[signer], message, "sha256").hex()


def verify(signer, message, proof):
    return signer in KEYS and hmac.compare_digest(signature(signer, message), proof)


class Witness:
    def __init__(self):
        self.pin = None
        self.lock = Lock()
        self.before_commit = lambda: None
        self.on_commit = lambda: None

    @contextmanager
    def __call__(self, account):
        assert account == ACCOUNT
        with self.lock:
            yield self

    def read(self):
        return self.pin

    def commit(self, pin):
        assert pin.revision == (self.pin.revision if self.pin else 0) + 1
        self.before_commit()
        self.pin = pin
        self.on_commit()


class MemoryState:
    """Exercise the gate through its state port for the generated inputs."""

    current = None

    @contextmanager
    def __call__(self, account):
        assert account == ACCOUNT
        yield self

    def load(self):
        return (self.current.revision, self.current) if self.current else (0, None)

    def save(self, state):
        revision, _ = self.load()
        assert state.revision == revision + 1
        self.current = state


class Scenario:
    def __init__(self, root, *, provision=True, sync_directory=None, memory=None):
        self.now = SLOT
        self.witness = Witness()
        self.memory = memory
        self.store = (
            memory
            if memory is not None
            else FileHealthStore(root, self.witness, sync_directory=sync_directory)
        )
        self.path = root / f"{ACCOUNT}.json"
        self.policy = HealthPolicy(
            locale="en-XA",
            admission_max_age_seconds=60,
            full_read_budget_seconds=15,
            submit_read_budget_seconds=10,
            alert_attempt_seconds=30,
            alert_retry_seconds=30,
            classifier=tuple(
                ClassifierRule(source=source, marker_sha256=digest(label), kind=kind)
                for label, (source, kind) in MARKER_ROWS.items()
            ),
            signers=tuple(
                Signer(identity_sha256=signer, role=role)
                for role, signer in SIGNERS.items()
            ),
        )
        self.handoff = SlotHandoff(
            schema_version=1,
            slot_utc=SLOT.isoformat().replace("+00:00", "Z"),
            deadline_utc=(SLOT + timedelta(seconds=120))
            .isoformat()
            .replace("+00:00", "Z"),
            account_binding_sha256=ACCOUNT,
            day_pack_sha256=digest("fixture-pack"),
            packet_id="0001-000000001-01",
            clip_sha256=digest("fixture-clip"),
            caption_sha256=digest("fixture-caption"),
            gate_decision="RELEASED",
            gate_audit_row_id="1" * 32,
            gate_audit_sha256=digest("fixture-audit"),
            approval_authority_sha256=digest("fixture-authority"),
            intent_id=derive_intent_id(ACCOUNT, "2030-01-01T00:00:00Z"),
        )
        self.binding = CheckpointBinding(
            session_sha256=digest("fixture-session"),
            policy_sha256=self.policy.sha256,
            upload=UploadDocument(
                tab_sha256=digest("fixture-tab"), document_sha256=digest("fixture-doc")
            ),
        )
        self.source_binding = ReadBinding(
            account_sha256=ACCOUNT,
            session_sha256=self.binding.session_sha256,
            locale=self.policy.locale,
        )
        self.reads = []
        self.alerts = []
        self.launches = []
        self.adjust = lambda value: value
        self.observe_for = 0
        self.alert_for = 7
        self.alert_fails = False
        if provision:
            first = self.check()
            assert first.hold.reasons == (Reason.STATE_UNVERIFIED,)
            assert self.check(ack=self.sign(first.hold, Role.OWNER)).clear
            self.reads.clear()
            self.alerts.clear()

    def observe(self, handoff, checkpoint, *, deadline):
        assert handoff == self.handoff
        self.reads.append((checkpoint, deadline))
        self.now += timedelta(seconds=self.observe_for)
        sources = (
            (Source.UPLOAD,)
            if checkpoint == Checkpoint.BEFORE_SUBMIT
            else tuple(Source)
        )
        readings = []
        for source in sources:
            count = {Source.STUDIO: 30, Source.FYF: 3}.get(source, 1)
            readings.append(
                SourceRead(
                    source=source,
                    binding=self.source_binding,
                    complete=True,
                    available_count=count,
                    items=tuple(
                        ItemRead(identity_sha256=digest(f"{source}-{n}"))
                        for n in range(count)
                    ),
                )
            )
        return self.adjust(
            Observation(
                checkpoint=checkpoint,
                handoff_sha256=health_handoff_sha256(handoff),
                policy_sha256=self.policy.sha256,
                observed_at=self.now,
                sources=tuple(readings),
                upload=self.binding.upload,
                readiness=Readiness.READY,
            )
        )

    def alert(self, hold, *, deadline):
        self.alerts.append((hold.sha256, deadline))
        # The alert port can see the hold and pending retry in the committed state.
        assert hold.sha256 == self.load().active_hold.hold.sha256
        assert self.load().active_hold.receipt is None
        self.now += timedelta(seconds=self.alert_for)
        if self.alert_fails:
            raise OSError("fixture channel unavailable")
        return AlertReceipt(hold_sha256=hold.sha256, received_at=self.now)

    def load(self):
        # The fixture alert runs under the transaction's witness lock.
        if self.memory is not None:
            return self.memory.current
        return HealthState.model_validate_json(self.path.read_bytes())

    def sign(self, hold, default_role, **changes):
        ack = Acknowledgement(
            hold_sha256=hold.sha256,
            account_sha256=ACCOUNT,
            generation=hold.generation,
            role=default_role,
            signer_sha256=SIGNERS[default_role],
            signature="placeholder",
        ).model_copy(update=changes)
        return ack.model_copy(
            update={"signature": signature(ack.signer_sha256, ack.signed_payload())}
        )

    def check(self, checkpoint=Checkpoint.ADMISSION, *, ack=None):
        return check_account_health(
            self.handoff,
            checkpoint,
            binding=self.binding,
            policy=self.policy,
            observe=self.observe,
            alert=self.alert,
            state=self.store,
            verify_signature=verify,
            clock=lambda: self.now,
            acknowledgement=ack,
        )

    def launch_if_clear(self, *, ack=None, before_submit=None):
        decision = self.check(ack=ack)
        if decision.clear:
            if before_submit:
                before_submit()
            decision = self.check(Checkpoint.BEFORE_SUBMIT)
        if decision.clear:
            self.launches.append(self.handoff.intent_id)
        return decision

    def assert_hold(self, result, reason, *, alerted=True):
        assert not result.clear and not self.launches
        assert reason in result.hold.reasons
        if alerted:
            assert result.alert_status == AlertStatus.ON_TIME
            active = self.load().active_hold
            assert active.receipt.hold_sha256 == result.hold.sha256
            assert (
                timedelta(0)
                < active.receipt.received_at - result.hold.detected_at
                <= timedelta(seconds=300)
            )

    def markers(self, *labels):
        self.adjust = lambda envelope: self.apply_markers(envelope, labels)

    def apply_markers(self, envelope, labels):
        sources = []
        for reading in envelope.sources:
            markers = tuple(
                digest(label)
                for label in labels
                if MARKER_ROWS[label][0] == reading.source
            )
            if markers:
                first, *others = reading.items
                reading = reading.model_copy(
                    update={
                        "items": (
                            first.model_copy(update={"marker_sha256s": markers}),
                            *others,
                        )
                    }
                )
            sources.append(reading)
        return envelope.model_copy(update={"sources": tuple(sources)})


# 1. Clean baseline enters both guarded checkpoints and calls the launcher once.
def test_clean_baseline(tmp_path):
    flow = Scenario(tmp_path)
    assert flow.launch_if_clear().clear
    assert flow.launches == [flow.handoff.intent_id]
    assert [phase for phase, _ in flow.reads] == [
        Checkpoint.ADMISSION,
        Checkpoint.BEFORE_SUBMIT,
    ]
    assert not flow.alerts
    assert flow.load().in_progress.checkpoint == Checkpoint.BEFORE_SUBMIT
    assert flow.check(Checkpoint.AFTER_ACK).clear
    assert flow.load().in_progress is None
    assert flow.launches == [flow.handoff.intent_id]


# 2–5. Warnings from each source stop the launcher and obtain a timed receipt.
@pytest.mark.parametrize(
    "label,role",
    [
        ("sample-a", Role.OWNER),
        ("sample-b", Role.OWNER),
        ("sample-c", Role.OWNER),
        ("sample-d", Role.MASTER),
        ("sample-e", Role.OWNER),
        ("sample-f", Role.OWNER),
    ],
)
def test_new_signal(tmp_path, label, role):
    flow = Scenario(tmp_path)
    flow.markers(label)
    result = flow.launch_if_clear()
    flow.assert_hold(result, Reason.SIGNAL)
    assert result.hold.required_role == role
    assert result.hold.signals[0].kind == MARKER_ROWS[label][1]


# 6. The same authenticated signal permits one launch, including after reopening.
def test_same_acknowledged_signal(tmp_path):
    flow = Scenario(tmp_path)
    flow.markers("sample-d")
    result = flow.launch_if_clear()
    flow.assert_hold(result, Reason.SIGNAL)
    assert flow.check(ack=flow.sign(result.hold, Role.MASTER)).clear
    flow.store = FileHealthStore(tmp_path, flow.witness)
    assert flow.launch_if_clear().clear
    assert flow.launches == [flow.handoff.intent_id]


# 7. A fresh warning is held independently of the acknowledged baseline.
def test_acknowledged_signal_plus_new_signal(tmp_path):
    flow = Scenario(tmp_path)
    flow.markers("sample-d")
    held = flow.launch_if_clear()
    flow.assert_hold(held, Reason.SIGNAL)
    flow.markers("sample-d", "sample-a")
    result = flow.launch_if_clear(ack=flow.sign(held.hold, Role.MASTER))
    flow.assert_hold(result, Reason.SIGNAL)
    assert {signal.kind for signal in result.hold.signals} == {SignalKind.VIOLATION}


# 8. An unavailable or incomplete source yields UNREADABLE. A full recovery can clear.
@pytest.mark.parametrize("fault", ["timeout", "missing", "truncated"])
def test_unreadable(tmp_path, fault):
    flow = Scenario(tmp_path)

    def fault_read(snapshot):
        if fault == "timeout":
            raise TimeoutError
        studio, *rest = snapshot.sources
        sources = (
            tuple(rest)
            if fault == "missing"
            else (studio.model_copy(update={"items": studio.items[:-1]}), *rest)
        )
        return snapshot.model_copy(update={"sources": sources})

    flow.adjust = fault_read
    held = flow.launch_if_clear()
    flow.assert_hold(held, Reason.UNREADABLE)
    assert held.hold.required_role == Role.MASTER
    ack = flow.sign(held.hold, Role.MASTER)
    assert not flow.check(ack=ack).clear
    assert flow.check().hold == held.hold
    flow.adjust = lambda snapshot: snapshot
    assert flow.launch_if_clear(ack=ack).clear


def test_partial_warning_requires_owner_after_read_recovers(tmp_path):
    flow = Scenario(tmp_path)

    def truncate(snapshot):
        studio, *others = flow.apply_markers(snapshot, ("sample-a",)).sources
        partial = studio.model_copy(update={"items": studio.items[:-1]})
        return snapshot.model_copy(update={"sources": (partial, *others)})

    flow.adjust = truncate
    held = flow.launch_if_clear()
    flow.assert_hold(held, Reason.UNREADABLE)
    assert held.hold.required_role == Role.OWNER
    flow.adjust = lambda snapshot: snapshot
    flow.assert_hold(
        flow.launch_if_clear(ack=flow.sign(held.hold, Role.MASTER)), Reason.SIGNAL
    )
    assert flow.launch_if_clear(ack=flow.sign(held.hold, Role.OWNER)).clear


def test_malformed_source_cannot_erase_independent_warning(tmp_path):
    flow = Scenario(tmp_path)

    def malformed(snapshot):
        *other, analytics = flow.apply_markers(snapshot, ("sample-a",)).sources
        broken = analytics.model_copy(update={"available_count": "fixture-invalid"})
        return snapshot.model_copy(update={"sources": (*other, broken)})

    flow.adjust = malformed
    held = flow.launch_if_clear()
    flow.assert_hold(held, Reason.UNREADABLE)
    assert held.hold.required_role == Role.OWNER
    active = flow.load().active_hold.hold
    assert active.observation_error_classes == ("ValidationError",)
    assert {signal.kind for signal in active.signals} == {SignalKind.VIOLATION}

    flow.store = FileHealthStore(tmp_path, flow.witness)
    flow.adjust = lambda snapshot: snapshot
    flow.assert_hold(
        flow.launch_if_clear(ack=flow.sign(held.hold, Role.MASTER)), Reason.SIGNAL
    )
    assert flow.launch_if_clear(ack=flow.sign(held.hold, Role.OWNER)).clear


def test_transport_timeout_persists_hold_before_restart(tmp_path):
    class FixtureTransportTimeout(Exception):
        pass

    flow = Scenario(tmp_path)

    def stage():
        def fail(snapshot):
            assert snapshot.checkpoint == Checkpoint.BEFORE_SUBMIT
            raise FixtureTransportTimeout("fixture-private-error-message")

        flow.adjust = fail

    held = flow.launch_if_clear(before_submit=stage)
    flow.assert_hold(held, Reason.UNREADABLE)
    assert flow.load().active_hold.hold.observation_error_classes == (
        "FixtureTransportTimeout",
    )
    assert b"fixture-private-error-message" not in flow.path.read_bytes()
    flow.store = FileHealthStore(tmp_path, flow.witness)
    flow.adjust = lambda snapshot: snapshot
    flow.reads.clear()
    restarted = flow.launch_if_clear()
    assert restarted.hold.sha256 == held.hold.sha256
    assert not flow.reads and not flow.launches


def unknown_marker(snapshot, label):
    studio, *rest = snapshot.sources
    first, *items = studio.items
    unknown = first.model_copy(update={"marker_sha256s": (digest(label),)})
    return snapshot.model_copy(
        update={
            "sources": (
                studio.model_copy(update={"items": (unknown, *items)}),
                *rest,
            )
        }
    )


# 9. The locale and the classifier's exact markers are both closed sets.
@pytest.mark.parametrize("fault", ["locale", "invented blue label", "زوزو فوفو"])
def test_locale_or_unclassified(tmp_path, fault):
    flow = Scenario(tmp_path)

    def fault_read(snapshot):
        if fault != "locale":
            return unknown_marker(snapshot, fault)
        source, *rest = snapshot.sources
        changed = source.binding.model_copy(update={"locale": "ar-XB"})
        return snapshot.model_copy(
            update={
                "sources": (
                    source.model_copy(update={"binding": changed}),
                    *rest,
                )
            }
        )

    flow.adjust = fault_read
    held = flow.launch_if_clear()
    flow.assert_hold(held, Reason.UNCLASSIFIED)
    assert held.hold.required_role == Role.OWNER


# 10. A restart denies before observing again, including old CLEAR-state replay.
@pytest.mark.parametrize("damage", ["intact", "missing", "corrupt", "replayed"])
def test_restart_holds_before_fresh_read(tmp_path, damage):
    flow = Scenario(tmp_path)
    older_clear = flow.path.read_bytes()
    flow.markers("sample-a")
    first = flow.launch_if_clear()
    flow.assert_hold(first, Reason.SIGNAL)
    flow.store = FileHealthStore(tmp_path, flow.witness)
    if damage == "missing":
        flow.path.unlink()
    elif damage == "corrupt":
        flow.path.write_bytes(b"fixture-corruption")
    elif damage == "replayed":
        flow.path.write_bytes(older_clear)
    flow.reads.clear()
    again = flow.launch_if_clear()
    assert not flow.reads
    flow.assert_hold(
        again, Reason.SIGNAL if damage == "intact" else Reason.STATE_UNVERIFIED
    )
    if damage != "intact":
        assert again.hold.generation > first.hold.generation
        assert again.hold.required_role == Role.OWNER


# 11. Wrong claims and wrong keys never clear; an owner can clear the exact hold.
@pytest.mark.parametrize(
    "fault", ["digest", "account", "signer", "role", "generation", "signature"]
)
def test_stale_or_unauthorized_acknowledgement(tmp_path, fault):
    flow = Scenario(tmp_path)
    flow.markers("sample-f")
    first = flow.launch_if_clear()
    flow.assert_hold(first, Reason.SIGNAL)
    changes = {
        "digest": {"hold_sha256": digest("different-hold")},
        "account": {"account_sha256": digest("different-account")},
        "signer": {"signer_sha256": SIGNERS[Role.MASTER]},
        "role": {"role": Role.MASTER, "signer_sha256": SIGNERS[Role.MASTER]},
        "generation": {"generation": first.hold.generation + 1},
        "signature": {},
    }
    ack = flow.sign(first.hold, Role.OWNER, **changes[fault])
    if fault == "signature":
        ack = ack.model_copy(update={"signature": "fixture-forgery"})
    flow.assert_hold(flow.launch_if_clear(ack=ack), Reason.SIGNAL)
    assert flow.launch_if_clear(ack=flow.sign(first.hold, Role.OWNER)).clear


# 12. An alert failure persists retry work. A later observed receipt keeps the HOLD.
def test_alert_failure_and_restart_retry(tmp_path):
    flow = Scenario(tmp_path)
    flow.markers("sample-a")
    flow.alert_fails = True
    held = flow.launch_if_clear()
    flow.assert_hold(held, Reason.SIGNAL, alerted=False)
    assert held.alert_status == AlertStatus.PENDING
    active = flow.load().active_hold
    assert active.receipt is None and active.retry_at > flow.now
    flow.store = FileHealthStore(tmp_path, flow.witness)
    flow.alert_fails = False
    assert flow.launch_if_clear().alert_status == AlertStatus.PENDING
    assert len(flow.alerts) == 1
    flow.now = active.retry_at
    flow.assert_hold(flow.launch_if_clear(), Reason.SIGNAL)
    assert [key for key, _ in flow.alerts] == [held.hold.sha256] * 2


@pytest.mark.parametrize("interruption", ["before_witness", "before_promotion"])
def test_interrupted_retry_update_preserves_pending_alert(
    tmp_path, monkeypatch, interruption
):
    flow = Scenario(tmp_path)
    flow.markers("sample-a")
    flow.alert_fails = True
    first = flow.launch_if_clear()
    flow.assert_hold(first, Reason.SIGNAL, alerted=False)
    original_bytes = flow.path.read_bytes()
    flow.now = flow.load().active_hold.retry_at

    def interrupt():
        raise OSError("fixture interruption during retry update")

    replace_file = os.replace

    def interrupt_promotion(source, destination):
        if destination == flow.path:
            interrupt()
        replace_file(source, destination)

    with monkeypatch.context() as crash:
        if interruption == "before_witness":
            crash.setattr(flow.witness, "before_commit", interrupt)
        else:
            crash.setattr(os, "replace", interrupt_promotion)
        with pytest.raises(DurabilityError):
            flow.launch_if_clear()

    assert flow.path.read_bytes() == original_bytes
    assert flow.path.with_suffix(".pending").is_file()
    flow.store = FileHealthStore(tmp_path, flow.witness)
    flow.alert_fails = False
    flow.now += timedelta(seconds=flow.policy.alert_retry_seconds)
    recovered = flow.launch_if_clear()
    assert [key for key, _ in flow.alerts[:3]] == [first.hold.sha256] * 3
    if interruption == "before_witness":
        flow.assert_hold(recovered, Reason.STATE_UNVERIFIED)
        assert recovered.hold.required_role == Role.OWNER
        assert recovered.hold.signals == first.hold.signals
    else:
        flow.assert_hold(recovered, Reason.SIGNAL)
        assert recovered.hold == first.hold


def test_unverified_baseline_keeps_committed_alert_job(tmp_path, monkeypatch):
    flow = Scenario(tmp_path)
    flow.markers("sample-a")
    flow.alert_fails = True
    first = flow.launch_if_clear()
    flow.assert_hold(first, Reason.SIGNAL, alerted=False)
    monkeypatch.setitem(KEYS, SIGNERS[Role.OWNER], b"fixture-rotated-key")

    flow.store = FileHealthStore(tmp_path, flow.witness)
    assert flow.launch_if_clear().hold == first.hold
    flow.now = flow.load().active_hold.retry_at
    flow.alert_fails = False
    recovered = flow.launch_if_clear()
    flow.assert_hold(recovered, Reason.STATE_UNVERIFIED)
    assert recovered.hold.signals == first.hold.signals
    assert [key for key, _ in flow.alerts] == [
        first.hold.sha256,
        first.hold.sha256,
        recovered.hold.sha256,
    ]


def test_unwitnessed_hold_never_falls_back_to_clear_admission(tmp_path, monkeypatch):
    flow = Scenario(tmp_path)

    def stage():
        def interrupt():
            raise OSError("fixture interrupted before hold witness")

        def warning(snapshot):
            monkeypatch.setattr(flow.witness, "before_commit", interrupt)
            return flow.apply_markers(snapshot, ("sample-c",))

        flow.adjust = warning

    with pytest.raises(DurabilityError):
        flow.launch_if_clear(before_submit=stage)
    monkeypatch.undo()
    flow.store = FileHealthStore(tmp_path, flow.witness)
    flow.reads.clear()
    result = flow.launch_if_clear()
    flow.assert_hold(result, Reason.STATE_UNVERIFIED)
    assert result.hold.required_role == Role.OWNER
    assert not flow.reads


@pytest.mark.parametrize("operation", ["write", "fsync"])
def test_unwitnessed_hold_write_failure_requires_owner_recovery(
    tmp_path, monkeypatch, operation
):
    flow = Scenario(tmp_path)
    open_temporary = tempfile.NamedTemporaryFile

    def fail(*_args):
        raise OSError("fixture interruption before staging")

    with monkeypatch.context() as crash:

        @contextmanager
        def fail_temp_write(**options):
            with open_temporary(**options) as stream:
                crash.setattr(stream, "write", fail)
                yield stream

        def warning(snapshot):
            pending = flow.load().in_progress
            assert pending.checkpoint == Checkpoint.BEFORE_SUBMIT
            assert pending.handoff_sha256 == health_handoff_sha256(flow.handoff)
            if operation == "write":
                crash.setattr(tempfile, "NamedTemporaryFile", fail_temp_write)
            else:
                crash.setattr(os, "fsync", fail)
            return flow.apply_markers(snapshot, ("sample-c",))

        def stage():
            flow.adjust = warning

        with pytest.raises(DurabilityError):
            flow.launch_if_clear(before_submit=stage)

    assert flow.load().in_progress.checkpoint == Checkpoint.BEFORE_SUBMIT
    assert not flow.path.with_suffix(".pending").exists()
    assert not flow.alerts and not flow.launches

    flow.store = FileHealthStore(tmp_path, flow.witness)
    flow.adjust = lambda snapshot: snapshot
    flow.reads.clear()
    result = flow.launch_if_clear()
    flow.assert_hold(result, Reason.STATE_UNVERIFIED)
    assert result.hold.required_role == Role.OWNER
    assert not flow.reads
    assert flow.check(ack=flow.sign(result.hold, Role.MASTER)).hold == result.hold
    assert not flow.reads and not flow.launches


def test_alert_readback_can_miss_the_deadline(tmp_path):
    flow = Scenario(tmp_path)
    flow.markers("sample-a")
    flow.alert_for = 301
    result = flow.launch_if_clear()
    flow.assert_hold(result, Reason.SIGNAL, alerted=False)
    assert result.alert_status == AlertStatus.LATE
    assert (
        flow.load().active_hold.receipt.received_at
        == result.hold.detected_at + timedelta(seconds=301)
    )


# 13. Drive cancellation and read-only reconciliation through the scheduling variant.
def test_synthetic_t_minus_15_cancellation(tmp_path):
    flow = Scenario(tmp_path)
    flow.markers("sample-a")
    scheduled_at = SLOT + timedelta(minutes=15)
    flow.now = scheduled_at - timedelta(minutes=15)
    held = flow.launch_if_clear()
    flow.assert_hold(held, Reason.SIGNAL)
    pending = (digest("fixture-post-a"), digest("fixture-post-b"))
    calls = []
    reads = []
    verify_second = False

    class IntentStore:
        def __init__(self):
            self.claimed = {}
            self.confirmed = set()

        def claim(self, item, hold_sha256):
            if item in self.confirmed:
                return CancellationState.CANCELLED
            if item in self.claimed:
                return CancellationState.UNKNOWN
            self.claimed[item] = hold_sha256
            return CancellationState.NEW

        def confirm(self, item):
            assert item in self.claimed
            self.confirmed.add(item)

    intents = IntentStore()

    def cancel_stub(item):
        assert intents.claimed[item] == held.hold.sha256
        calls.append(item)
        if item == pending[1]:
            raise TimeoutError("fixture cancellation acknowledgement missing")
        return True

    def read_stub(item):
        reads.append(item)
        return verify_second

    def run_variant(decision):
        return cancel_pending_on_hold(
            decision,
            (*pending, pending[1]),
            intents=intents,
            cancel=cancel_stub,
            read_cancelled=read_stub,
        )

    unknown = {
        pending[0]: CancellationState.CANCELLED,
        pending[1]: CancellationState.UNKNOWN,
    }
    assert run_variant(held) == unknown
    assert run_variant(flow.check()) == unknown
    assert tuple(calls) == pending and reads == [pending[1]] * 2
    assert intents.claimed == dict.fromkeys(pending, held.hold.sha256)
    assert intents.confirmed == {pending[0]}

    verify_second = True
    assert run_variant(flow.check()) == dict.fromkeys(
        pending, CancellationState.CANCELLED
    )
    assert tuple(calls) == pending and reads == [pending[1]] * 3
    assert not flow.launches


# 14. A marker outside the configured source's allowlist always denies.
@given(label=st.text().filter(lambda value: value not in MARKER_ROWS))
@settings(max_examples=30, deadline=None)
def test_out_of_allowlist_property(label):
    flow = Scenario(Path("."), memory=MemoryState())
    flow.adjust = lambda snapshot: unknown_marker(snapshot, label)
    flow.assert_hold(flow.launch_if_clear(), Reason.UNCLASSIFIED)


@pytest.mark.parametrize(
    "fault,reason",
    [
        ("BLANK", Reason.BLANK),
        ("SLOW", Reason.SLOW),
        ("WRONG_ACCOUNT", Reason.WRONG_ACCOUNT),
        ("UNCOMMITTED", Reason.UNCOMMITTED),
        ("INACCESSIBLE", Reason.INACCESSIBLE),
        ("OWNER_PROMPT", Reason.OWNER_PROMPT),
        ("UPLOAD_UNREADY", Reason.UPLOAD_UNREADY),
        ("LIVE_UNREADABLE", Reason.UNREADABLE),
        ("UPLOAD_WARNING", Reason.SIGNAL),
    ],
)
def test_before_submit_readiness(tmp_path, fault, reason):
    flow = Scenario(tmp_path)

    def stage():
        def change(snapshot):
            assert snapshot.checkpoint == Checkpoint.BEFORE_SUBMIT
            if fault == "WRONG_ACCOUNT":
                reading = snapshot.sources[0]
                wrong = reading.binding.model_copy(
                    update={"account_sha256": digest("wrong")}
                )
                return snapshot.model_copy(
                    update={"sources": (reading.model_copy(update={"binding": wrong}),)}
                )
            if fault == "UNCOMMITTED":
                return snapshot.model_copy(update={"upload": None})
            if fault == "LIVE_UNREADABLE":
                return snapshot.model_copy(update={"sources": ()})
            if fault == "UPLOAD_WARNING":
                return flow.apply_markers(snapshot, ("sample-c",))
            if fault == "SLOW":
                return snapshot
            return snapshot.model_copy(update={"readiness": Readiness(fault)})

        flow.adjust = change
        if fault == "SLOW":
            flow.observe_for = flow.policy.submit_read_budget_seconds

    flow.assert_hold(flow.launch_if_clear(before_submit=stage), reason)
    assert [phase for phase, _ in flow.reads] == [
        Checkpoint.ADMISSION,
        Checkpoint.BEFORE_SUBMIT,
    ]


@pytest.mark.parametrize(
    "fault", ["stale", "cross_tab", "cross_session", "different_slot", "policy"]
)
def test_admission_binding(tmp_path, fault):
    flow = Scenario(tmp_path)

    def stage():
        if fault == "stale":
            flow.now += timedelta(seconds=flow.policy.admission_max_age_seconds)
        elif fault == "cross_tab":
            upload = flow.binding.upload.model_copy(
                update={"tab_sha256": digest("other-tab")}
            )
            flow.binding = flow.binding.model_copy(update={"upload": upload})
        elif fault == "cross_session":
            flow.binding = flow.binding.model_copy(
                update={"session_sha256": digest("other-session")}
            )
        elif fault == "different_slot":
            later = "2030-01-01T00:01:00Z"
            flow.handoff = replace(
                flow.handoff,
                slot_utc=later,
                deadline_utc="2030-01-01T00:03:00Z",
                intent_id=derive_intent_id(ACCOUNT, later),
            )
        else:
            flow.policy = flow.policy.model_copy(update={"locale": "ar-XB"})
            flow.binding = flow.binding.model_copy(
                update={"policy_sha256": flow.policy.sha256}
            )

    flow.assert_hold(
        flow.launch_if_clear(before_submit=stage), Reason.ADMISSION_UNVERIFIED
    )
    assert [phase for phase, _ in flow.reads] == [Checkpoint.ADMISSION]


def test_persisting_ready_state_cannot_extend_slot(tmp_path):
    flow = Scenario(tmp_path)

    def stage():
        def ready(snapshot):
            flow.witness.on_commit = lambda: setattr(
                flow, "now", SLOT + timedelta(seconds=120)
            )
            return snapshot

        flow.adjust = ready

    flow.assert_hold(flow.launch_if_clear(before_submit=stage), Reason.SLOW)


def test_failed_late_ready_hold_requires_owner_recovery(tmp_path, monkeypatch):
    flow = Scenario(tmp_path)

    with monkeypatch.context() as crash:

        def fail_before_staging(**_options):
            raise OSError("fixture unavailable before staging the late hold")

        def witness_slow_ready():
            # Admission expires first and the submit slot is still open.
            flow.now = SLOT + timedelta(seconds=90)
            flow.witness.on_commit = lambda: None
            crash.setattr(tempfile, "NamedTemporaryFile", fail_before_staging)

        def stage():
            def ready(snapshot):
                flow.witness.on_commit = witness_slow_ready
                return snapshot

            flow.adjust = ready

        with pytest.raises(DurabilityError):
            flow.launch_if_clear(before_submit=stage)

    witnessed = flow.load()
    assert witnessed.admission.before_submit_at is not None
    assert witnessed.in_progress.checkpoint == Checkpoint.BEFORE_SUBMIT
    assert not flow.path.with_suffix(".pending").exists()
    assert not flow.alerts and not flow.launches

    flow.store = FileHealthStore(tmp_path, flow.witness)
    flow.adjust = lambda snapshot: snapshot
    flow.reads.clear()
    result = flow.launch_if_clear()
    flow.assert_hold(result, Reason.STATE_UNVERIFIED)
    assert result.hold.required_role == Role.OWNER
    assert not flow.reads and not flow.launches


def test_post_ack_hold_leaves_confirmed_outcome_and_denies_future_work(tmp_path):
    flow = Scenario(tmp_path)
    assert flow.launch_if_clear().clear
    confirmed = {flow.handoff.intent_id: "CONFIRMED"}
    flow.markers("sample-b")
    after = flow.check(Checkpoint.AFTER_ACK)
    assert not after.clear and after.alert_status == AlertStatus.ON_TIME
    assert confirmed == {flow.handoff.intent_id: "CONFIRMED"}
    assert flow.launches == [flow.handoff.intent_id]
    assert [phase for phase, _ in flow.reads] == list(Checkpoint)
    flow.store = FileHealthStore(tmp_path, flow.witness)
    flow.launches.clear()
    flow.reads.clear()
    flow.assert_hold(flow.launch_if_clear(), Reason.SIGNAL)
    assert not flow.reads


def test_file_and_directory_sync_precede_hold_and_alert(tmp_path, monkeypatch):
    order = []
    original = os.fsync

    def track(descriptor):
        order.append(
            "directory" if stat.S_ISDIR(os.fstat(descriptor).st_mode) else "file"
        )
        original(descriptor)

    monkeypatch.setattr(os, "fsync", track)
    flow = Scenario(tmp_path, provision=False)
    flow.witness.on_commit = lambda: order.append("witness")
    real_alert = flow.alert

    def alert(hold, *, deadline):
        order.append("alert")
        return real_alert(hold, deadline=deadline)

    flow.alert = alert
    flow.assert_hold(flow.launch_if_clear(), Reason.STATE_UNVERIFIED)
    assert order == [
        "file",
        "directory",
        "witness",
        "directory",
        "alert",
        "file",
        "directory",
        "witness",
        "directory",
    ]


def test_failed_sync_raises_and_never_launches(tmp_path):
    def failed_sync(_):
        raise OSError("fixture sync failure")

    flow = Scenario(tmp_path, provision=False, sync_directory=failed_sync)
    with pytest.raises(DurabilityError):
        flow.launch_if_clear()
    assert not flow.launches and not flow.alerts and not flow.reads
    assert flow.witness.pin is None


def test_reverified_baseline_loses_clear_when_key_no_longer_authenticates(
    tmp_path, monkeypatch
):
    flow = Scenario(tmp_path)
    flow.markers("sample-a")
    first = flow.launch_if_clear()
    flow.assert_hold(first, Reason.SIGNAL)
    assert flow.check(ack=flow.sign(first.hold, Role.OWNER)).clear
    monkeypatch.setitem(KEYS, SIGNERS[Role.OWNER], b"fixture-rotated-key")
    flow.reads.clear()
    flow.assert_hold(flow.launch_if_clear(), Reason.STATE_UNVERIFIED)
    assert not flow.reads
