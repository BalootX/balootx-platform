from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta, tzinfo
import json
import os
from pathlib import Path
from threading import Barrier, Condition, Event

import pytest

from baloot_platform.publishing import cutoff_guard, native_submit
from baloot_platform.publishing.contracts import SlotHandoff, derive_intent_id, parse_utc
from baloot_platform.publishing.native_submit import (
    GUARD_VERSION,
    ClockReading,
    NativeEventEvidence,
    NativeEventState,
    NativeTarget,
    deadline_digest,
    dispatch_attempt,
    dispatch_once,
)

SLOT = datetime(2031, 1, 1, 12, tzinfo=UTC)
CLOSE = SLOT + timedelta(seconds=120)
TICK = timedelta(microseconds=1)
MARGIN_MS = 25
ADMIT_UNTIL = CLOSE - timedelta(milliseconds=MARGIN_MS)
POST_FRAME = "synthetic-frame/synthetic-loader"
TARGET = NativeTarget(
    "synthetic-tab", "synthetic-document", "synthetic-target", POST_FRAME, "synthetic-post-target"
)
APPROVAL = "a" * 64
SHARED_HANDSHAKES = Path(__file__).parent / "fixtures" / "publishing_cutoff_handshake"


@pytest.fixture
def handoff():
    account = "b" * 64
    slot_utc = "2031-01-01T12:00:00Z"
    return SlotHandoff(
        schema_version=1,
        slot_utc=slot_utc,
        deadline_utc="2031-01-01T12:02:00Z",
        account_binding_sha256=account,
        day_pack_sha256="c" * 64,
        packet_id="1234-123456789-01",
        clip_sha256="d" * 64,
        caption_sha256="e" * 64,
        gate_decision="RELEASED",
        gate_audit_row_id="f" * 32,
        gate_audit_sha256="1" * 64,
        approval_authority_sha256=APPROVAL,
        intent_id=derive_intent_id(account, slot_utc),
    )


class FakeClock:
    def __init__(self, utc=SLOT):
        self.utc = utc
        self.monotonic = timedelta(hours=1)
        self.epoch = "initial"

    def __call__(self):
        return ClockReading(self.utc, self.monotonic, self.epoch)

    def advance_to(self, utc):
        self.monotonic += utc - self.utc
        self.utc = utc


class SyntheticIntentStore:
    def __init__(self, root: Path):
        self.root = root

    def __call__(self, handoff, target):
        path = self.root / handoff.intent_id
        payload = handoff.to_json() + repr(target).encode("utf-8")
        try:
            with path.open("xb") as intent:
                intent.write(payload)
        except FileExistsError:
            return False
        return path.read_bytes() == payload


class SyntheticDayState:
    def __init__(self):
        self.holds = {}
        self.notifications = []
        self.uncertain_days = set()

    def hold(self, day, intent_id, evidence):
        if day not in self.holds:
            self.holds[day] = (intent_id, evidence)
            self.notifications.append((day, intent_id, evidence.state))


class FakeTransport:
    def __init__(self, before_press=None, before_release=None, before_enqueue=None, day_state=None):
        self.before_press = before_press
        self.before_release = before_release
        self.before_enqueue = before_enqueue
        self.before_commit = None
        self.target = TARGET
        self.approval = APPROVAL
        self.handshake = None
        self.margin = MARGIN_MS
        self.day_state = SyntheticDayState() if day_state is None else day_state
        self.requests = []
        self.events = []
        self.evidence = []

    def guard_handshake(self, handoff, target):
        frames = [POST_FRAME, "synthetic-child-frame/synthetic-loader"]
        targets = [target.tab_id, target.frame_target_id]
        deadline = parse_utc(handoff.deadline_utc)
        self.handshake = {
            "status": "READY",
            "reason": None,
            "version": GUARD_VERSION,
            "deadline_sha256": deadline_digest(handoff),
            "deadline_ms": (deadline - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(milliseconds=1),
            "target": {
                "tab_id": target.tab_id,
                "document_id": target.document_id,
                "target_id": target.target_id,
            },
            "expected_frames": frames,
            "armed_frames": frames,
            "post_frame_id": POST_FRAME.partition("/")[0],
            "post_target_id": target.frame_target_id,
            "post_control_id": target.target_id,
            "expected_targets": targets,
            "armed_targets": targets,
            "admit_margin_ms": self.margin,
            "max_touch_points": 0,
            "touch_emulation": False,
        }
        return self.serialize_handshake()

    def serialize_handshake(self):
        return json.dumps(self.handshake)

    def record_evidence(self, intent_id, evidence):
        self.evidence.append((intent_id, evidence))

    def day_is_open(self, day):
        return day not in self.day_state.holds and day not in self.day_state.uncertain_days

    def hold_day_for_late(self, day, intent_id, evidence, deadline_monotonic):
        self.day_state.hold(day, intent_id, evidence)

    def dispatch(self, handoff, target, authorize, observe):
        self.requests.append((handoff, target))
        return self.emit(authorize, observe)

    def send(self, event, authorize, observe, name=None):
        def enqueue(check_enqueue):
            if self.before_enqueue:
                self.before_enqueue(event)
            fence = check_enqueue(self.target, self.approval, self.serialize_handshake())
            if fence is None:
                return False
            if self.before_commit:
                self.before_commit(event, observe)
            if not fence.claim_at_commit(self.clock()):
                return False
            self.events.append(event if name is None else name)
            observe(NativeEventEvidence(
                event, "ENQUEUED", self.clock.utc + TICK, self.clock.monotonic + TICK,
                self.target.frame_id, "synthetic-guard-log", fence.commit_id,
            ))
            return True

        return authorize(event, self.target, self.approval, self.serialize_handshake(), enqueue)

    def emit(self, authorize, observe):
        if self.before_press:
            self.before_press()
        if not self.send("press", authorize, observe):
            return NativeEventState.NO_PRESS
        if self.before_release:
            self.before_release()
        if not self.send("release", authorize, observe):
            return NativeEventState.PRESS_ONLY
        return NativeEventState.PAIR


def invoke(handoff, store, clock, transport, policy_margin=MARGIN_MS):
    transport.clock = clock
    return dispatch_once(
        handoff, target=TARGET, claim_intent=store, clock=clock, transport=transport,
        read_admit_margin_ms=lambda: policy_margin,
    )


@pytest.fixture
def shared_handshake(handoff):
    payload = (SHARED_HANDSHAKES / "valid.json").read_bytes()
    trusted = json.loads(payload)
    deadline = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=trusted["deadline_ms"])
    slot = deadline - timedelta(seconds=120)
    slot_utc = slot.strftime("%Y-%m-%dT%H:%M:%SZ")
    handoff = replace(
        handoff,
        slot_utc=slot_utc,
        deadline_utc=deadline.strftime("%Y-%m-%dT%H:%M:%SZ"),
        intent_id=derive_intent_id(handoff.account_binding_sha256, slot_utc),
    )
    expected_frame = next(
        frame for frame in trusted["expected_frames"]
        if frame.partition("/")[0] == trusted["post_frame_id"]
    )
    target = NativeTarget(
        **trusted["target"], frame_id=expected_frame, frame_target_id=trusted["post_target_id"]
    )
    margin = cutoff_guard.guard_admit_margin_ms()
    return payload, handoff, target, slot, margin


class SharedFixtureTransport(FakeTransport):
    def __init__(self, target, initial, refreshed=None, invalid_at_enqueue=None):
        super().__init__()
        self.target = target
        self.initial = initial
        self.refreshed = refreshed if refreshed is not None else initial
        self.invalid_at_enqueue = invalid_at_enqueue
        if invalid_at_enqueue is not None:
            self.before_enqueue = self.change_snapshot

    def change_snapshot(self, event):
        self.refreshed = self.invalid_at_enqueue

    def guard_handshake(self, handoff, target):
        return self.initial

    def serialize_handshake(self):
        return self.refreshed


def test_shared_wire_handshake_admits_complete_verified_census(shared_handshake, tmp_path):
    valid, handoff, target, slot, _ = shared_handshake
    transport = SharedFixtureTransport(target, valid)
    transport.clock = FakeClock(slot)
    result = dispatch_once(
        handoff, target=target, claim_intent=SyntheticIntentStore(tmp_path),
        clock=transport.clock, transport=transport,
    )
    assert result == "UNKNOWN"
    assert transport.events == ["press", "release"]


def test_shared_wire_target_is_bound_to_independent_live_control(shared_handshake, tmp_path):
    valid, handoff, target, slot, margin = shared_handshake
    different_control = replace(target, target_id="different-verified-control")
    transport = SharedFixtureTransport(different_control, valid)
    transport.clock = FakeClock(slot)
    result = dispatch_once(
        handoff, target=different_control, claim_intent=SyntheticIntentStore(tmp_path),
        clock=transport.clock, transport=transport, read_admit_margin_ms=lambda: margin,
    )
    assert result == 0
    assert transport.requests == []


