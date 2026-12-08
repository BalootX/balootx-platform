"""Fail-closed, read-only account-health checkpoints for a validated slot."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Callable
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Protocol

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
)

from .contracts import SlotHandoff, parse_utc


Sha256 = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$", min_length=64, max_length=64)]
Seconds = Annotated[int, Field(gt=0)]
VersionOne = Annotated[int, Field(ge=1, le=1)]


def _require_utc(value: datetime) -> datetime:
    if value.utcoffset() != timedelta(0):
        raise ValueError("An account-health instant must be UTC")
    return value


UTCInstant = Annotated[AwareDatetime, AfterValidator(_require_utc)]
ALERT_WINDOW = timedelta(seconds=300)


class _Record(BaseModel):
    model_config = ConfigDict(
        strict=True, frozen=True, extra="forbid", revalidate_instances="always"
    )


class Checkpoint(StrEnum):
    ADMISSION = "ADMISSION"
    BEFORE_SUBMIT = "BEFORE_SUBMIT"
    AFTER_ACK = "AFTER_ACK"


class Source(StrEnum):
    STUDIO = "STUDIO"
    PROFILE = "PROFILE"
    NOTIFICATIONS = "NOTIFICATIONS"
    UPLOAD = "UPLOAD"
    FYF = "FYF"


class SignalKind(StrEnum):
    NEUTRAL = "NEUTRAL"
    REACH = "REACH"
    UNDER_REVIEW = "UNDER_REVIEW"
    VIOLATION = "VIOLATION"
    STRIKE = "STRIKE"
    REMOVAL = "REMOVAL"
    RESTRICTION = "RESTRICTION"
    NEAR_BAN = "NEAR_BAN"
    UNKNOWN = "UNKNOWN"


class Reason(StrEnum):
    SIGNAL = "SIGNAL"
    UNREADABLE = "UNREADABLE"
    UNCLASSIFIED = "UNCLASSIFIED"
    ADMISSION_UNVERIFIED = "ADMISSION_UNVERIFIED"
    STATE_UNVERIFIED = "STATE_UNVERIFIED"
    BLANK = "BLANK"
    SLOW = "SLOW"
    WRONG_ACCOUNT = "WRONG_ACCOUNT"
    UNCOMMITTED = "UNCOMMITTED"
    INACCESSIBLE = "INACCESSIBLE"
    OWNER_PROMPT = "OWNER_PROMPT"
    UPLOAD_UNREADY = "UPLOAD_UNREADY"


class Readiness(StrEnum):
    READY = "READY"
    BLANK = Reason.BLANK
    SLOW = Reason.SLOW
    INACCESSIBLE = Reason.INACCESSIBLE
    OWNER_PROMPT = Reason.OWNER_PROMPT
    UPLOAD_UNREADY = Reason.UPLOAD_UNREADY


class Role(StrEnum):
    MASTER = "MASTER"
    OWNER = "OWNER"


class ClassifierRule(_Record):
    source: Source
    marker_sha256: Sha256
    kind: SignalKind


class Signer(_Record):
    identity_sha256: Sha256
    role: Role


class HealthPolicy(_Record):
    """Independently pinned configuration. Marker rules are exact, per source."""

    schema_version: VersionOne = 1
    locale: Annotated[str, Field(min_length=1)]
    admission_max_age_seconds: Seconds
    full_read_budget_seconds: Seconds
    submit_read_budget_seconds: Seconds
    alert_attempt_seconds: Annotated[int, Field(gt=0, le=300)]
    alert_retry_seconds: Seconds
    classifier: tuple[ClassifierRule, ...]
    signers: tuple[Signer, ...]

    def model_post_init(self, _context: object) -> None:
        keys = {(rule.source, rule.marker_sha256) for rule in self.classifier}
        if len(keys) != len(self.classifier):
            raise ValueError("Duplicate account-health classifier row")
        if any(row.kind == SignalKind.UNKNOWN for row in self.classifier):
            raise ValueError("UNKNOWN is reserved for unmapped markers")
        if len({signer.identity_sha256 for signer in self.signers}) != len(
            self.signers
        ):
            raise ValueError("Duplicate account-health signer")
        if {signer.role for signer in self.signers} != set(Role):
            raise ValueError("Account-health policy requires both clearance roles")

    @property
    def sha256(self) -> str:
        return _record_digest(self)


class ReadBinding(_Record):
    account_sha256: Sha256
    session_sha256: Sha256
    locale: Annotated[str, Field(min_length=1)]


class UploadDocument(_Record):
    tab_sha256: Sha256
    document_sha256: Sha256


class CheckpointBinding(_Record):
    """Trusted caller pins for the owned session and current committed upload document."""

    session_sha256: Sha256
    policy_sha256: Sha256
    upload: UploadDocument


class ItemRead(_Record):
    identity_sha256: Sha256
    marker_sha256s: tuple[Sha256, ...] = ()


class SourceRead(_Record):
    source: Source
    binding: ReadBinding
    complete: bool
    available_count: Annotated[int, Field(ge=0)]
    items: tuple[ItemRead, ...]


class Observation(_Record):
    checkpoint: Checkpoint
    handoff_sha256: Sha256
    policy_sha256: Sha256
    observed_at: UTCInstant
    sources: tuple[SourceRead, ...]
    upload: UploadDocument | None
    readiness: Readiness


class ObservationPort(Protocol):
    def __call__(
        self, handoff: SlotHandoff, checkpoint: Checkpoint, *, deadline: datetime
    ) -> Observation:
        """Read once within the deadline. Report all markers, including unknown ones."""


class Signal(_Record):
    source: Source
    item_sha256: Sha256
    marker_sha256: Sha256
    kind: SignalKind


class Hold(_Record):
    account_sha256: Sha256
    generation: Seconds
    detected_at: UTCInstant
    reasons: tuple[Reason, ...]
    signals: tuple[Signal, ...]

    @property
    def sha256(self) -> str:
        return _record_digest(self)

    @property
    def required_role(self) -> Role:
        master_reasons = {
            Reason.SIGNAL,
            Reason.UNREADABLE,
            Reason.ADMISSION_UNVERIFIED,
            Reason.BLANK,
            Reason.SLOW,
            Reason.WRONG_ACCOUNT,
            Reason.UNCOMMITTED,
            Reason.INACCESSIBLE,
            Reason.OWNER_PROMPT,
            Reason.UPLOAD_UNREADY,
        }
        if set(self.reasons) <= master_reasons and all(
            signal.kind == SignalKind.REACH for signal in self.signals
        ):
            return Role.MASTER
        return Role.OWNER


class Acknowledgement(_Record):
    hold_sha256: Sha256
    account_sha256: Sha256
    generation: Seconds
    role: Role
    signer_sha256: Sha256
    signature: Annotated[str, Field(min_length=1)]

    def signed_payload(self) -> bytes:
        return b"balootx/account-health/ack/v1\n" + _canonical(
            self.model_dump(mode="json", exclude={"signature"})
        )


class VerifySignature(Protocol):
    def __call__(self, signer_sha256: str, message: bytes, signature: str) -> bool:
        """Verify with the independently trusted key for this signer."""


class AlertReceipt(_Record):
    hold_sha256: Sha256
    received_at: UTCInstant


class AlertPort(Protocol):
    def __call__(self, hold: Hold, *, deadline: datetime) -> AlertReceipt | None:
        """Reconcile or deliver by hold digest and return the first verified receipt."""


class AlertStatus(StrEnum):
    PENDING = "PENDING"
    ON_TIME = "ON_TIME"
    LATE = "LATE"


class _ActiveHold(_Record):
    hold: Hold
    retry_at: UTCInstant
    receipt: AlertReceipt | None = None

    @property
    def alert_status(self) -> AlertStatus:
        if self.receipt is None:
            return AlertStatus.PENDING
        if self.receipt.received_at <= self.hold.detected_at + ALERT_WINDOW:
            return AlertStatus.ON_TIME
        return AlertStatus.LATE


class _Clearance(_Record):
    hold: Hold
    acknowledgement: Acknowledgement


class _Admission(_Record):
    handoff_sha256: Sha256
    binding: CheckpointBinding
    started_at: UTCInstant
    completed_at: UTCInstant
    before_submit_at: UTCInstant | None = None


class HealthState(_Record):
    schema_version: VersionOne = 1
    revision: Annotated[int, Field(ge=0)]
    account_sha256: Sha256
    active_hold: _ActiveHold | None = None
    clearances: tuple[_Clearance, ...] = ()
    admission: _Admission | None = None


@dataclass(frozen=True)
class HealthDecision:
    checkpoint: Checkpoint
    hold: Hold | None = None
    alert_status: AlertStatus | None = None

    @property
    def clear(self) -> bool:
        return self.hold is None


class DurabilityError(RuntimeError):
    """The caller must refuse launch when the durable decision cannot be confirmed."""


class StateTransaction(Protocol):
    def load(self) -> tuple[int, HealthState | None]:
        """Return the trusted latest revision and state. Missing or invalid state is None."""

    def save(self, state: HealthState) -> None:
        """Durably commit the next revision before returning."""


class StatePort(Protocol):
    def __call__(self, account_sha256: str) -> AbstractContextManager[StateTransaction]:
        """Serialize reads and writes for the account, including across processes."""


class StatePin(_Record):
    revision: Seconds
    sha256: Sha256


class StateWitness(Protocol):
    """Independent rollback-resistant custody for one account, held exclusively."""

    def read(self) -> StatePin | None: ...

    def commit(self, pin: StatePin) -> None: ...


class FileHealthStore:
    """File-backed state with an independent, serialized revision and digest witness."""

    def __init__(
        self,
        root: Path,
        witness: Callable[[str], AbstractContextManager[StateWitness]],
        *,
        sync_directory: Callable[[Path], None] | None = None,
    ) -> None:
        self._root = root
        self._witness = witness
        self._sync_directory = sync_directory or _fsync_directory

    @contextmanager
    def __call__(self, account_sha256: str):
        # Never use a caller value as a path before validating the account digest.
        if len(account_sha256) != 64 or set(account_sha256) - set("0123456789abcdef"):
            raise DurabilityError("Invalid account-health state key")
        try:
            with self._witness(account_sha256) as witness:
                yield _FileTransaction(
                    self._root / f"{account_sha256}.json",
                    account_sha256,
                    witness,
                    self._sync_directory,
                )
        except (OSError, ValidationError) as error:
            raise DurabilityError("Account-health custody unavailable") from error


@dataclass
class _FileTransaction:
    path: Path
    account_sha256: str
    witness: StateWitness
    sync_directory: Callable[[Path], None]

    def load(self) -> tuple[int, HealthState | None]:
        pin = self.witness.read()
        if pin is None:
            return 0, None
        try:
            data = self.path.read_bytes()
            if _digest(data) == pin.sha256:
                state = HealthState.model_validate_json(data)
                if (
                    state.revision == pin.revision
                    and state.account_sha256 == self.account_sha256
                ):
                    return pin.revision, state
        except (OSError, ValidationError):
            pass  # The next revision records STATE_UNVERIFIED against the intact witness.
        return pin.revision, None

    def save(self, state: HealthState) -> None:
        current = self.witness.read()
        if (
            state.revision != (current.revision if current else 0) + 1
            or state.account_sha256 != self.account_sha256
        ):
            raise DurabilityError("Account-health revision or account changed")
        data = _canonical(state.model_dump(mode="json"))
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=self.path.parent, delete=False
            ) as stream:
                temporary = Path(stream.name)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            self.sync_directory(self.path.parent)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        # A crash between file and witness commits leaves a mismatch and forces recovery HOLD.
        self.witness.commit(StatePin(revision=state.revision, sha256=_digest(data)))


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _record_digest(record: _Record) -> str:
    return _digest(_canonical(record.model_dump(mode="json")))


def health_handoff_sha256(handoff: SlotHandoff) -> str:
    """The observation envelope joins to every field of the validated handoff."""
    return _digest(handoff.to_json())


def _acknowledged(
    hold: Hold,
    ack: Acknowledgement,
    policy: HealthPolicy,
    verify: VerifySignature,
) -> bool:
    permitted = ack.role == Role.OWNER or hold.required_role == Role.MASTER
    if (
        not permitted
        or ack.hold_sha256 != hold.sha256
        or ack.generation != hold.generation
        or ack.account_sha256 != hold.account_sha256
        or not any(
            signer.identity_sha256 == ack.signer_sha256 and signer.role == ack.role
            for signer in policy.signers
        )
    ):
        return False
    try:
        return verify(ack.signer_sha256, ack.signed_payload(), ack.signature) is True
    except OSError:
        return False


_SOURCE_LIMITS = {Source.STUDIO: 30, Source.FYF: 3}


def _classify(
    observation: Observation,
    handoff: SlotHandoff,
    binding: CheckpointBinding,
    policy: HealthPolicy,
    required: set[Source],
) -> tuple[set[Reason], set[Signal]]:
    reasons: set[Reason] = set()
    signals: set[Signal] = set()
    rules = {(row.source, row.marker_sha256): row.kind for row in policy.classifier}
    seen: set[Source] = set()
    for reading in observation.sources:
        source = reading.source
        if source not in required or source in seen:
            reasons.add(Reason.UNCLASSIFIED)
        seen.add(source)
        if reading.binding.account_sha256 != handoff.account_binding_sha256:
            reasons.add(Reason.WRONG_ACCOUNT)
            continue
        if reading.binding.session_sha256 != binding.session_sha256:
            reasons.add(Reason.UNREADABLE)
            continue
        if reading.binding.locale != policy.locale:
            reasons.add(Reason.UNCLASSIFIED)
            continue
        expected = min(
            reading.available_count, _SOURCE_LIMITS.get(source, reading.available_count)
        )
        if (
            not reading.complete
            or len(reading.items) != expected
            or len({item.identity_sha256 for item in reading.items}) != expected
        ):
            reasons.add(Reason.UNREADABLE)
        # A partial read may still contain an observed, account-bound warning.
        for item in reading.items:
            if len(set(item.marker_sha256s)) != len(item.marker_sha256s):
                reasons.add(Reason.UNCLASSIFIED)
            for marker in item.marker_sha256s:
                kind = rules.get((source, marker))
                if kind is None:
                    reasons.add(Reason.UNCLASSIFIED)
                    kind = SignalKind.UNKNOWN
                if kind != SignalKind.NEUTRAL:
                    signals.add(
                        Signal(
                            source=source,
                            item_sha256=item.identity_sha256,
                            marker_sha256=marker,
                            kind=kind,
                        )
                    )
    if required - seen:
        reasons.add(Reason.UNREADABLE)
    if observation.upload != binding.upload:
        reasons.add(Reason.UNCOMMITTED)
    if observation.readiness != Readiness.READY:
        reasons.add(Reason(observation.readiness))
    return reasons, signals


def _read(
    handoff: SlotHandoff,
    checkpoint: Checkpoint,
    binding: CheckpointBinding,
    policy: HealthPolicy,
    observe: ObservationPort,
    clock: Callable[[], datetime],
    admission: _Admission | None,
) -> tuple[set[Reason], set[Signal], _Admission | None]:
    started = _require_utc(clock())
    digest = health_handoff_sha256(handoff)
    slot = parse_utc(handoff.slot_utc)
    cutoff = parse_utc(handoff.deadline_utc)
    deadline = started + timedelta(seconds=policy.full_read_budget_seconds)
    required = set(Source)
    if binding.policy_sha256 != policy.sha256:
        return {Reason.UNREADABLE}, set(), None
    if checkpoint in (Checkpoint.BEFORE_SUBMIT, Checkpoint.AFTER_ACK):
        if (
            admission is None
            or admission.handoff_sha256 != digest
            or admission.binding.session_sha256 != binding.session_sha256
            or admission.binding.policy_sha256 != binding.policy_sha256
            or admission.binding.upload.tab_sha256 != binding.upload.tab_sha256
            or started < admission.completed_at
            or (
                checkpoint == Checkpoint.AFTER_ACK
                and (
                    admission.before_submit_at is None
                    or started < admission.before_submit_at
                )
            )
        ):
            return {Reason.ADMISSION_UNVERIFIED}, set(), None
    if checkpoint == Checkpoint.BEFORE_SUBMIT:
        assert admission is not None
        if not slot <= started < cutoff or admission.before_submit_at is not None:
            return {Reason.SLOW}, set(), None
        deadline = min(
            cutoff,
            started + timedelta(seconds=policy.submit_read_budget_seconds),
            admission.started_at + timedelta(seconds=policy.admission_max_age_seconds),
        )
        required = {Source.UPLOAD}
        if deadline <= started:
            return {Reason.ADMISSION_UNVERIFIED}, set(), None
    elif checkpoint == Checkpoint.ADMISSION:
        deadline = min(cutoff, deadline)
        if deadline <= started:
            return {Reason.SLOW}, set(), None

    try:
        observation = Observation.model_validate(
            observe(handoff, checkpoint, deadline=deadline)
        )
    except (OSError, ValidationError):
        return {Reason.UNREADABLE}, set(), None
    ended = _require_utc(clock())
    if (
        observation.checkpoint != checkpoint
        or observation.handoff_sha256 != digest
        or observation.policy_sha256 != binding.policy_sha256
        or not started <= observation.observed_at <= ended
    ):
        return {Reason.UNREADABLE}, set(), None
    reasons, signals = _classify(observation, handoff, binding, policy, required)
    if ended >= deadline:
        reasons.add(Reason.SLOW)
    if checkpoint == Checkpoint.ADMISSION:
        admission = _Admission(
            handoff_sha256=digest,
            binding=binding,
            started_at=started,
            completed_at=ended,
        )
    elif checkpoint == Checkpoint.BEFORE_SUBMIT:
        assert admission is not None
        admission = admission.model_copy(update={"before_submit_at": ended})
    else:
        admission = None
    return reasons, signals, admission


def _save(transaction: StateTransaction, state: HealthState, **changes) -> HealthState:
    updated = state.model_copy(update={"revision": state.revision + 1, **changes})
    transaction.save(updated)
    return updated


def _deliver(
    transaction: StateTransaction,
    state: HealthState,
    active: _ActiveHold,
    policy: HealthPolicy,
    alert: AlertPort,
    clock: Callable[[], datetime],
) -> HealthState:
    now = _require_utc(clock())
    if active.receipt is not None or now < active.retry_at:
        return state
    expires = active.hold.detected_at + ALERT_WINDOW
    deadline = now + timedelta(seconds=policy.alert_attempt_seconds)
    if now < expires:
        deadline = min(expires, deadline)
    try:
        raw_receipt = alert(active.hold, deadline=deadline)
        receipt = (
            AlertReceipt.model_validate(raw_receipt)
            if raw_receipt is not None
            else None
        )
    except (OSError, ValidationError):
        receipt = None
    now = _require_utc(clock())
    if receipt is not None and (
        receipt.hold_sha256 != active.hold.sha256
        or not active.hold.detected_at <= receipt.received_at <= now
    ):
        receipt = None
    return _save(
        transaction,
        state,
        active_hold=_ActiveHold(
            hold=active.hold,
            receipt=receipt,
            retry_at=now + timedelta(seconds=policy.alert_retry_seconds),
        ),
    )


def _new_hold(
    transaction: StateTransaction,
    state: HealthState,
    reasons: set[Reason],
    signals: set[Signal],
    clearances: tuple[_Clearance, ...],
    now: datetime,
) -> HealthState:
    hold = Hold(
        account_sha256=state.account_sha256,
        generation=state.revision + 1,
        detected_at=now,
        reasons=tuple(sorted(reasons)),
        signals=tuple(sorted(signals, key=_record_digest)),
    )
    return _save(
        transaction,
        state,
        active_hold=_ActiveHold(hold=hold, retry_at=now),
        clearances=clearances,
        admission=None,
    )


def check_account_health(
    handoff: SlotHandoff,
    checkpoint: Checkpoint,
    *,
    binding: CheckpointBinding,
    policy: HealthPolicy,
    observe: ObservationPort,
    state: StatePort,
    alert: AlertPort,
    verify_signature: VerifySignature,
    clock: Callable[[], datetime],
    acknowledgement: Acknowledgement | None = None,
) -> HealthDecision:
    """Check one checkpoint. A post-ack hold applies to future slot admissions.

    A caller must treat a custody exception as a refusal. The guard has no write
    capability on the publishing surface and no launch or reload operation.
    """
    account = handoff.account_binding_sha256
    with state(account) as transaction:
        revision, current = transaction.load()
        recovered = (
            current is None
            or current.account_sha256 != account
            or current.revision != revision
            or any(
                grant.hold.account_sha256 != account
                or not _acknowledged(
                    grant.hold, grant.acknowledgement, policy, verify_signature
                )
                for grant in current.clearances
            )
        )
        if recovered:
            # Revision zero never reaches the store. An empty installation also needs recovery.
            current = HealthState(revision=revision, account_sha256=account)
            current = _new_hold(
                transaction,
                current,
                {Reason.STATE_UNVERIFIED},
                set(),
                (),
                _require_utc(clock()),
            )
        active = current.active_hold
        if active is not None:
            current = _deliver(transaction, current, active, policy, alert, clock)
            active = current.active_hold
            assert active is not None
            if (
                recovered
                or checkpoint != Checkpoint.ADMISSION
                or active.receipt is None
                or acknowledgement is None
                or not _acknowledged(
                    active.hold, acknowledgement, policy, verify_signature
                )
            ):
                return HealthDecision(checkpoint, active.hold, active.alert_status)

        reasons, signals, admission = _read(
            handoff, checkpoint, binding, policy, observe, clock, current.admission
        )
        clearances = current.clearances
        if active is not None and reasons:
            # Preserve unresolved risks while reads are failing, including warnings
            # conclusively seen on otherwise incomplete sources.
            reasons.update(active.hold.reasons)
            signals.update(active.hold.signals)
        elif active is not None:
            assert acknowledgement is not None
            clearances += (
                _Clearance(hold=active.hold, acknowledgement=acknowledgement),
            )

        baseline = {
            _record_digest(signal)
            for grant in clearances
            for signal in grant.hold.signals
        }
        signals = {
            signal for signal in signals if _record_digest(signal) not in baseline
        }
        if signals:
            reasons.add(Reason.SIGNAL)
        if not reasons:
            current = _save(
                transaction,
                current,
                active_hold=None,
                clearances=clearances,
                admission=admission,
            )
            if checkpoint != Checkpoint.BEFORE_SUBMIT:
                return HealthDecision(checkpoint)
            assert admission is not None and admission.before_submit_at is not None
            now = _require_utc(clock())
            if (
                admission.before_submit_at
                <= now
                < min(
                    parse_utc(handoff.deadline_utc),
                    admission.started_at
                    + timedelta(seconds=policy.admission_max_age_seconds),
                )
            ):
                return HealthDecision(checkpoint)
            reasons.add(Reason.SLOW)

        if (
            active is None
            or reasons != set(active.hold.reasons)
            or signals != set(active.hold.signals)
        ):
            current = _new_hold(
                transaction,
                current,
                reasons,
                signals,
                clearances,
                _require_utc(clock()),
            )
            active = current.active_hold
            assert active is not None
            current = _deliver(transaction, current, active, policy, alert, clock)
        active = current.active_hold
        assert active is not None
        return HealthDecision(checkpoint, active.hold, active.alert_status)
