"""One guarded native submit for a validated, sealed publishing slot."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from enum import Enum
from hashlib import sha256
import json
from threading import Condition, Event, Lock, Thread
from time import monotonic
from typing import Literal, Protocol
from uuid import uuid4

from .contracts import SlotHandoff, _unique_members, parse_utc
from .cutoff_guard import guard_admit_margin_ms

NativeEvent = Literal["press", "release"]
DispatchResult = Literal[0, "UNKNOWN"]
GUARD_VERSION = 1
HandshakePayload = bytes | str
_MAX_CLOCK_DRIFT = timedelta(seconds=1)
_SHUTDOWN_TIMEOUT_SECONDS = 1.0
_HOLD_TIMEOUT_SECONDS = 1.0
_HANDSHAKE_FIELDS = frozenset({
    "status", "reason", "version", "deadline_sha256", "deadline_ms", "target",
    "expected_frames", "armed_frames", "expected_targets", "armed_targets",
    "post_frame_id", "post_target_id", "post_control_id",
    "admit_margin_ms", "max_touch_points", "touch_emulation",
})
_OBSERVATIONS = frozenset({
    "ENQUEUED", "GUARD_BLOCKED", "NEAR_CUTOFF",
    "POST_HANDLER", "NETWORK_SUBMIT", "STUDIO_OBSERVED", "LATE_POSSIBLE",
})
_COMPLETION_OBSERVATIONS = frozenset({"POST_HANDLER", "NETWORK_SUBMIT", "STUDIO_OBSERVED"})


@dataclass(frozen=True, slots=True)
class NativeTarget:
    """Independently verified Chromium identities for the current Post control.

    The tab ID is the owned CDP target ID and the document ID is the guard's
    nonce. The frame ID binds both frame and loader.
    """

    tab_id: str
    document_id: str
    target_id: str
    frame_id: str
    frame_target_id: str


@dataclass(frozen=True, slots=True)
class ClockReading:
    """UTC and monotonic time from one qualified clock domain.

    The clock port changes continuity_id on a wall-clock discontinuity and
    fails if it cannot establish continuity. All samples for a dispatch share
    the same monotonic basis.
    """

    utc: datetime
    monotonic: timedelta
    continuity_id: str


@dataclass(frozen=True, slots=True)
class GuardHandshake:
    """Readback for every current frame of the bound document.

    The transport enumerates expected frames independently of the guard.
    Frame identities bind the frame and its committed document.
    """

    version: int
    deadline_sha256: str
    target: NativeTarget
    expected_frames: frozenset[str]
    armed_frames: frozenset[str]
    post_frame_id: str
    post_target_id: str
    expected_targets: frozenset[str]
    armed_targets: frozenset[str]
    admit_margin_ms: int
    max_touch_points: int
    touch_emulation: bool


class NativeEventState(Enum):
    NO_PRESS = "NO_PRESS"
    PRESS_ONLY = "PRESS_ONLY"
    PAIR = "PAIR"
    NEAR_CUTOFF = "NEAR_CUTOFF"
    LATE_POSSIBLE = "LATE_POSSIBLE"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class NativeEventEvidence:
    """A host decision or transport observation kept under the durable intent."""

    event: NativeEvent | None
    state: str
    utc: datetime | None
    monotonic: timedelta | None
    frame_id: str | None
    guard_log_ref: str | None = None
    commit_id: str | None = None


@dataclass(frozen=True, slots=True)
class NativeDispatchOutcome:
    """Native result with the disposition and observations for reconciliation.

    The hold and notice flags require verified readback. DAY_HOLD_UNRESOLVED
    requires reconciliation of their durable state. JOURNAL_UNRESOLVED means
    the intent journal could not be verified. ON_TIME_COMPLETION_VERIFIED
    confirms that the pending commit was resolved. Events contain verified writes.
    """

    state: DispatchResult
    reason: str | None
    replay: Literal[False] = False
    hold_day: bool = False
    notify_master: bool = False
    events: tuple[NativeEventEvidence, ...] = ()


class IntentClaim(Protocol):
    def __call__(self, handoff: SlotHandoff, target: NativeTarget, /) -> bool:
        """Return True only for a new, exclusive durable intent with exact readback.

        Key the claim by handoff.intent_id, across processes and restarts.
        Existing, mismatched or uncertain state never grants a claim.
        """
        ...


@dataclass(frozen=True, slots=True)
class EnqueueFence:
    """One revocable claim for the queue's conditional commit."""

    not_after: timedelta
    claim_at_commit: Callable[[ClockReading], bool]
    commit_id: str