@pytest.mark.parametrize("stage", ["admission", "refresh", "enqueue"])
@pytest.mark.parametrize(
    "path", sorted((SHARED_HANDSHAKES / "invalid").glob("*.json")), ids=lambda path: path.stem
)
def test_shared_invalid_wire_handshake_holds_each_gate(shared_handshake, tmp_path, path, stage):
    assert_refused_shared_snapshot(shared_handshake, tmp_path, path.read_bytes(), stage)


@pytest.mark.parametrize("stage", ["admission", "refresh", "enqueue"])
def test_shared_wire_refuses_conflicting_non_post_loaders(shared_handshake, tmp_path, stage):
    valid, *_ = shared_handshake
    conflict = json.loads(valid)
    for field in ("expected_frames", "armed_frames"):
        conflict[field].append("frame-1/conflicting-loader")
        conflict[field].sort()
    assert_refused_shared_snapshot(shared_handshake, tmp_path, json.dumps(conflict), stage)


def assert_refused_shared_snapshot(shared_handshake, tmp_path, invalid, stage):
    valid, handoff, target, slot, margin = shared_handshake
    transport = SharedFixtureTransport(
        target,
        invalid if stage == "admission" else valid,
        refreshed=invalid if stage == "refresh" else None,
        invalid_at_enqueue=invalid if stage == "enqueue" else None,
    )
    transport.clock = FakeClock(slot)
    result = dispatch_once(
        handoff, target=target, claim_intent=SyntheticIntentStore(tmp_path),
        clock=transport.clock, transport=transport, read_admit_margin_ms=lambda: margin,
    )
    assert type(result) is int and result == 0
    assert transport.events == []
    assert any(row.state == "HANDSHAKE_REFUSED" for _, row in transport.evidence)


@pytest.mark.parametrize(
    ("utc", "expected"),
    [
        pytest.param(SLOT - TICK, 0, id="before-open"),
        pytest.param(SLOT, "UNKNOWN", id="exact-open"),
        pytest.param(ADMIT_UNTIL - TICK, "UNKNOWN", id="before-admission-cutoff"),
        pytest.param(ADMIT_UNTIL, 0, id="exact-admission-cutoff"),
        pytest.param(CLOSE - TICK, 0, id="before-close"),
        pytest.param(CLOSE, 0, id="exact-close"),
        pytest.param(CLOSE + TICK, 0, id="after-close"),
    ],
)
def test_window_boundaries(handoff, tmp_path, utc, expected):
    transport = FakeTransport()
    result = invoke(handoff, SyntheticIntentStore(tmp_path), FakeClock(utc), transport)
    assert type(result) is type(expected)
    assert result == expected
    if expected == 0:
        assert transport.requests == []
        assert transport.events == []
    else:
        assert transport.requests == [(handoff, TARGET)]
        assert transport.events == ["press", "release"]


def test_wait_crosses_expiry_after_intent(handoff, tmp_path):
    clock = FakeClock(ADMIT_UNTIL - TICK)
    store = SyntheticIntentStore(tmp_path)
    transport = FakeTransport()

    def delayed_claim(handoff, target):
        claimed = store(handoff, target)
        clock.advance_to(CLOSE)
        return claimed

    assert invoke(handoff, delayed_claim, clock, transport) == 0
    assert transport.requests == []
    assert transport.events == []


def test_receiving_queue_crosses_expiry(handoff, tmp_path):
    clock = FakeClock(ADMIT_UNTIL - TICK)
    transport = FakeTransport(before_press=lambda: clock.advance_to(CLOSE))
    assert invoke(handoff, SyntheticIntentStore(tmp_path), clock, transport) == 0
    assert transport.requests == [(handoff, TARGET)]
    assert transport.events == []


def test_release_at_expiry_after_press(handoff, tmp_path):
    clock = FakeClock(ADMIT_UNTIL - TICK)
    transport = FakeTransport(before_release=lambda: clock.advance_to(CLOSE))
    assert invoke(handoff, SyntheticIntentStore(tmp_path), clock, transport) == "UNKNOWN"
    assert transport.events == ["press"]


@pytest.mark.parametrize("event", ["press", "release"])
def test_pause_between_authorization_and_actual_enqueue(handoff, tmp_path, event):
    clock = FakeClock(ADMIT_UNTIL - TICK)

    def pause(edge):
        if edge == event:
            clock.advance_to(ADMIT_UNTIL)

    transport = FakeTransport(before_enqueue=pause)
    outcome = invoke(handoff, SyntheticIntentStore(tmp_path), clock, transport)
    assert outcome == (0 if event == "press" else "UNKNOWN")
    assert transport.events == ([] if event == "press" else ["press"])
    receipts = [item for _, item in transport.evidence if item.event == event]
    assert [item.state for item in receipts] == [
        "ENQUEUE_PENDING", "ADMISSION_CUTOFF", "QUEUE_REFUSED",
    ]
    assert receipts[1].utc == ADMIT_UNTIL


def test_queue_enforces_absolute_boundary_even_after_enqueue_check(handoff, tmp_path):
    clock = FakeClock(ADMIT_UNTIL - TICK)

    class PausingQueue(FakeTransport):
        def dispatch(self, handoff, target, authorize, observe):
            def enqueue(check_enqueue):
                fence = check_enqueue(target, self.approval, self.serialize_handshake())
                assert fence is not None
                clock.advance_to(ADMIT_UNTIL)
                if not fence.claim_at_commit(clock()):
                    return False
                self.events.append("press")
                return True

            assert not authorize("press", target, self.approval, self.serialize_handshake(), enqueue)
            return NativeEventState.NO_PRESS

    transport = PausingQueue()
    assert invoke(handoff, SyntheticIntentStore(tmp_path), clock, transport) == "UNKNOWN"
    assert transport.events == []


@pytest.mark.parametrize("event", ["press", "release"])
def test_fresh_utc_lead_tightens_enqueue_fence_after_check(handoff, tmp_path, event):
    clock = FakeClock(ADMIT_UNTIL - timedelta(milliseconds=501))

    class DelayedQueue(FakeTransport):
        def send(self, edge, authorize, observe, name=None):
            if edge != event:
                return super().send(edge, authorize, observe, name)

            def enqueue(check_enqueue):
                clock.utc += timedelta(milliseconds=500)
                fence = check_enqueue(self.target, self.approval, self.serialize_handshake())
                assert fence is not None
                assert fence.not_after == clock.monotonic + timedelta(milliseconds=1)
                clock.advance_to(clock.utc + timedelta(milliseconds=150))
                if not fence.claim_at_commit(clock()):
                    return False
                self.events.append(edge)
                return True

            return authorize(edge, self.target, self.approval, self.serialize_handshake(), enqueue)

    transport = DelayedQueue()
    assert invoke(handoff, SyntheticIntentStore(tmp_path), clock, transport) == "UNKNOWN"
    assert transport.events == ([] if event == "press" else ["press"])


@pytest.mark.parametrize("edge", ["press", "release"])
@pytest.mark.parametrize("fault", ["late", "evidence-write", "clock-epoch", "clock-step"])
def test_queue_commit_rechecks_authority_after_preparation(handoff, tmp_path, monkeypatch, edge, fault):
    clock = FakeClock()
    # This test changes the queue clock. Hold deadline behavior has its own tests.
    monkeypatch.setattr(native_submit, "monotonic", lambda: 0.0)

    class PausedCommit(FakeTransport):
        def record_evidence(self, intent_id, evidence):
            if fault == "evidence-write" and evidence.state == "POST_HANDLER":
                raise OSError("synthetic lost receipt")
            super().record_evidence(intent_id, evidence)

    def at_commit(event, observe):
        if event != edge:
            return
        if fault == "clock-epoch":
            clock.epoch = "resynchronized"
            return
        if fault == "clock-step":
            clock.utc -= TICK
            return
        state = "LATE_POSSIBLE" if fault == "late" else "POST_HANDLER"
        evidence = NativeEventEvidence(
            event, state, clock.utc, clock.monotonic, POST_FRAME, "synthetic-guard-log",
        )
        if fault == "evidence-write":
            with pytest.raises(ValueError, match="native event evidence readback uncertain"):
                observe(evidence)
        else:
            observe(evidence)

    transport = PausedCommit()
    transport.before_commit = at_commit
    transport.clock = clock
    outcome = dispatch_attempt(
        handoff, target=TARGET, claim_intent=SyntheticIntentStore(tmp_path),
        clock=clock, transport=transport, read_admit_margin_ms=lambda: MARGIN_MS,
    )
    assert outcome.state == "UNKNOWN"
    assert transport.events == ([] if edge == "press" else ["press"])
    assert outcome.events[-1].state == "QUEUE_REFUSED"
    assert outcome.hold_day is (fault == "late" or edge == "release")
    if fault in {"clock-epoch", "clock-step"}:
        assert outcome.events[-2].state == "CLOCK_REFUSED"


