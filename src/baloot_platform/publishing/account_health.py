"""Fail-closed, read-only account-health checkpoints for a validated slot."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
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
_ERROR_CLASS = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,79}")
ErrorClass = Annotated[
    str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,79}$", max_length=80)
]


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


class _ObservationEnvelope(_Record):
    checkpoint: Checkpoint
    handoff_sha256: Sha256
    policy_sha256: Sha256
    observed_at: UTCInstant
    sources: tuple[object, ...] | list[object] = ()
    upload: object = None
    readiness: object = None


class Observation(_ObservationEnvelope):
    sources: tuple[SourceRead, ...]
    upload: UploadDocument | None
    readiness: Readiness


class ObservationPort(Protocol):
    def __call__(
        self, handoff: SlotHandoff, checkpoint: Checkpoint, *, deadline: datetime
    ) -> Observation | Mapping[str, object]:
        """Read once within the deadline and report all markers, including unknown ones.

        A partial result can supply its readings separately for validation by the guard.
        An exception from the adapter becomes a durable unreadable hold.
        """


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
    observation_error_classes: tuple[ErrorClass, ...] = ()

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


class _CheckpointInProgress(_Record):
    checkpoint: Checkpoint
    handoff_sha256: Sha256
    started_at: UTCInstant


class HealthState(_Record):
    schema_version: VersionOne = 1
    revision: Annotated[int, Field(ge=0)]
    account_sha256: Sha256
    active_hold: _ActiveHold | None = None
    clearances: tuple[_Clearance, ...] = ()
    admission: _Admission | None = None
    needs_recovery: bool = False
    in_progress: _CheckpointInProgress | None = None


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

    @property
    def _pending(self) -> Path:
        return self.path.with_suffix(".pending")

    def load(self) -> tuple[int, HealthState | None]:
        pin = self.witness.read()
        if pin is None:
            return 0, None
        staged = self._load_pinned(self._pending, pin)
        if staged is not None:
            self._promote_pending()
            return pin.revision, staged
        current = self._load_pinned(self.path, pin)
        if current is not None and self._pending.exists():
            # Keep witnessed alert work. An unwitnessed successor could also
            # contain new warning evidence, so it precludes clearance.
            current = current.model_copy(update={"needs_recovery": True})
        return pin.revision, current

    def _load_pinned(self, path: Path, pin: StatePin) -> HealthState | None:
        try:
            data = path.read_bytes()
            if _digest(data) == pin.sha256:
                state = HealthState.model_validate_json(data)
                if (
                    state.revision == pin.revision
                    and state.account_sha256 == self.account_sha256
                ):
                    return state
        except (OSError, ValidationError):
            return None
        return None

    def _promote_pending(self) -> None:
        os.replace(self._pending, self.path)
        self.sync_directory(self.path.parent)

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
            os.replace(temporary, self._pending)
            self.sync_directory(self.path.parent)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        # Until the witness advances, the canonical file still holds the last
        # witnessed record, including its original pending alert.
        self.witness.commit(StatePin(revision=state.revision, sha256=_digest(data)))
        self._promote_pending()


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
    except Exception:
        return False


_SOURCE_LIMITS = {Source.STUDIO: 30, Source.FYF: 3}


@dataclass
class _ReadResult:
    reasons: set[Reason]
    signals: set[Signal] = field(default_factory=set)
    error_classes: set[str] = field(default_factory=set)
    admission: _Admission | None = None


def _observer_error_class(error: Exception) -> str:
    name = type(error).__name__
    return name if _ERROR_CLASS.fullmatch(name) else "UnknownObserverError"


def _observer_failure(error: Exception) -> _ReadResult:
    return _ReadResult(
        {Reason.UNREADABLE}, error_classes={_observer_error_class(error)}
    )


def _classify(
    observation: _ObservationEnvelope,
    handoff: SlotHandoff,
    binding: CheckpointBinding,
    policy: HealthPolicy,
    required: set[Source],
) -> _ReadResult:
    result = _ReadResult(set())
    rules = {(row.source, row.marker_sha256): row.kind for row in policy.classifier}
    seen: set[Source] = set()
    for payload in observation.sources:
        try:
            reading = SourceRead.model_validate(payload)
        except ValidationError as error:
            result.reasons.add(Reason.UNREADABLE)
            result.error_classes.add(_observer_error_class(error))
            continue
        source = reading.source
        if source not in required or source in seen:
            result.reasons.add(Reason.UNCLASSIFIED)
        seen.add(source)
        if reading.binding.account_sha256 != handoff.account_binding_sha256:
            result.reasons.add(Reason.WRONG_ACCOUNT)
            continue
        if reading.binding.session_sha256 != binding.session_sha256:
            result.reasons.add(Reason.UNREADABLE)
            continue
        if reading.binding.locale != policy.locale:
            result.reasons.add(Reason.UNCLASSIFIED)
            continue
        expected = min(
            reading.available_count, _SOURCE_LIMITS.get(source, reading.available_count)
        )
        if (
            not reading.complete
            or len(reading.items) != expected
            or len({item.identity_sha256 for item in reading.items}) != expected
        ):
            result.reasons.add(Reason.UNREADABLE)
        # A partial read may still contain an observed, account-bound warning.
        for item in reading.items:
            if len(set(item.marker_sha256s)) != len(item.marker_sha256s):
                result.reasons.add(Reason.UNCLASSIFIED)
            for marker in item.marker_sha256s:
                kind = rules.get((source, marker))
                if kind is None:
                    result.reasons.add(Reason.UNCLASSIFIED)
                    kind = SignalKind.UNKNOWN
                if kind != SignalKind.NEUTRAL:
                    result.signals.add(
                        Signal(
                            source=source,
                            item_sha256=item.identity_sha256,
                            marker_sha256=marker,
                            kind=kind,
                        )
                    )
    if required - seen:
        result.reasons.add(Reason.UNREADABLE)
    try:
        upload = (
            UploadDocument.model_validate(observation.upload)
            if observation.upload is not None
            else None
        )
    except ValidationError:
        upload = None
    if upload != binding.upload:
        result.reasons.add(Reason.UNCOMMITTED)
    if not isinstance(observation.readiness, Readiness):
        result.reasons.add(Reason.UNREADABLE)
    elif observation.readiness != Readiness.READY:
        result.reasons.add(Reason(observation.readiness))
    return result


def _read(
    handoff: SlotHandoff,
    checkpoint: Checkpoint,
    binding: CheckpointBinding,
    policy: HealthPolicy,
    observe: ObservationPort,
    clock: Callable[[], datetime],
    admission: _Admission | None,
) -> _ReadResult:
    started = _require_utc(clock())
    digest = health_handoff_sha256(handoff)
    slot = parse_utc(handoff.slot_utc)
    cutoff = parse_utc(handoff.deadline_utc)
    deadline = started + timedelta(seconds=policy.full_read_budget_seconds)
    required = set(Source)
    if binding.policy_sha256 != policy.sha256:
        return _ReadResult({Reason.UNREADABLE})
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
            return _ReadResult({Reason.ADMISSION_UNVERIFIED})
    if checkpoint == Checkpoint.BEFORE_SUBMIT:
        assert admission is not None
        if not slot <= started < cutoff or admission.before_submit_at is not None:
            return _ReadResult({Reason.SLOW})
        deadline = min(
            cutoff,
            started + timedelta(seconds=policy.submit_read_budget_seconds),
            admission.started_at + timedelta(seconds=policy.admission_max_age_seconds),
        )
        required = {Source.UPLOAD}
        if deadline <= started:
            return _ReadResult({Reason.ADMISSION_UNVERIFIED})
    elif checkpoint == Checkpoint.ADMISSION:
        deadline = min(cutoff, deadline)
        if deadline <= started:
            return _ReadResult({Reason.SLOW})

    try:
        payload = observe(handoff, checkpoint, deadline=deadline)
        if isinstance(payload, Observation):
            payload = {
                name: getattr(payload, name)
                for name in _ObservationEnvelope.model_fields
            }
        observation = _ObservationEnvelope.model_validate(payload)
    except Exception as error:
        return _observer_failure(error)
    ended = _require_utc(clock())
    if (
        observation.checkpoint != checkpoint
        or observation.handoff_sha256 != digest
        or observation.policy_sha256 != binding.policy_sha256
        or not started <= observation.observed_at <= ended
    ):
        return _ReadResult({Reason.UNREADABLE})
    result = _classify(observation, handoff, binding, policy, required)
    if ended >= deadline:
        result.reasons.add(Reason.SLOW)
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
    result.admission = admission
    return result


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
    except Exception:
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
    result: _ReadResult,
    clearances: tuple[_Clearance, ...],
    now: datetime,
) -> HealthState:
    hold = Hold(
        account_sha256=state.account_sha256,
        generation=state.revision + 1,
        detected_at=now,
        reasons=tuple(sorted(result.reasons)),
        signals=tuple(sorted(result.signals, key=_record_digest)),
        observation_error_classes=tuple(sorted(result.error_classes)),
    )
    return _save(
        transaction,
        state,
        active_hold=_ActiveHold(hold=hold, retry_at=now),
        clearances=clearances,
        admission=None,
        in_progress=None,
    )


def _unfinished_checkpoint(
    state: HealthState, handoff: SlotHandoff, checkpoint: Checkpoint
) -> bool:
    pending = state.in_progress
    if pending is None:
        return False
    admission = state.admission
    # Only a verified acknowledgement of this same attempt can continue a
    # witnessed ready checkpoint. A fresh admission must recover first.
    return not (
        checkpoint == Checkpoint.AFTER_ACK
        and pending.checkpoint == Checkpoint.BEFORE_SUBMIT
        and pending.handoff_sha256 == health_handoff_sha256(handoff)
        and admission is not None
        and admission.handoff_sha256 == pending.handoff_sha256
        and admission.before_submit_at is not None
        and admission.before_submit_at >= pending.started_at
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
    """Check one checkpoint. Call AFTER_ACK only after verified acknowledgement.

    A caller must treat a custody exception as a refusal. The guard has no write
    capability on the publishing surface and no launch or reload operation.
    """
    account = handoff.account_binding_sha256
    with state(account) as transaction:
        revision, current = transaction.load()
        if current is not None and (
            current.account_sha256 != account or current.revision != revision
        ):
            current = None
        recovered = (
            current is None
            or current.needs_recovery
            or _unfinished_checkpoint(current, handoff, checkpoint)
            or any(
                grant.hold.account_sha256 != account
                or not _acknowledged(
                    grant.hold, grant.acknowledgement, policy, verify_signature
                )
                for grant in current.clearances
            )
        )
        if recovered:
            findings = _ReadResult({Reason.STATE_UNVERIFIED})
            if current is not None and current.active_hold is not None:
                # Failure to reverify the baseline cannot erase a witnessed alert job.
                current = _deliver(
                    transaction, current, current.active_hold, policy, alert, clock
                )
                previous = current.active_hold
                assert previous is not None
                if previous.receipt is None:
                    return HealthDecision(
                        checkpoint, previous.hold, previous.alert_status
                    )
                findings.reasons.update(previous.hold.reasons)
                findings.signals.update(previous.hold.signals)
                findings.error_classes.update(previous.hold.observation_error_classes)
            current = HealthState(
                revision=current.revision if current is not None else revision,
                account_sha256=account,
            )
            current = _new_hold(
                transaction,
                current,
                findings,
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

        # A failure writing the result cannot restore the clearance that
        # preceded an observation. Witness the checkpoint before the read.
        current = _save(
            transaction,
            current,
            in_progress=_CheckpointInProgress(
                checkpoint=checkpoint,
                handoff_sha256=health_handoff_sha256(handoff),
                started_at=_require_utc(clock()),
            ),
        )
        findings = _read(
            handoff, checkpoint, binding, policy, observe, clock, current.admission
        )
        clearances = current.clearances
        if active is not None and findings.reasons:
            # Preserve unresolved risks while reads are failing, including warnings
            # conclusively seen on otherwise incomplete sources.
            findings.reasons.update(active.hold.reasons)
            findings.signals.update(active.hold.signals)
            findings.error_classes.update(active.hold.observation_error_classes)
        elif active is not None:
            assert acknowledgement is not None
            clearances += (
                _Clearance(hold=active.hold, acknowledgement=acknowledgement),
            )

        baseline = {
            _record_digest(signal)
            for grant in clearances
            for signal in grant.hold.signals
            if signal.kind != SignalKind.UNKNOWN
        }
        findings.signals = {
            signal
            for signal in findings.signals
            if _record_digest(signal) not in baseline
        }
        if findings.signals:
            findings.reasons.add(Reason.SIGNAL)
        if not findings.reasons:
            admission = findings.admission
            current = _save(
                transaction,
                current,
                active_hold=None,
                clearances=clearances,
                admission=admission,
                # Keep the ready checkpoint open through the final clock check
                # and until its exact acknowledgement. An interrupted HOLD write
                # then leaves a witnessed marker even before staging begins.
                in_progress=current.in_progress
                if checkpoint == Checkpoint.BEFORE_SUBMIT
                else None,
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
            findings.reasons.add(Reason.SLOW)

        if (
            active is None
            or findings.reasons != set(active.hold.reasons)
            or findings.signals != set(active.hold.signals)
            or findings.error_classes != set(active.hold.observation_error_classes)
        ):
            current = _new_hold(
                transaction,
                current,
                findings,
                clearances,
                _require_utc(clock()),
            )
            active = current.active_hold
            assert active is not None
            current = _deliver(transaction, current, active, policy, alert, clock)
        elif current.in_progress is not None:
            current = _save(transaction, current, in_progress=None)
        active = current.active_hold
        assert active is not None
        return HealthDecision(checkpoint, active.hold, active.alert_status)


class CancellationState(StrEnum):
    NEW = "NEW"
    UNKNOWN = "UNKNOWN"
    CANCELLED = "CANCELLED"


class CancellationIntents(Protocol):
    def claim(self, item_sha256: str, hold_sha256: str) -> CancellationState:
        """Atomically persist UNKNOWN once per item, returning NEW for its first claim."""

    def confirm(self, item_sha256: str) -> None:
        """Durably mark a verified cancellation."""


def cancel_pending_on_hold(
    decision: HealthDecision,
    pending: tuple[str, ...],
    *,
    intents: CancellationIntents,
    cancel: Callable[[str], bool | None],
    read_cancelled: Callable[[str], bool | None],
) -> dict[str, CancellationState]:
    """Exercise the scheduling variant through injected ports.

    The immediate-action caller has no scheduling ports. A claimed intent with an
    uncertain outcome can only enter read-only reconciliation on re-entry.
    """
    if decision.hold is None:
        return {}
    outcomes: dict[str, CancellationState] = {}
    for item in dict.fromkeys(pending):
        status = intents.claim(item, decision.hold.sha256)
        if status == CancellationState.CANCELLED:
            outcomes[item] = status
            continue
        confirmed = False
        if status == CancellationState.NEW:
            try:
                confirmed = cancel(item) is True
            except Exception:
                pass  # The transport may have emitted the cancellation before failing.
        if not confirmed:
            try:
                confirmed = read_cancelled(item) is True
            except Exception:
                pass  # Leave the intent UNKNOWN until a verified readback.
        if confirmed:
            intents.confirm(item)
        outcomes[item] = (
            CancellationState.CANCELLED if confirmed else CancellationState.UNKNOWN
        )
    return outcomes