CheckEnqueue = Callable[[NativeTarget, str | None, HandshakePayload | None], EnqueueFence | None]


class EnqueueEdge(Protocol):
    def __call__(
        self, check_enqueue: CheckEnqueue, /
    ) -> bool:
        """Conditionally commit one prepared input to the queue.

        Supply an independently resolved live Post control, frame and loader,
        approval and census after all preparation, including journal writes.
        Reserve the queue entry before claiming the fence. The successful claim
        is the commit point. In that same queue operation, enforce the fence's
        monotonic deadline, identical bindings and open-day state, and call
        claim_at_commit with a fresh qualified reading from the queue's clock.
        The clock domain must serialize continuity changes with that operation.
        Bind the commit ID to the durable queue entry. Return it with enqueue
        evidence stamped after the commit in the same clock domain.
        Make the unresolved commit durable in the same admission operation so
        later slots stay fenced until the day disposition has verified readback.
        A refused claim must leave no entry. The claim cannot authorize a later
        enqueue. Refuse when any of these guarantees is unavailable.
        """
        ...


AuthorizeEdge = Callable[
    [NativeEvent, NativeTarget, str | None, HandshakePayload | None, EnqueueEdge], bool
]
ObserveEdge = Callable[[NativeEventEvidence], None]


class NativeTransport(Protocol):
    def guard_handshake(
        self, handoff: SlotHandoff, target: NativeTarget, /
    ) -> HandshakePayload | None:
        """Read the installed guard and frame state without sending any input.

        Return the full collector JSON without discarding fields or normalizing
        arrays. Resolve the live control separately from the collector target.
        Touch-emulation state must come from the trusted CDP configuration.
        """
        ...

    def record_evidence(self, intent_id: str, evidence: NativeEventEvidence, /) -> None:
        """Append durably so reconciliation can reopen these facts by intent ID.

        Return only after verified readback. Raise on uncertain persistence.
        Bound writes independently of the day-hold and notification writer.
        """
        ...

    def day_is_open(self, day: date, /) -> bool:
        """Verify the UTC day can publish under the queue's admission ordering.

        Missing or uncertain day state, including an unresolved commit from a
        different slot or an interrupted hold write, cannot authorize admission.
        """
        ...

    def hold_day_for_late(
        self, day: date, intent_id: str, evidence: NativeEventEvidence, deadline_monotonic: float, /
    ) -> None:
        """Commit and read back the day HOLD and an idempotent Master notice.

        Serialize with queue admission for every slot that day. Reconciliation
        after a hold is read-only and cannot clear the hold or retry input.
        Evidence identifies a late observation or an unresolved native commit.
        Deliver the notice in this attempt and retain it if delivery is uncertain.
        Keep later slots fenced if commit or readback is uncertain.
        Return only after both receipts are verified, before the host's
        time.monotonic deadline. Raise if either result remains uncertain.
        """
        ...

    def resolve_day_commit(
        self,
        day: date,
        intent_id: str,
        release_commit_id: str,
        completion: tuple[NativeEventEvidence, ...],
        can_resolve: Callable[[], bool],
        deadline_monotonic: float,
        /,
    ) -> None:
        """Verify terminal receipts and resolve this intent's pending commit.

        Compare the durable commit and receipts under the same ordering as
        day holds and queue admissions. Use can_resolve at the atomic commit
        point. Resolve only the named pending intent, preserving any day HOLD
        and all other pending commits. Return only after verified readback
        before the host's monotonic deadline. Fence admission on uncertainty.
        """
        ...

    def dispatch(
        self,
        handoff: SlotHandoff,
        target: NativeTarget,
        authorize: AuthorizeEdge,
        observe: ObserveEdge,
        /,
    ) -> NativeEventState:
        """Attempt one pair under handoff.deadline_utc without retries.

        Pass the live target, verified approval, refreshed handshake and
        deadline-aware enqueue primitive to authorize. This call owns the send
        and is ordered with withdrawal. Classify keyboard down/up as
        press/release. Report observations through observe as they become known,
        before returning or awaiting a separate acknowledgement. Bound the
        transport call even when acknowledgement is lost.
        The installed page guard enforces the cutoff again at page delivery.
        Report page handler, network and Studio observations independently,
        including after an earlier completion. Bind them to the originating
        commit ID and stamp them in its clock domain. Read-only observation
        after this call uses the same late day-hold port. NO_PRESS requires
        terminal evidence of zero presses and no deferred input.
        """
        ...