@pytest.mark.parametrize("event", ["press", "release"])
@pytest.mark.parametrize("binding", ["tab", "document", "target", "authority"])
def test_live_binding_must_match_for_each_event(handoff, tmp_path, event, binding):
    transport = FakeTransport()

    def change_binding():
        if binding == "authority":
            transport.approval = "2" * 64
        else:
            transport.target = replace(TARGET, **{f"{binding}_id": "changed"})

    if event == "press":
        transport.before_press = change_binding
    else:
        transport.before_release = change_binding
    result = invoke(handoff, SyntheticIntentStore(tmp_path), FakeClock(), transport)
    assert result == (0 if event == "press" else "UNKNOWN")
    assert transport.events == ([] if event == "press" else ["press"])


@pytest.mark.parametrize("event", ["press", "release"])
@pytest.mark.parametrize("change", ["epoch", "backward", "monotonic-reset", "elapsed", "drift"])
def test_clock_discontinuity_closes_dispatch(handoff, tmp_path, event, change):
    clock = FakeClock(SLOT + TICK)

    def change_clock():
        if change == "epoch":
            clock.utc += TICK
            clock.epoch = "resynchronized"
        elif change == "backward":
            clock.utc -= TICK
        elif change == "monotonic-reset":
            clock.monotonic = timedelta(0)
        elif change == "drift":
            clock.utc += timedelta(seconds=1) + TICK
        else:
            clock.monotonic += CLOSE - SLOT

    transport = FakeTransport(**{f"before_{event}": change_clock})
    result = invoke(handoff, SyntheticIntentStore(tmp_path), clock, transport)
    assert result == (0 if event == "press" else "UNKNOWN")
    assert transport.events == ([] if event == "press" else ["press"])


def test_one_second_clock_drift_can_continue_in_window(handoff, tmp_path):
    clock = FakeClock()

    def drift():
        clock.utc += timedelta(seconds=1)

    transport = FakeTransport(before_press=drift)
    assert invoke(handoff, SyntheticIntentStore(tmp_path), clock, transport) == "UNKNOWN"
    assert transport.events == ["press", "release"]


@pytest.mark.parametrize("problem", ["missing", "unreadable", "version", "digest", "frame"])
def test_guard_handshake_required_before_dispatch(handoff, tmp_path, problem):
    class UnarmedTransport(FakeTransport):
        def guard_handshake(self, handoff, target):
            super().guard_handshake(handoff, target)
            if problem == "missing":
                return None
            if problem == "unreadable":
                raise ConnectionError("synthetic guard readback loss")
            changes = {
                "version": {"version": GUARD_VERSION + 1},
                "digest": {"deadline_sha256": "0" * 64},
                "frame": {"armed_frames": [POST_FRAME]},
            }
            self.handshake.update(changes[problem])
            return self.serialize_handshake()

    transport = UnarmedTransport()
    result = invoke(handoff, SyntheticIntentStore(tmp_path), FakeClock(), transport)
    assert type(result) is int and result == 0
    assert transport.requests == []
    assert transport.events == []


@pytest.mark.parametrize(("margin", "permits"), [(0, False), (1, True), (30_000, True), (30_001, False)])
def test_reviewed_policy_margin_has_inclusive_bounds(handoff, tmp_path, monkeypatch, margin, permits):
    config = tmp_path / "cutoff_policy.json"
    config.write_text(
        json.dumps({"schema_version": GUARD_VERSION, "admit_margin_ms": margin}), encoding="utf-8"
    )
    monkeypatch.setattr(cutoff_guard, "files", lambda package: tmp_path)
    transport = FakeTransport()
    transport.margin = margin
    transport.clock = FakeClock()
    result = dispatch_once(
        handoff, target=TARGET, claim_intent=SyntheticIntentStore(tmp_path),
        clock=transport.clock, transport=transport,
    )
    assert result == ("UNKNOWN" if permits else 0)
    assert transport.events == (["press", "release"] if permits else [])


@pytest.mark.parametrize("payload", [
    None,
    '{"schema_version":true,"admit_margin_ms":100}',
    '{"schema_version":1,"admit_margin_ms":true}',
    '{"schema_version":1,"admit_margin_ms":100.0}',
    '{"schema_version":2,"admit_margin_ms":100}',
    '{"schema_version":1,"admit_margin_ms":100,"page_override":99}',
])
def test_missing_or_malformed_reviewed_policy_holds(handoff, tmp_path, monkeypatch, payload):
    config = tmp_path / "cutoff_policy.json"
    if payload is not None:
        config.write_text(payload, encoding="utf-8")
    monkeypatch.setattr(cutoff_guard, "files", lambda package: tmp_path)
    transport = FakeTransport()
    transport.clock = FakeClock()
    result = dispatch_once(
        handoff, target=TARGET, claim_intent=SyntheticIntentStore(tmp_path),
        clock=transport.clock, transport=transport,
    )
    assert result == 0
    assert transport.requests == []
    assert transport.evidence[-1][1].state == "POLICY_REFUSED"


@pytest.mark.parametrize("reported", [1, MARGIN_MS + 1, 30_000, 30_001])
def test_handshake_cannot_override_independent_policy_margin(handoff, tmp_path, reported):
    transport = FakeTransport()
    transport.margin = reported
    assert invoke(handoff, SyntheticIntentStore(tmp_path), FakeClock(), transport) == 0
    assert transport.requests == []
    assert transport.evidence[-1][1].state == "HANDSHAKE_REFUSED"


@pytest.mark.parametrize("event", ["press", "release"])
@pytest.mark.parametrize(
    "change",
    [
        pytest.param(None, id="missing"),
        pytest.param({"version": True}, id="bool-version"),
        pytest.param({"version": 1.0}, id="float-version"),
        pytest.param({"deadline_sha256": "0" * 64}, id="deadline-digest"),
        pytest.param({"target": {"document_id": TARGET.document_id}}, id="target-shape"),
        pytest.param({
            "target": {
                "tab_id": "foreign",
                "document_id": TARGET.document_id,
                "target_id": TARGET.target_id,
            },
        }, id="target-mismatch"),
        pytest.param({"expected_frames": {"frame": POST_FRAME}}, id="expected-frames-type"),
        pytest.param({"expected_frames": []}, id="expected-frames-empty"),
        pytest.param({"armed_frames": {"frame": POST_FRAME}}, id="armed-frames-type"),
        pytest.param({"armed_frames": [POST_FRAME]}, id="unarmed-frame"),
        pytest.param({"expected_frames": [POST_FRAME, POST_FRAME]}, id="duplicate-frame"),
        pytest.param({"post_frame_id": None}, id="post-frame-type"),
        pytest.param({"post_frame_id": "unobserved/frame"}, id="post-frame-unobserved"),
        pytest.param(
            {"post_frame_id": "synthetic-child-frame"}, id="armed-sibling-as-post"
        ),
        pytest.param({"post_target_id": TARGET.tab_id}, id="different-post-target"),
        pytest.param({"expected_targets": {}}, id="expected-targets-type"),
        pytest.param({"armed_targets": [TARGET.tab_id]}, id="incomplete-target-census"),
        pytest.param({"post_control_id": "other-control"}, id="post-control"),
        pytest.param({"status": "HOLD"}, id="collector-hold"),
        pytest.param({"deadline_ms": 0}, id="false-deadline-ms"),
        pytest.param({"extra": 1}, id="unexpected-top-level-field"),
        pytest.param({"admit_margin_ms": float(MARGIN_MS)}, id="margin-type"),
        pytest.param({"admit_margin_ms": 0}, id="margin-zero"),
        pytest.param({"admit_margin_ms": MARGIN_MS - 1}, id="margin-changed"),
        pytest.param({"max_touch_points": False}, id="touch-points-type"),
        pytest.param({"max_touch_points": 1}, id="touch-capable"),
        pytest.param({"touch_emulation": 0}, id="touch-emulation-type"),
        pytest.param({"touch_emulation": True}, id="touch-emulated"),
    ],
)
def test_malformed_refreshed_handshake_is_refused(handoff, tmp_path, event, change):
    transport = FakeTransport()

    def refresh():
        transport.handshake = None if change is None else (transport.handshake | change)

    if event == "press":
        transport.before_press = refresh
    else:
        transport.before_release = refresh
    result = invoke(handoff, SyntheticIntentStore(tmp_path), FakeClock(), transport)
    assert result == (0 if event == "press" else "UNKNOWN")
    assert transport.events == ([] if event == "press" else ["press"])
    assert transport.evidence[-1][1].state == "HANDSHAKE_REFUSED"


@pytest.mark.parametrize("field", ["version", "touch_emulation", "post_frame_id"])
def test_missing_refreshed_wire_field_refuses_press(handoff, tmp_path, field):
    transport = FakeTransport()
    transport.before_press = lambda: transport.handshake.pop(field)
    assert invoke(handoff, SyntheticIntentStore(tmp_path), FakeClock(), transport) == 0
    assert transport.events == []


@pytest.mark.parametrize("event", ["press", "release"])
def test_frame_navigation_invalidates_guard_readback(handoff, tmp_path, event):
    transport = FakeTransport()

    def navigate():
        frames = [POST_FRAME, "synthetic-child-frame/synthetic-new-loader"]
        transport.handshake.update(expected_frames=frames, armed_frames=frames)

    if event == "press":
        transport.before_press = navigate
    else:
        transport.before_release = navigate
    result = invoke(handoff, SyntheticIntentStore(tmp_path), FakeClock(), transport)
    assert result == (0 if event == "press" else "UNKNOWN")
    assert transport.events == ([] if event == "press" else ["press"])


@pytest.mark.parametrize("event", ["press", "release"])
def test_post_navigation_during_pending_journal_write_refuses_enqueue(handoff, tmp_path, event):
    class NavigatingTransport(FakeTransport):
        def record_evidence(self, intent_id, evidence):
            super().record_evidence(intent_id, evidence)
            if evidence.event == event and evidence.state == "ENQUEUE_PENDING":
                self.target = replace(self.target, frame_id="synthetic-frame/new-loader")

    transport = NavigatingTransport()
    result = invoke(handoff, SyntheticIntentStore(tmp_path), FakeClock(), transport)
    assert result == (0 if event == "press" else "UNKNOWN")
    assert transport.events == ([] if event == "press" else ["press"])
    assert any(row.state == "BINDING_REFUSED" for _, row in transport.evidence)


@pytest.mark.parametrize("key", ["Enter", "Space"])
def test_keyboard_activation_release_at_cutoff_is_suppressed(handoff, tmp_path, key):
    clock = FakeClock(ADMIT_UNTIL - TICK)

    class KeyboardTransport(FakeTransport):
        def dispatch(self, handoff, target, authorize, observe):
            for native_event, edge in (("keydown", "press"), ("keyup", "release")):
                if not self.send(edge, authorize, observe, (key, native_event)):
                    return NativeEventState.PRESS_ONLY
                clock.advance_to(CLOSE)
            return NativeEventState.PAIR

    transport = KeyboardTransport()
    assert invoke(handoff, SyntheticIntentStore(tmp_path), clock, transport) == "UNKNOWN"
    assert transport.events == [(key, "keydown")]


def test_guard_reported_near_cutoff_is_unknown(handoff, tmp_path):
    class NearCutoffTransport(FakeTransport):
        def dispatch(self, handoff, target, authorize, observe):
            observe(NativeEventEvidence(
                "release", "NEAR_CUTOFF", ADMIT_UNTIL, self.clock.monotonic,
                POST_FRAME, "synthetic-guard-log",
            ))
            return NativeEventState.NEAR_CUTOFF

    transport = NearCutoffTransport()
    store = SyntheticIntentStore(tmp_path)
    assert invoke(handoff, store, FakeClock(), transport) == "UNKNOWN"
    assert invoke(handoff, store, FakeClock(), FakeTransport()) == "UNKNOWN"
    assert transport.evidence[-1][1].state == "NEAR_CUTOFF"
    assert transport.evidence[-1][1].guard_log_ref == "synthetic-guard-log"


@pytest.mark.parametrize("late_source", ["POST_HANDLER", "NETWORK_SUBMIT", "STUDIO_OBSERVED"])
def test_busy_capture_listener_margin_and_late_day_hold(handoff, tmp_path, late_source):
    day_state = SyntheticDayState()
    store = SyntheticIntentStore(tmp_path)

    class BusyCapture(FakeTransport):
        def dispatch(self, handoff, target, authorize, observe):
            result = super().dispatch(handoff, target, authorize, observe)
            if result is not NativeEventState.PAIR:
                return result
            # The browser companion tests propagation and submit on a real renderer.
            # Here the host receives the resulting observations at the sealed boundary.
            if late_source != "POST_HANDLER":
                self.report("POST_HANDLER", observe)
            self.clock.advance_to(CLOSE)
            self.report(late_source, observe)
            return result

        def report(self, state, observe):
            observe(NativeEventEvidence(
                "release", state, self.clock.utc, self.clock.monotonic,
                POST_FRAME, "synthetic-capture-log",
            ))

    earlier = replace(
        handoff,
        slot_utc="2031-01-01T11:00:00Z",
        deadline_utc="2031-01-01T11:02:00Z",
        intent_id=derive_intent_id(handoff.account_binding_sha256, "2031-01-01T11:00:00Z"),
    )
    refused = BusyCapture(day_state=day_state)
    assert invoke(earlier, store, FakeClock(ADMIT_UNTIL - timedelta(hours=1)), refused) == 0
    assert refused.requests == []
    assert refused.events == []
    assert day_state.holds == {}

    next_slot = replace(
        handoff,
        slot_utc="2031-01-01T13:00:00Z",
        deadline_utc="2031-01-01T13:02:00Z",
        intent_id=derive_intent_id(handoff.account_binding_sha256, "2031-01-01T13:00:00Z"),
    )
    clock = FakeClock(ADMIT_UNTIL - TICK)
    admitted = BusyCapture(day_state=day_state)
    admitted.clock = clock
    outcome = dispatch_attempt(
        handoff, target=TARGET, claim_intent=store, clock=clock, transport=admitted,
        read_admit_margin_ms=lambda: MARGIN_MS,
    )
    assert (outcome.state, outcome.reason, outcome.replay) == ("UNKNOWN", "LATE_POSSIBLE", False)
    assert outcome.hold_day is True and outcome.notify_master is True
    assert admitted.events == ["press", "release"]
    intent_id, late = day_state.holds[SLOT.date()]
    assert intent_id == handoff.intent_id
    assert late.state == "LATE_POSSIBLE" and late.utc == CLOSE
    assert day_state.notifications == [(SLOT.date(), handoff.intent_id, "LATE_POSSIBLE")]
    assert any(row.state == late_source and row.utc == CLOSE for _, row in admitted.evidence)
    assert late in outcome.events

    restarted = BusyCapture(day_state=day_state)
    assert invoke(handoff, store, clock, restarted) == "UNKNOWN"
    assert invoke(next_slot, store, FakeClock(SLOT + timedelta(hours=1)), restarted) == 0
    assert restarted.requests == []
    assert restarted.events == []
    assert len(day_state.notifications) == 1


@pytest.mark.parametrize("late_event", ["NETWORK_SUBMIT", "STUDIO_OBSERVED"])
@pytest.mark.parametrize("persisted_before_failure", [False, True])
def test_late_day_hold_readback_loss_keeps_disposition(
    handoff, tmp_path, late_event, persisted_before_failure
):
    day_state = SyntheticDayState()

    class LostHoldReceipt(FakeTransport):
        def hold_day_for_late(self, day, intent_id, evidence, deadline_monotonic):
            self.day_state.uncertain_days.add(day)
            if persisted_before_failure:
                super().hold_day_for_late(day, intent_id, evidence, deadline_monotonic)
            raise ConnectionError("synthetic day HOLD acknowledgement loss")

        def dispatch(self, handoff, target, authorize, observe):
            assert super().dispatch(handoff, target, authorize, observe) is NativeEventState.PAIR
            self.clock.advance_to(CLOSE)
            observe(NativeEventEvidence(
                "release", late_event, self.clock.utc, self.clock.monotonic,
                POST_FRAME, "synthetic-network-log",
            ))
            return NativeEventState.PAIR

    transport = LostHoldReceipt(day_state=day_state)
    transport.clock = FakeClock()
    result = dispatch_attempt(
        handoff, target=TARGET, claim_intent=SyntheticIntentStore(tmp_path),
        clock=transport.clock, transport=transport, read_admit_margin_ms=lambda: MARGIN_MS,
    )
    assert {field.name for field in fields(result)} == {
        "state", "reason", "replay", "hold_day", "notify_master", "events",
    }
    assert result.state == "UNKNOWN"
    assert result.reason == "DAY_HOLD_UNRESOLVED"
    assert result.replay is False
    assert result.hold_day is False
    assert result.notify_master is False
    assert {receipt.state for receipt in result.events} >= {"LATE_POSSIBLE", late_event}
    restarted = FakeTransport(day_state=day_state)
    assert not restarted.day_is_open(SLOT.date())
    assert (SLOT.date() in day_state.holds) is persisted_before_failure
    expected_notices = [(SLOT.date(), handoff.intent_id, "LATE_POSSIBLE")] if persisted_before_failure else []
    assert day_state.notifications == expected_notices
    assert any(row.state == "LATE_POSSIBLE" for _, row in transport.evidence)


@pytest.mark.parametrize("emit_first", [False, True])
def test_lost_acknowledgement_is_unknown(handoff, tmp_path, emit_first):
    clock = FakeClock()

    class DisconnectingTransport(FakeTransport):
        def dispatch(self, handoff, target, authorize, observe):
            if emit_first:
                super().dispatch(handoff, target, authorize, observe)
            raise ConnectionError("synthetic acknowledgement loss")

    transport = DisconnectingTransport()
    assert invoke(handoff, SyntheticIntentStore(tmp_path), clock, transport) == "UNKNOWN"
    assert transport.events == (["press", "release"] if emit_first else [])