def deadline_digest(handoff: SlotHandoff) -> str:
    """Bind the page guard to the canonical, sealed deadline."""
    return sha256(handoff.deadline_utc.encode("ascii")).hexdigest()


def _valid_target(target: object) -> bool:
    return type(target) is NativeTarget and all(
        type(value) is str and bool(value.strip())
        for value in (
            target.tab_id, target.document_id, target.target_id,
            target.frame_id, target.frame_target_id,
        )
    )


def _identity_set(value: object) -> frozenset[str]:
    if (
        type(value) is not list
        or not value
        or any(
            type(identity) is not str
            or not identity
            or any(character.isspace() for character in identity)
            for identity in value
        )
    ):
        raise ValueError("invalid guard identity array")
    result = frozenset(value)
    if len(result) != len(value):
        raise ValueError("duplicate guard identity")
    return result


def _decode_handshake(
    payload: HandshakePayload | None,
    target: NativeTarget,
    digest: str,
    margin: int,
    deadline_ms: int,
) -> GuardHandshake | None:
    try:
        if type(payload) is bytes:
            payload = payload.decode("utf-8")
        if type(payload) is not str:
            return None
        data = json.loads(payload, object_pairs_hook=_unique_members)
        if type(data) is not dict or data.keys() != _HANDSHAKE_FIELDS:
            return None
        expected_frames = _identity_set(data["expected_frames"])
        armed_frames = _identity_set(data["armed_frames"])
        expected_targets = _identity_set(data["expected_targets"])
        armed_targets = _identity_set(data["armed_targets"])
    except (ValueError, RecursionError):
        return None

    post_frame, _, _ = target.frame_id.partition("/")
    frame_ids = {frame.partition("/")[0] for frame in expected_frames}
    collectors_target = {
        "tab_id": target.tab_id,
        "document_id": target.document_id,
        "target_id": target.target_id,
    }
    if (
        data["status"] != "READY"
        or data["reason"] is not None
        or type(data["version"]) is not int
        or data["version"] != GUARD_VERSION
        or data["deadline_sha256"] != digest
        or type(data["deadline_ms"]) is not int
        or data["deadline_ms"] != deadline_ms
        or data["target"] != collectors_target
        or expected_frames != armed_frames
        or target.frame_id not in expected_frames
        or any(frame.count("/") != 1 or not all(frame.split("/")) for frame in expected_frames)
        or len(frame_ids) != len(expected_frames)
        or data["post_frame_id"] != post_frame
        or data["post_target_id"] != target.frame_target_id
        or data["post_control_id"] != target.target_id
        or expected_targets != armed_targets
        or not {target.tab_id, target.frame_target_id} <= expected_targets
        or type(data["admit_margin_ms"]) is not int
        or data["admit_margin_ms"] != margin
        or type(data["max_touch_points"]) is not int
        or data["max_touch_points"] != 0
        or data["touch_emulation"] is not False
    ):
        return None
    return GuardHandshake(
        GUARD_VERSION, digest, target, expected_frames, armed_frames, target.frame_id,
        target.frame_target_id, expected_targets, armed_targets, margin, 0, False,
    )


def _read_clock(clock: Callable[[], ClockReading]) -> ClockReading | None:
    try:
        reading = clock()
        if (
            type(reading) is ClockReading
            and type(reading.utc) is datetime
            and reading.utc.utcoffset() == timedelta(0)
            and type(reading.monotonic) is timedelta
            and reading.monotonic >= timedelta(0)
            and type(reading.continuity_id) is str
            and reading.continuity_id
        ):
            return reading if reading.utc.tzinfo is UTC else replace(
                reading, utc=reading.utc.replace(tzinfo=UTC),
            )
    except Exception:
        return None
    return None