def test_per_event_evidence_survives_lost_acknowledgement(handoff, tmp_path):
    clock = FakeClock()
    journal = tmp_path / "synthetic-dispatch-journal"

    class DisconnectingTransport(FakeTransport):
        def record_evidence(self, intent_id, evidence):
            line = (json.dumps({
                    "intent_id": intent_id, "event": evidence.event, "state": evidence.state,
                    "utc": evidence.utc.isoformat(), "monotonic": evidence.monotonic.total_seconds(),
                    "frame_id": evidence.frame_id, "guard_log_ref": evidence.guard_log_ref,
                    "commit_id": evidence.commit_id,
            }) + "\n").encode("utf-8")
            with journal.open("ab") as stream:
                offset = stream.tell()
                assert stream.write(line) == len(line)
                stream.flush()
                os.fsync(stream.fileno())
            directory = os.open(journal.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            with journal.open("rb") as stream:
                stream.seek(offset)
                assert stream.read(len(line)) == line
            super().record_evidence(intent_id, evidence)

        def dispatch(self, handoff, target, authorize, observe):
            super().dispatch(handoff, target, authorize, observe)
            assert [row.event for _, row in self.evidence if row.state == "ENQUEUED"] == [
                "press", "release",
            ]
            raise ConnectionError("synthetic acknowledgement loss")

    assert (
        invoke(handoff, SyntheticIntentStore(tmp_path), clock, DisconnectingTransport())
        == "UNKNOWN"
    )
    reopened = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
    assert {row["intent_id"] for row in reopened} == {handoff.intent_id}
    assert [(row["event"], row["state"]) for row in reopened] == [
        ("press", "ENQUEUE_PENDING"), ("press", "ENQUEUED"),
        ("release", "ENQUEUE_PENDING"), ("release", "ENQUEUED"),
        ("release", "DISPATCH_UNCERTAIN"),
    ]
    receipts = [row for row in reopened if row["state"] == "ENQUEUED"]
    assert len({row["commit_id"] for row in receipts}) == 2
    for row in receipts:
        assert row["utc"] == (SLOT + TICK).isoformat()
        assert row["monotonic"] == (clock.monotonic + TICK).total_seconds()
        assert row["frame_id"] == POST_FRAME
        assert row["guard_log_ref"] == "synthetic-guard-log"
        assert len(row["commit_id"]) == 32
    restarted = FakeTransport()
    assert invoke(handoff, SyntheticIntentStore(tmp_path), clock, restarted) == "UNKNOWN"
    assert restarted.requests == []


def test_uncertain_evidence_readback_prevents_enqueue(handoff, tmp_path):
    class UnavailableJournal(FakeTransport):
        def record_evidence(self, intent_id, evidence):
            raise OSError("synthetic journal readback loss")

    transport = UnavailableJournal()
    assert invoke(handoff, SyntheticIntentStore(tmp_path), FakeClock(), transport) == "UNKNOWN"
    assert transport.events == []


def test_lost_press_evidence_readback_closes_release_even_if_adapter_continues(handoff, tmp_path):
    class MissingPressReceipt(FakeTransport):
        def record_evidence(self, intent_id, evidence):
            if evidence.event == "press" and evidence.state == "ENQUEUED":
                raise OSError("synthetic press receipt loss")
            super().record_evidence(intent_id, evidence)

        def dispatch(self, handoff, target, authorize, observe):
            with pytest.raises(ValueError, match="native event evidence readback uncertain"):
                self.send("press", authorize, observe)
            assert not self.send("release", authorize, observe)
            return NativeEventState.PRESS_ONLY

    transport = MissingPressReceipt()
    assert invoke(handoff, SyntheticIntentStore(tmp_path), FakeClock(), transport) == "UNKNOWN"
    assert transport.events == ["press"]


def test_concurrent_press_receipt_readback_must_finish_before_release(handoff, tmp_path):
    write_started = Event()
    fail_write = Event()

    class DelayedPressReceipt(FakeTransport):
        def record_evidence(self, intent_id, evidence):
            if evidence.event == "press" and evidence.state == "ENQUEUED":
                write_started.set()
                assert fail_write.wait(timeout=2)
                raise OSError("synthetic concurrent press readback loss")
            super().record_evidence(intent_id, evidence)

        def dispatch(self, handoff, target, authorize, observe):
            with ThreadPoolExecutor(max_workers=1) as executor:
                receipts = []

                def async_observe(observation):
                    receipts.append(executor.submit(observe, observation))

                try:
                    assert self.send("press", authorize, async_observe)
                    assert write_started.wait(timeout=2)
                    assert not self.send("release", authorize, observe)
                finally:
                    fail_write.set()
                with pytest.raises(ValueError, match="native event evidence readback uncertain"):
                    receipts[0].result(timeout=2)
            return NativeEventState.PRESS_ONLY

    transport = DelayedPressReceipt()
    assert invoke(handoff, SyntheticIntentStore(tmp_path), FakeClock(), transport) == "UNKNOWN"
    assert transport.events == ["press"]
    assert any(row.state == "PRESS_RECEIPT_UNVERIFIED" for _, row in transport.evidence)


@pytest.mark.parametrize("stale_field", ["utc", "monotonic", "commit_id"])
def test_stale_press_readback_cannot_authorize_release(handoff, tmp_path, stale_field):
    class StaleReceiptTransport(FakeTransport):
        def dispatch(self, handoff, target, authorize, observe):
            def stale_receipt(evidence):
                stale = {
                    "utc": self.clock.utc - TICK,
                    "monotonic": self.clock.monotonic - TICK,
                    "commit_id": "0" * 32,
                }
                try:
                    observe(replace(evidence, **{stale_field: stale[stale_field]}))
                except ValueError:
                    pass

            self.send("press", authorize, stale_receipt)
            self.send("release", authorize, observe)
            return NativeEventState.PRESS_ONLY

    transport = StaleReceiptTransport()
    transport.clock = FakeClock(SLOT + TICK)
    outcome = dispatch_attempt(
        handoff, target=TARGET, claim_intent=SyntheticIntentStore(tmp_path),
        clock=transport.clock, transport=transport, read_admit_margin_ms=lambda: MARGIN_MS,
    )

    assert outcome.state == "UNKNOWN" and outcome.reason == "RECEIPT_UNCERTAIN"
    assert transport.events == ["press"]
    assert outcome.hold_day is True and outcome.notify_master is True


def test_disconnect_drains_active_release_and_late_studio_observation(
    handoff, tmp_path, monkeypatch
):
    studio_started = Event()
    finish_studio = Event()
    finish_release = Event()
    acknowledgement_lost = Event()
    draining_observations = Event()

    class PausedStudioClock(tzinfo):
        def utcoffset(self, dt):
            studio_started.set()
            assert finish_studio.wait(timeout=2)
            return timedelta(0)

    class ObservedCondition(Condition):
        def wait_for(self, predicate, timeout=None):
            draining_observations.set()
            return super().wait_for(predicate, timeout)

    monkeypatch.setattr(native_submit, "Condition", ObservedCondition)

    with ThreadPoolExecutor(max_workers=3) as executor:
        class FailedStudioHoldReadback(FakeTransport):
            def hold_day_for_late(self, day, intent_id, evidence, deadline_monotonic):
                raise OSError("synthetic late day hold readback loss")

            def dispatch(self, handoff, target, authorize, observe):
                assert self.send("press", authorize, observe)

                def enqueue_release(check_enqueue):
                    fence = check_enqueue(target, self.approval, self.serialize_handshake())
                    assert fence is not None and fence.claim_at_commit(self.clock())
                    self.events.append("release")
                    observe(NativeEventEvidence(
                        "release", "ENQUEUED", self.clock.utc + TICK, self.clock.monotonic + TICK,
                        POST_FRAME, "synthetic-guard-log", fence.commit_id,
                    ))
                    self.clock.advance_to(CLOSE)
                    self.studio = executor.submit(observe, NativeEventEvidence(
                        "release", "STUDIO_OBSERVED", CLOSE.replace(tzinfo=PausedStudioClock()),
                        self.clock.monotonic, POST_FRAME, "synthetic-studio-log",
                    ))
                    assert finish_release.wait(timeout=2)
                    return True

                self.release = executor.submit(
                    authorize, "release", target, self.approval, self.serialize_handshake(),
                    enqueue_release,
                )
                assert studio_started.wait(timeout=2)
                acknowledgement_lost.set()
                raise ConnectionError("synthetic dispatch acknowledgement loss")

        transport = FailedStudioHoldReadback()
        transport.clock = FakeClock()
        attempt = executor.submit(
            dispatch_attempt, handoff, target=TARGET, claim_intent=SyntheticIntentStore(tmp_path),
            clock=transport.clock, transport=transport, read_admit_margin_ms=lambda: MARGIN_MS,
        )
        try:
            assert acknowledgement_lost.wait(timeout=2)
            finish_release.set()
            assert draining_observations.wait(timeout=2)
            assert not attempt.done()
        finally:
            finish_release.set()
            finish_studio.set()
        result = attempt.result(timeout=2)
        assert transport.release.result(timeout=2)
        transport.studio.result(timeout=2)

    assert result.state == "UNKNOWN" and result.reason == "DAY_HOLD_UNRESOLVED"
    assert result.hold_day is False and result.notify_master is False and result.replay is False
    assert [row.state for row in result.events][-3:] == [
        "STUDIO_OBSERVED", "LATE_POSSIBLE", "DISPATCH_UNCERTAIN",
    ]


def test_disconnect_revokes_deferred_release_before_uncertainty_journal(handoff, tmp_path):
    class ReleaseDuringUncertainJournal(FakeTransport):
        def dispatch(self, handoff, target, authorize, observe):
            assert self.send("press", authorize, observe)
            self.authorize = authorize
            self.observe = observe
            raise ConnectionError("synthetic dispatch acknowledgement loss")

        def record_evidence(self, intent_id, evidence):
            if evidence.state == "DISPATCH_UNCERTAIN":
                self.deferred_release_accepted = self.send("release", self.authorize, self.observe)
            super().record_evidence(intent_id, evidence)

    transport = ReleaseDuringUncertainJournal()
    assert invoke(handoff, SyntheticIntentStore(tmp_path), FakeClock(), transport) == "UNKNOWN"
    assert transport.deferred_release_accepted is False
    assert transport.events == ["press"]


@pytest.mark.parametrize("port", ["enqueue", "evidence", "late-hold", "failure-journal"])
def test_disconnect_returns_while_a_shutdown_port_is_stalled(handoff, tmp_path, monkeypatch, port):
    monkeypatch.setattr(native_submit, "_SHUTDOWN_TIMEOUT_SECONDS", 0.1, raising=False)
    monkeypatch.setattr(native_submit, "_HOLD_TIMEOUT_SECONDS", 0.1, raising=False)
    port_entered = Event()
    port_resume = Event()
    clock = FakeClock()

    def stall():
        port_entered.set()
        assert port_resume.wait(timeout=5)

    with ThreadPoolExecutor(max_workers=2) as executor:
        class StalledTransport(FakeTransport):
            pending = None

            def record_evidence(self, intent_id, evidence):
                if (port, evidence.state) in {
                    ("evidence", "POST_HANDLER"), ("failure-journal", "DISPATCH_UNCERTAIN"),
                }:
                    stall()
                super().record_evidence(intent_id, evidence)

            def hold_day_for_late(self, day, intent_id, evidence, deadline_monotonic):
                if port == "late-hold":
                    stall()
                super().hold_day_for_late(day, intent_id, evidence, deadline_monotonic)

            def dispatch(self, handoff, target, authorize, observe):
                if port == "enqueue":
                    self.before_commit = lambda event, observe: stall()
                    self.pending = executor.submit(self.send, "press", authorize, observe)
                elif port in {"evidence", "late-hold"}:
                    state = "LATE_POSSIBLE" if port == "late-hold" else "POST_HANDLER"
                    self.pending = executor.submit(observe, NativeEventEvidence(
                        "press", state, clock.utc, clock.monotonic, POST_FRAME, "synthetic-guard-log",
                    ))
                if self.pending is not None:
                    assert port_entered.wait(timeout=2)
                raise ConnectionError("synthetic dispatch acknowledgement loss")

        transport = StalledTransport()
        transport.clock = clock
        attempt = executor.submit(
            dispatch_attempt, handoff, target=TARGET, claim_intent=SyntheticIntentStore(tmp_path),
            clock=clock, transport=transport, read_admit_margin_ms=lambda: MARGIN_MS,
        )
        try:
            assert port_entered.wait(timeout=2)
            result = attempt.result(timeout=2)
            assert result.state == "UNKNOWN" and result.replay is False
            assert result.reason == (
                "DAY_HOLD_UNRESOLVED" if port == "late-hold" else "DISPATCH_DRAIN_TIMEOUT"
            )
            assert result.hold_day is (port == "evidence")
            assert result.notify_master is result.hold_day
        finally:
            port_resume.set()
        if transport.pending is not None:
            transport.pending.result(timeout=2)
    assert transport.events == []


@pytest.mark.parametrize("edge", ["press", "release"])
def test_committed_edge_timeout_holds_day_before_delayed_observation(handoff, tmp_path, monkeypatch, edge):
    monkeypatch.setattr(native_submit, "_SHUTDOWN_TIMEOUT_SECONDS", 0.1)
    committed = Event()
    resume = Event()
    clock = FakeClock(CLOSE - timedelta(seconds=1))

    with ThreadPoolExecutor(max_workers=1) as executor:
        class StalledCommittedTransport(FakeTransport):
            def dispatch(self, handoff, target, authorize, observe):
                if edge == "release":
                    assert self.send("press", authorize, observe)

                def enqueue(check_enqueue):
                    fence = check_enqueue(target, self.approval, self.serialize_handshake())
                    assert fence is not None and fence.claim_at_commit(clock())
                    self.events.append(edge)
                    committed.set()
                    assert resume.wait(timeout=3)
                    clock.advance_to(CLOSE)
                    observe(NativeEventEvidence(
                        edge, "NETWORK_SUBMIT", clock.utc, clock.monotonic,
                        POST_FRAME, "synthetic-network-log",
                    ))
                    return True

                self.pending = executor.submit(
                    authorize, edge, target, self.approval, self.serialize_handshake(), enqueue,
                )
                assert committed.wait(timeout=2)
                raise ConnectionError("synthetic acknowledgement loss")

        transport = StalledCommittedTransport()
        transport.clock = clock
        try:
            outcome = dispatch_attempt(
                handoff, target=TARGET, claim_intent=SyntheticIntentStore(tmp_path),
                clock=clock, transport=transport, read_admit_margin_ms=lambda: MARGIN_MS,
            )
            assert (outcome.state, outcome.reason) == ("UNKNOWN", "DISPATCH_DRAIN_TIMEOUT")
            assert outcome.hold_day is True and outcome.notify_master is True
            assert not FakeTransport(day_state=transport.day_state).day_is_open(SLOT.date())
            assert transport.day_state.notifications == [
                (SLOT.date(), handoff.intent_id, "DISPATCH_UNCERTAIN"),
            ]
        finally:
            resume.set()
        assert transport.pending.result(timeout=2)

    assert [item.state for _, item in transport.evidence][-2:] == ["NETWORK_SUBMIT", "LATE_POSSIBLE"]
    assert len(transport.day_state.notifications) == 1


@pytest.mark.parametrize("hold_succeeds", [True, False])
def test_late_summary_during_drain_timeout_requires_hold_readback(handoff, tmp_path, monkeypatch, hold_succeeds):
    monkeypatch.setattr(native_submit, "_SHUTDOWN_TIMEOUT_SECONDS", 0.1)
    journal_entered = Event()
    resume = Event()
    clock = FakeClock()

    with ThreadPoolExecutor(max_workers=1) as executor:
        class LateSummary(FakeTransport):
            hold_requests = 0

            def record_evidence(self, intent_id, evidence):
                if evidence.state == "GUARD_BLOCKED":
                    journal_entered.set()
                    assert resume.wait(timeout=3)
                super().record_evidence(intent_id, evidence)

            def hold_day_for_late(self, day, intent_id, evidence, deadline_monotonic):
                self.hold_requests += 1
                if not hold_succeeds:
                    raise OSError("synthetic hold readback unavailable")
                super().hold_day_for_late(day, intent_id, evidence, deadline_monotonic)

            def dispatch(self, handoff, target, authorize, observe):
                self.pending = executor.submit(observe, NativeEventEvidence(
                    "press", "GUARD_BLOCKED", clock.utc, clock.monotonic,
                    POST_FRAME, "synthetic-guard-log",
                ))
                assert journal_entered.wait(timeout=2)
                return NativeEventState.LATE_POSSIBLE

        transport = LateSummary()
        transport.clock = clock
        try:
            outcome = dispatch_attempt(
                handoff, target=TARGET, claim_intent=SyntheticIntentStore(tmp_path),
                clock=clock, transport=transport, read_admit_margin_ms=lambda: MARGIN_MS,
            )
            assert transport.hold_requests == 1
            assert outcome.state == "UNKNOWN"
            assert outcome.reason == ("LATE_POSSIBLE" if hold_succeeds else "DAY_HOLD_UNRESOLVED")
            assert outcome.hold_day is hold_succeeds and outcome.notify_master is hold_succeeds
            assert (SLOT.date() in transport.day_state.holds) is hold_succeeds
            assert any(row.state == "LATE_POSSIBLE" for _, row in transport.evidence)
        finally:
            resume.set()
        transport.pending.result(timeout=2)


def test_distinct_late_receipts_after_return_keep_one_day_hold(handoff, tmp_path):
    class ReportsLate(FakeTransport):
        def dispatch(self, handoff, target, authorize, observe):
            assert super().dispatch(handoff, target, authorize, observe) is NativeEventState.PAIR
            self.observe_after_return = observe
            self.clock.advance_to(CLOSE)
            observe(NativeEventEvidence(
                "release", "NETWORK_SUBMIT", CLOSE, self.clock.monotonic,
                POST_FRAME, "synthetic-network-log",
            ))
            return NativeEventState.PAIR

    transport = ReportsLate()
    transport.clock = FakeClock()
    outcome = dispatch_attempt(
        handoff, target=TARGET, claim_intent=SyntheticIntentStore(tmp_path),
        clock=transport.clock, transport=transport, read_admit_margin_ms=lambda: MARGIN_MS,
    )
    assert outcome.hold_day is True and outcome.notify_master is True

    delayed = NativeEventEvidence(
        "release", "LATE_POSSIBLE", CLOSE, transport.clock.monotonic,
        POST_FRAME, "synthetic-delayed-guard-log",
    )
    transport.observe_after_return(delayed)

    assert (handoff.intent_id, delayed) in transport.evidence
    assert transport.day_state.notifications == [(SLOT.date(), handoff.intent_id, "LATE_POSSIBLE")]


def test_stalled_hold_keeps_original_late_receipt_in_journal(handoff, tmp_path, monkeypatch):
    monkeypatch.setattr(native_submit, "_HOLD_TIMEOUT_SECONDS", 0.1, raising=False)
    hold_entered = Event()
    hold_done = Event()
    resume = Event()

    class StalledHold(FakeTransport):
        def hold_day_for_late(self, day, intent_id, evidence, deadline_monotonic):
            hold_entered.set()
            try:
                assert resume.wait(timeout=3)
                super().hold_day_for_late(day, intent_id, evidence, deadline_monotonic)
            finally:
                hold_done.set()

        def dispatch(self, handoff, target, authorize, observe):
            assert super().dispatch(handoff, target, authorize, observe) is NativeEventState.PAIR
            self.clock.advance_to(CLOSE)
            self.completion = NativeEventEvidence(
                "release", "NETWORK_SUBMIT", CLOSE, self.clock.monotonic,
                POST_FRAME, "synthetic-network-log",
            )
            observe(self.completion)
            assert hold_entered.wait(timeout=2)
            return NativeEventState.PAIR

    transport = StalledHold()
    transport.clock = FakeClock()
    try:
        outcome = dispatch_attempt(
            handoff, target=TARGET, claim_intent=SyntheticIntentStore(tmp_path),
            clock=transport.clock, transport=transport, read_admit_margin_ms=lambda: MARGIN_MS,
        )
        assert not hold_done.is_set()
        assert (handoff.intent_id, transport.completion) in transport.evidence
        assert (outcome.state, outcome.reason) == ("UNKNOWN", "DAY_HOLD_UNRESOLVED")
        assert outcome.hold_day is False and outcome.notify_master is False
    finally:
        resume.set()
    assert hold_done.wait(timeout=2)


@pytest.mark.parametrize("failure", ["write-error", "timeout"])
def test_verified_late_hold_does_not_claim_failed_journal_write(handoff, tmp_path, monkeypatch, failure):
    monkeypatch.setattr(native_submit, "_SHUTDOWN_TIMEOUT_SECONDS", 0.1)
    resume = Event()
    journal_finished = Event()

    class FailedLateJournal(FakeTransport):
        def record_evidence(self, intent_id, evidence):
            try:
                if failure == "timeout":
                    assert resume.wait(timeout=3)
                raise OSError("synthetic intent journal readback unavailable")
            finally:
                journal_finished.set()

        def dispatch(self, handoff, target, authorize, observe):
            return NativeEventState.LATE_POSSIBLE

    transport = FailedLateJournal()
    transport.clock = FakeClock()
    try:
        outcome = dispatch_attempt(
            handoff, target=TARGET, claim_intent=SyntheticIntentStore(tmp_path),
            clock=transport.clock, transport=transport, read_admit_margin_ms=lambda: MARGIN_MS,
        )
        assert (outcome.state, outcome.reason) == ("UNKNOWN", "JOURNAL_UNRESOLVED")
        assert outcome.hold_day is True and outcome.notify_master is True
        assert outcome.events == () and transport.evidence == []
        assert transport.day_state.notifications == [(SLOT.date(), handoff.intent_id, "LATE_POSSIBLE")]
    finally:
        resume.set()
    assert journal_finished.wait(timeout=2)


@pytest.mark.parametrize("fault", [None, "missing", "stale", "journal", "late", "monotonic-late", "resolution"])
def test_terminal_evidence_resolves_only_the_current_day_commit(handoff, tmp_path, fault):
    clock = FakeClock()
    store = SyntheticIntentStore(tmp_path)

    class OnTimePair(FakeTransport):
        resolved = False
        resolution_calls = 0

        def record_evidence(self, intent_id, evidence):
            if fault == "journal" and evidence.state == "STUDIO_OBSERVED":
                raise OSError("synthetic Studio journal readback unavailable")
            super().record_evidence(intent_id, evidence)

        def dispatch(self, handoff, target, authorize, observe):
            assert super().dispatch(handoff, target, authorize, observe) is NativeEventState.PAIR
            self.day_state.uncertain_days.add(SLOT.date())
            self.release_id = self.evidence[-1][1].commit_id
            self.observe = observe
            for state in ("POST_HANDLER", "NETWORK_SUBMIT", "STUDIO_OBSERVED"):
                if fault == "missing" and state == "STUDIO_OBSERVED":
                    continue
                clock.advance_to(clock.utc + timedelta(milliseconds=1))
                commit_id = "0" * 32 if fault == "stale" and state == "STUDIO_OBSERVED" else self.release_id
                receipt = NativeEventEvidence(
                    "release", state, clock.utc, clock.monotonic,
                    POST_FRAME, "synthetic-terminal-log", commit_id,
                )
                if fault == "journal" and state == "STUDIO_OBSERVED":
                    with pytest.raises(ValueError, match="native event evidence readback uncertain"):
                        observe(receipt)
                else:
                    observe(receipt)
            return NativeEventState.PAIR

        def resolve_day_commit(self, day, intent_id, release_commit_id, completion, can_resolve, deadline):
            self.resolution_calls += 1
            assert (day, intent_id, release_commit_id) == (SLOT.date(), handoff.intent_id, self.release_id)
            assert {receipt.state for receipt in completion} == {"POST_HANDLER", "NETWORK_SUBMIT", "STUDIO_OBSERVED"}
            assert all((intent_id, receipt) in self.evidence for receipt in completion)
            if fault == "late":
                clock.advance_to(CLOSE)
                self.observe(NativeEventEvidence(
                    "release", "STUDIO_OBSERVED", clock.utc, clock.monotonic,
                    POST_FRAME, "synthetic-late-studio-log", release_commit_id,
                ))
            elif fault == "monotonic-late":
                early_utc = CLOSE - TICK
                late_monotonic = timedelta(hours=1) + (CLOSE - SLOT) + native_submit._MAX_CLOCK_DRIFT - TICK
                self.observe(NativeEventEvidence(
                    "release", "STUDIO_OBSERVED", early_utc, late_monotonic,
                    POST_FRAME, "synthetic-monotonic-late-studio-log", release_commit_id,
                ))
            if not can_resolve() or fault == "resolution":
                raise OSError("synthetic commit resolution unavailable")
            self.day_state.uncertain_days.remove(day)
            self.resolved = True

    transport = OnTimePair()
    transport.clock = clock
    outcome = dispatch_attempt(
        handoff, target=TARGET, claim_intent=store, clock=clock, transport=transport,
        read_admit_margin_ms=lambda: MARGIN_MS,
    )
    assert outcome.state == "UNKNOWN" and outcome.replay is False
    assert transport.resolution_calls == (1 if fault in {None, "late", "monotonic-late", "resolution"} else 0)
    assert transport.resolved is (fault is None)
    if fault is not None:
        assert outcome.hold_day is True and outcome.notify_master is True
        assert not FakeTransport(day_state=transport.day_state).day_is_open(SLOT.date())
        if fault == "journal":
            assert outcome.reason == "JOURNAL_UNRESOLVED"
        elif fault in {"late", "monotonic-late"}:
            assert outcome.reason == "LATE_POSSIBLE"
        elif fault == "resolution":
            assert outcome.reason == "DAY_RESOLUTION_UNRESOLVED"
        return

    assert outcome.reason == "ON_TIME_COMPLETION_VERIFIED"
    assert outcome.hold_day is False and outcome.notify_master is False
    assert transport.day_state.notifications == []
    assert transport.day_state.holds == {}
    later_slot = "2031-01-01T13:00:00Z"
    next_handoff = replace(
        handoff, slot_utc=later_slot, deadline_utc="2031-01-01T13:02:00Z",
        intent_id=derive_intent_id(handoff.account_binding_sha256, later_slot),
    )
    later = FakeTransport(day_state=transport.day_state)
    assert invoke(next_handoff, store, FakeClock(parse_utc(later_slot)), later) == "UNKNOWN"
    assert later.requests == [(next_handoff, TARGET)]


def test_monotonic_late_completion_with_no_press_is_held(handoff, tmp_path):
    class MonotonicLateNoPress(FakeTransport):
        def dispatch(self, handoff, target, authorize, observe):
            early_utc = CLOSE - TICK
            late_monotonic = timedelta(hours=1) + (CLOSE - SLOT) + native_submit._MAX_CLOCK_DRIFT - TICK
            observe(NativeEventEvidence(
                "release", "STUDIO_OBSERVED", early_utc, late_monotonic,
                POST_FRAME, "synthetic-monotonic-late-no-press-log",
            ))
            return NativeEventState.NO_PRESS

    clock = FakeClock()
    transport = MonotonicLateNoPress()
    transport.clock = clock
    result = dispatch_attempt(
        handoff, target=TARGET, claim_intent=SyntheticIntentStore(tmp_path),
        clock=clock, transport=transport, read_admit_margin_ms=lambda: MARGIN_MS,
    )
    assert result.state == "UNKNOWN" and result.reason == "LATE_POSSIBLE"
    assert result.hold_day is True and result.notify_master is True
    assert any(item.state == "LATE_POSSIBLE" for item in result.events)


def test_committed_pair_without_completion_holds_day(handoff, tmp_path):
    transport = FakeTransport()
    transport.clock = FakeClock()
    outcome = dispatch_attempt(
        handoff, target=TARGET, claim_intent=SyntheticIntentStore(tmp_path),
        clock=transport.clock, transport=transport, read_admit_margin_ms=lambda: MARGIN_MS,
    )

    assert transport.events == ["press", "release"]
    assert outcome.state == "UNKNOWN" and outcome.replay is False
    assert outcome.hold_day is True and outcome.notify_master is True
    assert transport.day_state.holds[SLOT.date()][1].event == "release"
    assert transport.day_state.notifications == [(SLOT.date(), handoff.intent_id, "DISPATCH_UNCERTAIN")]


def test_late_observation_during_enqueue_clock_read_refuses_release(handoff, tmp_path):
    clock = FakeClock()
    after_clock_sample = None

    class ConcurrentObservation(FakeTransport):
        def dispatch(self, handoff, target, authorize, observe):
            def before_enqueue(event):
                nonlocal after_clock_sample
                if event == "release":
                    after_clock_sample = lambda: observe(NativeEventEvidence(
                        "press", "LATE_POSSIBLE", clock.utc, clock.monotonic,
                        POST_FRAME, "synthetic-guard-log",
                    ))

            self.before_enqueue = before_enqueue
            return super().dispatch(handoff, target, authorize, observe)

    def read_clock():
        nonlocal after_clock_sample
        reading = clock()
        if after_clock_sample is not None:
            report = after_clock_sample
            after_clock_sample = None
            report()
        return reading

    transport = ConcurrentObservation()
    transport.clock = clock
    result = dispatch_attempt(
        handoff, target=TARGET, claim_intent=SyntheticIntentStore(tmp_path),
        clock=read_clock, transport=transport, read_admit_margin_ms=lambda: MARGIN_MS,
    )
    assert result.state == "UNKNOWN" and result.reason == "LATE_POSSIBLE"
    assert result.hold_day is True and result.notify_master is True
    assert transport.events == ["press"]
    assert result.events[-1].state == "QUEUE_REFUSED"


def test_unverifiable_receipt_cannot_prove_zero(handoff, tmp_path):
    class UnverifiedTransport(FakeTransport):
        def dispatch(self, handoff, target, authorize, observe):
            super().dispatch(handoff, target, authorize, observe)
            return NativeEventState.NO_PRESS

    transport = UnverifiedTransport()
    assert invoke(handoff, SyntheticIntentStore(tmp_path), FakeClock(), transport) == "UNKNOWN"
    assert transport.events == ["press", "release"]


@pytest.mark.parametrize("state", ["POST_HANDLER", "NETWORK_SUBMIT", "STUDIO_OBSERVED"])
def test_on_time_completion_contradicts_no_press_even_without_host_edges(handoff, tmp_path, state):
    class ConflictingTransport(FakeTransport):
        def dispatch(self, handoff, target, authorize, observe):
            observe(NativeEventEvidence(
                "press", state, self.clock.utc, self.clock.monotonic, POST_FRAME, "synthetic-guard-log",
            ))
            return NativeEventState.NO_PRESS

    clock = FakeClock()
    transport = ConflictingTransport()
    transport.clock = clock
    result = dispatch_attempt(
        handoff, target=TARGET, claim_intent=SyntheticIntentStore(tmp_path),
        clock=clock, transport=transport, read_admit_margin_ms=lambda: MARGIN_MS,
    )
    assert result.state == "UNKNOWN" and result.reason == "COMPLETION_WITH_NO_PRESS"
    assert result.hold_day is False and result.notify_master is False
    assert [evidence.state for evidence in result.events] == [state]
    assert transport.events == []


@pytest.mark.parametrize(("edge", "state"), [("release", "ENQUEUED"), ("press", "GUARD_BLOCKED")])
def test_durable_edge_observation_contradicts_no_press(handoff, tmp_path, edge, state):
    class ConflictingTransport(FakeTransport):
        def dispatch(self, handoff, target, authorize, observe):
            observe(NativeEventEvidence(
                edge, state, self.clock.utc, self.clock.monotonic, POST_FRAME, "synthetic-guard-log",
            ))
            return NativeEventState.NO_PRESS

    clock = FakeClock()
    transport = ConflictingTransport()
    transport.clock = clock
    result = dispatch_attempt(
        handoff, target=TARGET, claim_intent=SyntheticIntentStore(tmp_path),
        clock=clock, transport=transport, read_admit_margin_ms=lambda: MARGIN_MS,
    )
    assert (result.state, result.reason) == ("UNKNOWN", "EDGE_OBSERVED_WITH_NO_PRESS")
    assert [evidence.state for evidence in result.events] == [state]
    assert transport.evidence == [(handoff.intent_id, result.events[0])]
    assert transport.events == []


def test_closed_authorization_cannot_be_replayed(handoff, tmp_path):
    class DeferredTransport(FakeTransport):
        def dispatch(self, handoff, target, authorize, observe):
            self.authorize = authorize
            return NativeEventState.UNKNOWN

    transport = DeferredTransport()
    assert invoke(handoff, SyntheticIntentStore(tmp_path), FakeClock(), transport) == "UNKNOWN"
    assert not transport.send("press", transport.authorize, transport.record_evidence)
    assert transport.events == []


def test_duplicate_edge_callback_cannot_authorize_a_second_press(handoff, tmp_path):
    class RepeatingTransport(FakeTransport):
        def dispatch(self, handoff, target, authorize, observe):
            assert self.send("press", authorize, observe)
            assert not self.send("press", authorize, observe)
            assert not self.send("release", authorize, observe)
            return NativeEventState.PRESS_ONLY

    transport = RepeatingTransport()
    assert invoke(handoff, SyntheticIntentStore(tmp_path), FakeClock(), transport) == "UNKNOWN"
    assert transport.events == ["press"]


def test_duplicate_across_packet_and_after_expiry_is_unknown(handoff, tmp_path):
    transport = FakeTransport()
    assert invoke(handoff, SyntheticIntentStore(tmp_path), FakeClock(), transport) == "UNKNOWN"
    changed_packet = replace(handoff, packet_id="1234-123456790-01")
    assert (
        invoke(changed_packet, SyntheticIntentStore(tmp_path), FakeClock(CLOSE), transport)
        == "UNKNOWN"
    )
    assert len(transport.requests) == 1
    assert transport.events == ["press", "release"]


def test_concurrent_invocations_claim_one_intent(handoff, tmp_path):
    barrier = Barrier(2)
    store = SyntheticIntentStore(tmp_path)
    transport = FakeTransport()

    def claim(handoff, target):
        barrier.wait(timeout=5)
        return store(handoff, target)

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(invoke, handoff, claim, FakeClock(), transport)
            for _ in range(2)
        ]
        assert [future.result() for future in futures] == ["UNKNOWN", "UNKNOWN"]
    assert len(transport.requests) == 1
    assert transport.events == ["press", "release"]


@pytest.mark.parametrize("crash_at", ["intent", "press", "dispatch"])
def test_crash_restarts_without_replay(handoff, tmp_path, crash_at):
    class SimulatedCrash(BaseException):
        pass

    store = SyntheticIntentStore(tmp_path)
    transport = FakeTransport()

    def crash():
        raise SimulatedCrash

    def claim(handoff, target):
        created = store(handoff, target)
        if crash_at == "intent":
            crash()
        return created

    class CrashTransport(FakeTransport):
        def dispatch(self, handoff, target, authorize, observe):
            super().dispatch(handoff, target, authorize, observe)
            crash()

    if crash_at == "press":
        transport.before_release = crash
    elif crash_at == "dispatch":
        transport = CrashTransport()
    with pytest.raises(SimulatedCrash):
        invoke(handoff, claim, FakeClock(), transport)
    restarted = FakeTransport()
    assert invoke(handoff, SyntheticIntentStore(tmp_path), FakeClock(), restarted) == "UNKNOWN"
    assert restarted.requests == []
    assert transport.events == {
        "intent": [],
        "press": ["press"],
        "dispatch": ["press", "release"],
    }[crash_at]


def test_held_handoff_never_claims_an_intent(handoff, tmp_path):
    transport = FakeTransport()
    held = replace(
        handoff, gate_decision="NEVER_POST", gate_audit_row_id=None, gate_audit_sha256=None
    )
    assert invoke(held, SyntheticIntentStore(tmp_path), FakeClock(), transport) == "UNKNOWN"
    assert list(tmp_path.iterdir()) == []
    assert transport.requests == []