def dispatch_once(
    handoff: SlotHandoff,
    *,
    target: NativeTarget,
    claim_intent: IntentClaim,
    clock: Callable[[], ClockReading],
    transport: NativeTransport,
    read_admit_margin_ms: Callable[[], int] = guard_admit_margin_ms,
) -> DispatchResult:
    """Return the scalar result for callers that use the durable evidence port."""
    return dispatch_attempt(
        handoff, target=target, claim_intent=claim_intent, clock=clock,
        transport=transport, read_admit_margin_ms=read_admit_margin_ms,
    ).state


def dispatch_attempt(
    handoff: SlotHandoff,
    *,
    target: NativeTarget,
    claim_intent: IntentClaim,
    clock: Callable[[], ClockReading],
    transport: NativeTransport,
    read_admit_margin_ms: Callable[[], int] = guard_admit_margin_ms,
) -> NativeDispatchOutcome:
    """Claim one slot intent and attempt one deadline-bound native action.

    Zero is proof of no native press for the freshly claimed intent. After a
    possible press, even an observed pair needs separate publication evidence.
    The reason distinguishes verified completion from uncertainty that requires
    read-only reconciliation. A late observation or unresolved commit requires
    a day hold and notification even if readback is uncertain.
    """
    if (
        type(handoff) is not SlotHandoff
        or handoff.gate_decision != "RELEASED"
        or not _valid_target(target)
    ):
        return NativeDispatchOutcome("UNKNOWN", "HANDOFF_REFUSED")

    slot = parse_utc(handoff.slot_utc)
    deadline = parse_utc(handoff.deadline_utc)
    day = slot.date()
    initial = _read_clock(clock)
    try:
        if claim_intent(handoff, target) is not True:
            return NativeDispatchOutcome("UNKNOWN", "INTENT_UNAVAILABLE")
    except Exception:
        return NativeDispatchOutcome("UNKNOWN", "INTENT_UNAVAILABLE")
    record = getattr(transport, "record_evidence", None)
    day_is_open = getattr(transport, "day_is_open", None)
    hold_day = getattr(transport, "hold_day_for_late", None)
    resolve_day = getattr(transport, "resolve_day_commit", None)
    if not all(callable(port) for port in (record, day_is_open, hold_day)):
        return NativeDispatchOutcome(0, "MISSING_TRANSPORT_PORT")

    observation_gate = Condition()
    events: list[NativeEventEvidence] = []
    evidence_failed = False
    journal_unresolved = False
    near_cutoff = False
    late_possible = False
    hold_deadline: float | None = None
    hold_verified = False
    hold_finished = Event()
    frame_id: str | None = None

    def finish(state: DispatchResult, reason: str | None = None) -> NativeDispatchOutcome:
        with observation_gate:
            if journal_unresolved:
                state, reason = "UNKNOWN", "JOURNAL_UNRESOLVED"
            elif hold_deadline is not None and not hold_verified:
                state, reason = "UNKNOWN", "DAY_HOLD_UNRESOLVED"
            elif late_possible or reason == "LATE_POSSIBLE":
                state, reason = "UNKNOWN", "LATE_POSSIBLE"
            elif reason != "DISPATCH_DRAIN_TIMEOUT":
                if evidence_failed:
                    reason = "RECEIPT_UNCERTAIN"
                elif near_cutoff:
                    reason = "NEAR_CUTOFF"
            return NativeDispatchOutcome(
                state, reason or ("RECONCILE" if state == "UNKNOWN" else None),
                hold_day=hold_verified, notify_master=hold_verified, events=tuple(events),
            )

    def write_evidence(observation: NativeEventEvidence) -> bool:
        nonlocal journal_unresolved
        try:
            saved = record(handoff.intent_id, observation) is None
        except Exception:
            saved = False
        with observation_gate:
            if saved:
                events.append(observation)
            else:
                journal_unresolved = True
        return saved

    def record_host(event: NativeEvent | None, state: str, read: ClockReading | None) -> bool:
        return write_evidence(NativeEventEvidence(
            event, state, read.utc if read else None, read.monotonic if read else None,
            frame_id,
        ))

    def refuse_before_send(reason: str, reading: ClockReading | None) -> NativeDispatchOutcome:
        return finish(0 if record_host(None, reason, reading) else "UNKNOWN", reason)

    def day_open() -> bool:
        try:
            return day_is_open(day) is True
        except Exception:
            return False

    if not day_open():
        return refuse_before_send("DAY_HELD", initial)
    try:
        margin = read_admit_margin_ms()
    except Exception:
        margin = None
    if type(margin) is not int or not 1 <= margin <= 30_000:
        return refuse_before_send("POLICY_REFUSED", initial)
    try:
        payload = transport.guard_handshake(handoff, target)
    except Exception:
        payload = None

    digest = deadline_digest(handoff)
    deadline_ms = (deadline - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(milliseconds=1)
    handshake = _decode_handshake(payload, target, digest, margin, deadline_ms)
    if handshake is None:
        return refuse_before_send("HANDSHAKE_REFUSED", initial)
    frame_id = handshake.post_frame_id
    if initial is None or not slot <= initial.utc < deadline:
        return refuse_before_send("CLOCK_OR_WINDOW_REFUSED", initial)

    cutoff = deadline - timedelta(milliseconds=margin)
    not_after = initial.monotonic + (cutoff - initial.utc)
    last = initial

    def clock_refusal(reading: ClockReading | None, previous: ClockReading) -> str | None:
        if (
            reading is None
            or reading.continuity_id != initial.continuity_id
            or reading.utc < previous.utc
            or reading.monotonic < previous.monotonic
            or abs((reading.utc - initial.utc) - (reading.monotonic - initial.monotonic))
            > _MAX_CLOCK_DRIFT
        ):
            return "CLOCK_REFUSED"
        if reading.monotonic >= not_after or not slot <= reading.utc < cutoff:
            return "ADMISSION_CUTOFF"
        return None

    def clock_status() -> tuple[ClockReading | None, str | None]:
        nonlocal last
        reading = _read_clock(clock)
        refusal = clock_refusal(reading, last)
        if reading is not None and refusal is None:
            last = reading
        return reading, refusal

    reading, refusal = clock_status()
    if refusal is not None:
        return refuse_before_send(refusal, reading)

    edge_lock = Lock()
    authorization_closed = False
    press_receipt_verified = Event()
    observations_closed = False
    active_observations = 0
    next_event: NativeEvent | None = "press"
    last_event: NativeEvent | None = None
    press_possible = False
    commits: dict[NativeEvent, tuple[str, ClockReading]] = {}

    def dispatch_blocked() -> bool:
        with observation_gate:
            return authorization_closed or evidence_failed or journal_unresolved or late_possible

    def binding_refusal(
        observed_target: NativeTarget,
        observed_approval: str | None,
        observed_guard: HandshakePayload | None,
    ) -> str | None:
        if (
            not _valid_target(observed_target)
            or observed_target != target
            or type(observed_approval) is not str
            or observed_approval != handoff.approval_authority_sha256
        ):
            return "BINDING_REFUSED"
        if _decode_handshake(observed_guard, target, digest, margin, deadline_ms) != handshake:
            return "HANDSHAKE_REFUSED"
        return None

    def authorize(
        event: NativeEvent,
        observed_target: NativeTarget,
        observed_approval: str | None,
        observed_guard: HandshakePayload | None,
        enqueue: EnqueueEdge,
    ) -> bool:
        nonlocal next_event, last_event, press_possible
        if dispatch_blocked():
            return False
        with edge_lock:
            if next_event is None or dispatch_blocked():
                return False
            expected = next_event
            next_event = None
            if type(event) is not str or event != expected:
                record_host(expected, "SEQUENCE_REFUSED", _read_clock(clock))
                return False
            if event == "release" and not press_receipt_verified.is_set():
                record_host(event, "PRESS_RECEIPT_UNVERIFIED", _read_clock(clock))
                return False
            last_event = event
            refusal = binding_refusal(observed_target, observed_approval, observed_guard)
            if refusal is not None:
                record_host(event, refusal, _read_clock(clock))
                return False
            reading, refusal = clock_status()
            if refusal is not None or reading is None:
                record_host(event, refusal or "CLOCK_REFUSED", reading)
                return False
            # Write before offering the event to the queue. A crash before an
            # enqueue receipt leaves reconciliation with the affected edge.
            if not record_host(event, "ENQUEUE_PENDING", reading) or dispatch_blocked():
                return False

            checked = committed = False
            commit_attempted = False
            commit_reading = None
            commit_refusal = None
            active = True

            def check_enqueue(
                live_target: NativeTarget,
                live_approval: str | None,
                live_handshake: HandshakePayload | None,
            ) -> EnqueueFence | None:
                nonlocal checked, press_possible
                with observation_gate:
                    if not active or checked or dispatch_blocked():
                        return None
                    checked = True
                binding_error = binding_refusal(live_target, live_approval, live_handshake)
                if binding_error is not None or not day_open():
                    record_host(event, binding_error or "DAY_HELD", _read_clock(clock))
                    return None
                enqueue_reading = _read_clock(clock)
                enqueue_refusal = clock_refusal(enqueue_reading, reading)
                if enqueue_refusal is not None or enqueue_reading is None:
                    record_host(event, enqueue_refusal or "CLOCK_REFUSED", enqueue_reading)
                    return None
                fence = min(not_after, enqueue_reading.monotonic + (cutoff - enqueue_reading.utc))
                commit_id = uuid4().hex

                def claim_at_commit(reading: ClockReading) -> bool:
                    nonlocal committed, commit_attempted, commit_reading, commit_refusal
                    nonlocal last
                    sample = _read_clock(lambda: reading)
                    with observation_gate:
                        if not active or commit_attempted or dispatch_blocked():
                            return False
                        commit_attempted = True
                        commit_reading = sample
                        commit_refusal = clock_refusal(sample, enqueue_reading)
                        if commit_refusal is not None or sample is None:
                            return False
                        if sample.monotonic >= fence:
                            commit_refusal = "ADMISSION_CUTOFF"
                            return False
                        last = sample
                        committed = True
                        commits[event] = commit_id, sample
                        return True

                with observation_gate:
                    if not active or dispatch_blocked():
                        return None
                    if event == "press":
                        press_possible = True
                    return EnqueueFence(fence, claim_at_commit, commit_id)

            try:
                queued = enqueue(check_enqueue)
            finally:
                with observation_gate:
                    active = False
            if queued is not True:
                if commit_refusal is not None:
                    record_host(event, commit_refusal, commit_reading)
                record_host(event, "QUEUE_REFUSED", _read_clock(clock))
                return False
            if not committed:
                raise ValueError("queue did not claim authorization at commit")
            if event == "press" and not dispatch_blocked():
                next_event = "release"
            return True

    def wait_for_write(write: Callable[[], object], timeout: float) -> bool:
        worker = Thread(target=write, daemon=True)
        try:
            worker.start()
        except RuntimeError:
            return False
        worker.join(timeout=timeout)
        return not worker.is_alive()

    def request_day_hold(evidence: NativeEventEvidence) -> None:
        nonlocal hold_deadline
        with observation_gate:
            if hold_deadline is not None:
                return
            write_deadline = monotonic() + _HOLD_TIMEOUT_SECONDS
            hold_deadline = write_deadline

        def persist() -> None:
            nonlocal hold_verified
            try:
                if monotonic() >= write_deadline:
                    return
                if hold_day(day, handoff.intent_id, evidence, write_deadline) is not None:
                    return
            except Exception:
                return
            else:
                with observation_gate:
                    hold_verified = monotonic() < write_deadline
            finally:
                hold_finished.set()

        try:
            Thread(target=persist, daemon=True).start()
        except RuntimeError:
            hold_finished.set()

    def retain_late(observation: NativeEventEvidence) -> bool:
        nonlocal journal_unresolved, late_possible
        with observation_gate:
            first = not late_possible
            late_possible = True
        late = replace(observation, state="LATE_POSSIBLE")
        request_day_hold(late)

        saved = False

        def journal() -> None:
            nonlocal saved
            saved = write_evidence(observation)
            if first and observation.state != "LATE_POSSIBLE":
                saved = write_evidence(late) and saved

        if wait_for_write(journal, _SHUTDOWN_TIMEOUT_SECONDS) and saved:
            return True
        with observation_gate:
            journal_unresolved = True
        return False

    def retain_observation(observation: NativeEventEvidence) -> None:
        nonlocal near_cutoff
        if (
            type(observation) is not NativeEventEvidence
            or type(observation.event) is not str
            or observation.event not in ("press", "release")
            or type(observation.state) is not str
            or observation.state not in _OBSERVATIONS
            or type(observation.frame_id) is not str
            or observation.frame_id not in handshake.expected_frames
            or not isinstance(observation.utc, datetime)
            or observation.utc.utcoffset() != timedelta(0)
            or not isinstance(observation.monotonic, timedelta)
            or observation.monotonic < timedelta(0)
            or (
                observation.guard_log_ref is not None
                and (type(observation.guard_log_ref) is not str or not observation.guard_log_ref.strip())
            )
            or (observation.state != "ENQUEUED" and not observation.guard_log_ref)
        ):
            raise ValueError("invalid native event evidence")
        press_receipt = observation.event == "press" and observation.state == "ENQUEUED"
        is_completion = observation.state in _COMPLETION_OBSERVATIONS
        if press_receipt:
            with observation_gate:
                press_commit = commits.get("press")
            if (
                press_commit is None
                or observation.frame_id != frame_id
                or type(observation.commit_id) is not str
                or observation.commit_id != press_commit[0]
                or observation.utc <= press_commit[1].utc
                or observation.monotonic <= press_commit[1].monotonic
            ):
                raise ValueError("press receipt is not bound to the current commit")
        with observation_gate:
            near_cutoff |= observation.state == "NEAR_CUTOFF"
            commit = commits.get(observation.event)
        monotonic_deadline = initial.monotonic + (deadline - initial.utc)
        if commit is not None:
            monotonic_deadline = min(
                monotonic_deadline,
                commit[1].monotonic + (deadline - commit[1].utc),
            )
        observed_late = observation.state == "LATE_POSSIBLE" or (
            is_completion and (observation.utc >= deadline or observation.monotonic >= monotonic_deadline)
        )
        saved = retain_late(observation) if observed_late else write_evidence(observation)
        if not saved:
            raise ValueError("native event evidence readback uncertain")
        if press_receipt:
            press_receipt_verified.set()

    def observe(observation: NativeEventEvidence) -> None:
        nonlocal active_observations, evidence_failed
        with observation_gate:
            if observations_closed and not (commits or late_possible):
                raise ValueError("dispatch observations are closed; reconcile read-only")
            active_observations += 1
        try:
            retain_observation(observation)
        except Exception:
            with observation_gate:
                evidence_failed = True
            raise
        finally:
            with observation_gate:
                active_observations -= 1
                if not active_observations:
                    observation_gate.notify_all()

    dispatch_failed = False

    def shutdown_time_left() -> float:
        return max(0.0, shutdown_deadline - monotonic())

    def finish_unknown(reason: str | None = None, *, hold: bool = False) -> NativeDispatchOutcome:
        with observation_gate:
            edge = next(reversed(commits), None)
            commit_id, reading = commits[edge] if edge is not None else (None, last)
            seen_late = late_possible
        if reason == "LATE_POSSIBLE" and not seen_late:
            retain_late(NativeEventEvidence(
                edge or last_event, reason, reading.utc, reading.monotonic, frame_id, commit_id=commit_id,
            ))
        elif edge is not None or hold or seen_late:
            state = "LATE_POSSIBLE" if seen_late else "DISPATCH_UNCERTAIN"
            request_day_hold(NativeEventEvidence(
                edge or last_event, state, reading.utc, reading.monotonic, frame_id, commit_id=commit_id,
            ))
        with observation_gate:
            write_deadline = hold_deadline
        if write_deadline is not None:
            hold_finished.wait(timeout=max(0.0, write_deadline - monotonic()))
        return finish("UNKNOWN", reason)

    def can_resolve_commit() -> bool:
        with observation_gate:
            return (
                not active_observations
                and not (late_possible or near_cutoff or evidence_failed or journal_unresolved)
                and hold_deadline is None
                and not any(item.state == "GUARD_BLOCKED" for item in events)
            )

    def terminal_completion() -> tuple[NativeEventEvidence, ...]:
        with observation_gate:
            if not can_resolve_commit() or commits.keys() != {"press", "release"}:
                return ()
            receipts = tuple(events)
        for edge, (commit_id, reading) in commits.items():
            monotonic_deadline = min(
                initial.monotonic + (deadline - initial.utc),
                reading.monotonic + (deadline - reading.utc),
            )
            completion = {
                item.state: item
                for item in receipts
                if item.state in _COMPLETION_OBSERVATIONS
                and item.event == edge and item.commit_id == commit_id and item.frame_id == frame_id
                and item.utc is not None and reading.utc <= item.utc < deadline
                and item.monotonic is not None and reading.monotonic <= item.monotonic < monotonic_deadline
            }
            if completion.keys() == _COMPLETION_OBSERVATIONS:
                return tuple(completion.values())
        return ()

    def resolve_completed_commit(completion: tuple[NativeEventEvidence, ...]) -> bool:
        if not callable(resolve_day):
            return False
        write_deadline = monotonic() + _HOLD_TIMEOUT_SECONDS
        release_id, _ = commits["release"]
        claimed = verified = False

        def claim_resolution() -> bool:
            nonlocal claimed
            with observation_gate:
                if claimed or monotonic() >= write_deadline or not can_resolve_commit():
                    return False
                claimed = True
                return True

        def resolve() -> None:
            nonlocal verified
            try:
                result = resolve_day(
                    day, handoff.intent_id, release_id, completion, claim_resolution, write_deadline,
                )
            except Exception:
                return
            verified = result is None and claimed and monotonic() < write_deadline

        return wait_for_write(resolve, max(0.0, write_deadline - monotonic())) and verified

    try:
        observed = transport.dispatch(handoff, target, authorize, observe)
    except Exception:
        observed = NativeEventState.UNKNOWN
        dispatch_failed = True
    finally:
        # Revoke new edges first. An already admitted edge can still supply
        # evidence while it drains, including evidence after a lost ACK.
        shutdown_deadline = monotonic() + _SHUTDOWN_TIMEOUT_SECONDS
        with observation_gate:
            authorization_closed = True
        edge_drained = edge_lock.acquire(timeout=shutdown_time_left())
        if edge_drained:
            edge_lock.release()
        with observation_gate:
            observations_closed = True
            observations_drained = observation_gate.wait_for(
                lambda: active_observations == 0, timeout=shutdown_time_left(),
            )
    if not edge_drained or not observations_drained:
        # An unfinished observation can still establish that this day needs a hold.
        reason = "LATE_POSSIBLE" if observed is NativeEventState.LATE_POSSIBLE else "DISPATCH_DRAIN_TIMEOUT"
        return finish_unknown(reason, hold=not observations_drained)

    if observed is NativeEventState.LATE_POSSIBLE:
        return finish_unknown("LATE_POSSIBLE")

    final_state = None
    if dispatch_failed:
        final_state = "DISPATCH_UNCERTAIN"
    elif observed is NativeEventState.NEAR_CUTOFF and not near_cutoff:
        final_state = "NEAR_CUTOFF_UNVERIFIED"

    if final_state is not None:
        def retain_final_evidence() -> None:
            reading = _read_clock(clock)
            evidence = NativeEventEvidence(
                last_event, final_state, reading.utc if reading else None,
                reading.monotonic if reading else None, frame_id,
            )
            write_evidence(evidence)

        # A stalled final journal or hold write must also respect the drain budget.
        if not wait_for_write(retain_final_evidence, shutdown_time_left()):
            return finish_unknown("DISPATCH_DRAIN_TIMEOUT")
        reason = "NEAR_CUTOFF" if final_state == "NEAR_CUTOFF_UNVERIFIED" else final_state
        return finish_unknown(reason)

    if observed is NativeEventState.PAIR:
        completion = terminal_completion()
        if completion:
            if resolve_completed_commit(completion):
                with observation_gate:
                    if can_resolve_commit():
                        return finish("UNKNOWN", "ON_TIME_COMPLETION_VERIFIED")
            return finish_unknown("DAY_RESOLUTION_UNRESOLVED")

    if observed is NativeEventState.NO_PRESS:
        with observation_gate:
            activity = {item.state for item in events} & _OBSERVATIONS
        if activity & _COMPLETION_OBSERVATIONS:
            return finish_unknown("COMPLETION_WITH_NO_PRESS")
        if activity:
            return finish_unknown("EDGE_OBSERVED_WITH_NO_PRESS")
        if not (press_possible or near_cutoff or late_possible or evidence_failed or journal_unresolved):
            return finish(0)
    return finish_unknown()
