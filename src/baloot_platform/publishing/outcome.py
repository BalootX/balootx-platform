"""Durable per-slot receipts and the protected ledger handoff."""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from typing import Literal, Protocol

from baloot_platform.filesystem import acquire_file_lock

from .contracts import SlotHandoff, _SHA256, _unique_members, parse_utc


Status = Literal["CONFIRMED", "NOT_POSTED", "UNKNOWN"]
Record = Literal["intent", "terminal", "reconciliation", "withdrawal", "post-ack-health", "custody-attempt"]
_POST_ID = re.compile(r"[0-9]{19}")
_CONFIRMATION_WINDOW = timedelta(seconds=120)


def _encode(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def _digest(value: dict) -> str:
    return sha256(_encode(value)).hexdigest()


def is_digest(value: object) -> bool:
    return type(value) is str and _SHA256.fullmatch(value) is not None


def observed_time(value: str) -> datetime:
    """Read UTC evidence with optional subsecond resolution."""
    moment = datetime.fromisoformat(value)
    if not value.endswith("Z") or moment.utcoffset() != timedelta(0):
        raise ValueError("observation time must be UTC")
    return moment


class SlotBusy(Exception):
    """Another process owns the slot lock."""


@dataclass(frozen=True, slots=True)
class CommitReadback:
    created: bool
    value: dict


class LockedSlot(Protocol):
    intent_id: str

    def read(self, record: Record) -> dict | None: ...

    def commit_once(self, record: Record, value: dict) -> CommitReadback:
        """Durably commit the first value and return the independently read back winner."""
        ...


class SlotState(Protocol):
    def lock(self, intent_id: str) -> AbstractContextManager[LockedSlot]: ...


@dataclass(frozen=True, slots=True)
class FileSlotState:
    """Filesystem reference for a protected, pre-existing root with directory fsync."""

    root: Path

    @contextmanager
    def lock(self, intent_id: str) -> Iterator[LockedSlot]:
        if not is_digest(intent_id):
            raise ValueError("invalid state key")
        root = self.root.resolve(strict=True)
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            try:
                lock = acquire_file_lock(root / f"{intent_id}.lock")
            except BlockingIOError:
                raise SlotBusy("slot already locked") from None
            with lock:
                yield _FileSlot(root, directory, intent_id)
        finally:
            os.close(directory)


@dataclass(frozen=True, slots=True)
class _FileSlot:
    root: Path
    directory: int
    intent_id: str

    def _path(self, record: Record) -> Path:
        return self.root / f"{self.intent_id}.{record}.json"

    def read(self, record: Record) -> dict | None:
        # A previous writer may have lost its acknowledgement after linking the file.
        os.fsync(self.directory)
        try:
            raw = self._path(record).read_bytes()
        except FileNotFoundError:
            return None
        value = json.loads(raw, object_pairs_hook=_unique_members)
        if not isinstance(value, dict) or _encode(value) != raw:
            raise ValueError("invalid durable slot record")
        return value

    def commit_once(self, record: Record, value: dict) -> CommitReadback:
        destination = self._path(record)
        payload = _encode(value)
        with NamedTemporaryFile(dir=self.root) as staged:
            if staged.write(payload) != len(payload):
                raise OSError("short slot record write")
            staged.flush()
            os.fsync(staged.fileno())
            try:
                os.link(staged.name, destination)
            except FileExistsError:
                created = False
            else:
                created = True
        winner = self.read(record)
        if winner is None:
            raise OSError("slot record readback missing")
        return CommitReadback(created, winner)


@dataclass(frozen=True, slots=True)
class Intent:
    handoff: SlotHandoff
    grant_sha256: str
    document_sha256: str
    gate_invocation_sha256: str
    ledger_preimage_sha256: str
    permalink_prefix: str
    created_at_utc: str

    def __post_init__(self) -> None:
        if self.handoff.gate_decision != "RELEASED" or not all(map(is_digest, (
            self.grant_sha256, self.document_sha256, self.gate_invocation_sha256, self.ledger_preimage_sha256,
        ))):
            raise ValueError("invalid intent binding")
        if not self.permalink_prefix.startswith("https://") or not self.permalink_prefix.endswith("/"):
            raise ValueError("invalid account permalink prefix")
        if not parse_utc(self.handoff.slot_utc) <= observed_time(self.created_at_utc) < parse_utc(
            self.handoff.deadline_utc
        ):
            raise ValueError("intent outside the slot window")

    @property
    def sha256(self) -> str:
        return _digest(asdict(self))

    @classmethod
    def from_record(cls, value: dict) -> "Intent":
        return cls(**{**value, "handoff": SlotHandoff(**value["handoff"])})


@dataclass(frozen=True, slots=True)
class PostProof:
    post_id: str
    url: str
    account_binding_sha256: str
    caption_sha256: str


@dataclass(frozen=True, slots=True)
class DispatchEvidence:
    intent_sha256: str
    evidence_sha256: str
    native_presses: int | None
    native_press_pairs: int | None
    acknowledged: bool | None
    started_at_utc: str
    observed_at_utc: str
    post: PostProof | None = None

    @classmethod
    def from_record(cls, value: dict) -> "DispatchEvidence":
        return cls(**{**value, "post": None if value["post"] is None else PostProof(**value["post"])})

    def scoped_to(self, intent: Intent, now: str) -> bool:
        if self.intent_sha256 != intent.sha256 or not is_digest(self.evidence_sha256):
            return False
        return (
            observed_time(intent.created_at_utc) <= observed_time(self.started_at_utc)
            <= observed_time(self.observed_at_utc) <= observed_time(now)
            and all(
                count is None or (type(count) is int and count in (0, 1))
                for count in (self.native_presses, self.native_press_pairs)
            )
            and (self.native_press_pairs != 1 or self.native_presses == 1)
            and (self.acknowledged is None or type(self.acknowledged) is bool)
            and (self.post is None or isinstance(self.post, PostProof))
        )

    def status(self, intent: Intent, *, reconciled: bool = False) -> Status:
        if self.native_presses == self.native_press_pairs == 0 and self.post is None and self.acknowledged is False:
            return "NOT_POSTED"
        if self.native_press_pairs != 1 or self.post is None:
            return "UNKNOWN"
        started = observed_time(self.started_at_utc)
        observed = observed_time(self.observed_at_utc)
        post = self.post
        if (
            started < parse_utc(intent.handoff.deadline_utc)
            and (reconciled or (self.acknowledged is True and observed - started <= _CONFIRMATION_WINDOW))
            and _POST_ID.fullmatch(post.post_id)
            and post.url == intent.permalink_prefix + post.post_id
            and post.account_binding_sha256 == intent.handoff.account_binding_sha256
            and post.caption_sha256 == intent.handoff.caption_sha256
        ):
            return "CONFIRMED"
        return "UNKNOWN"


@dataclass(frozen=True, slots=True)
class Terminal:
    intent_id: str
    handoff_sha256: str | None
    gate_audit_row_id: str | None
    gate_audit_sha256: str | None
    intent_sha256: str | None
    observed_at_utc: str
    status: Status
    reason: str
    evidence: DispatchEvidence | None = None

    @property
    def sha256(self) -> str:
        return _digest(asdict(self))

    @classmethod
    def from_record(cls, value: dict) -> "Terminal":
        evidence = value["evidence"]
        return cls(**{**value, "evidence": None if evidence is None else DispatchEvidence.from_record(evidence)})


def _require_intent(slot: LockedSlot, intent: Intent) -> None:
    if intent.handoff.intent_id != slot.intent_id or slot.read("intent") != asdict(intent):
        raise ValueError("durable intent mismatch")


def _references(handoff: SlotHandoff | None) -> tuple[str | None, str | None, str | None]:
    if handoff is None:
        return None, None, None
    return sha256(handoff.to_json()).hexdigest(), handoff.gate_audit_row_id, handoff.gate_audit_sha256


def load_terminal(slot: LockedSlot, intent: Intent | None) -> Terminal | None:
    raw = slot.read("terminal")
    if raw is None:
        return None
    terminal = Terminal.from_record(raw)
    if (
        terminal.intent_id != slot.intent_id
        or terminal.intent_sha256 != (intent.sha256 if intent else None)
        or terminal.status not in ("CONFIRMED", "NOT_POSTED", "UNKNOWN")
    ):
        raise ValueError("terminal binding mismatch")
    observed_time(terminal.observed_at_utc)
    if intent is None:
        if terminal.status == "CONFIRMED" or terminal.evidence is not None:
            raise ValueError("terminal requires an intent")
    elif (
        (terminal.handoff_sha256, terminal.gate_audit_row_id, terminal.gate_audit_sha256)
        != _references(intent.handoff)
        or (terminal.evidence is not None and not terminal.evidence.scoped_to(intent, terminal.observed_at_utc))
        or (terminal.status != "UNKNOWN" and (
            terminal.evidence is None or terminal.evidence.status(intent) != terminal.status
        ))
    ):
        raise ValueError("invalid terminal evidence")
    return terminal


def _commit_terminal(slot: LockedSlot, terminal: Terminal, intent: Intent | None) -> Terminal:
    winner = slot.commit_once("terminal", asdict(terminal))
    verified = load_terminal(slot, intent)
    if verified is None or asdict(verified) != winner.value:
        raise OSError("terminal readback mismatch")
    return verified


def record_refusal(
    slot: LockedSlot, handoff: SlotHandoff | None, now: str, reason: str, *, uncertain: bool = False,
) -> Terminal:
    if slot.read("intent") is not None:
        raise ValueError("slot already has a durable intent")
    if handoff is not None and handoff.intent_id != slot.intent_id:
        raise ValueError("refusal binding mismatch")
    observed_time(now)
    status = "UNKNOWN" if uncertain else "NOT_POSTED"
    return _commit_terminal(
        slot, Terminal(slot.intent_id, *_references(handoff), None, now, status, reason), None,
    )


def record_outcome(
    slot: LockedSlot,
    intent: Intent,
    evidence: DispatchEvidence | None,
    now: str,
    *,
    force_unknown: str | None = None,
) -> Terminal:
    """Bind the first terminal to the read-back intent and scoped native evidence."""
    _require_intent(slot, intent)
    existing = load_terminal(slot, intent)
    if existing is not None:
        return existing
    if evidence is not None:
        try:
            if not evidence.scoped_to(intent, now):
                evidence = None
            status = evidence.status(intent) if evidence is not None else "UNKNOWN"
        except (AttributeError, TypeError, ValueError):
            evidence = None
            status = "UNKNOWN"
    else:
        status = "UNKNOWN"
    if force_unknown is not None:
        status = "UNKNOWN"
    reason = force_unknown or {
        "UNKNOWN": "NATIVE_RESULT_UNCERTAIN",
        "CONFIRMED": "POST_VERIFIED",
        "NOT_POSTED": "PROVEN_ZERO_PRESS",
    }[status]
    return _commit_terminal(
        slot, Terminal(slot.intent_id, *_references(intent.handoff), intent.sha256, now, status, reason, evidence),
        intent,
    )


@dataclass(frozen=True, slots=True)
class ResolutionEvidence:
    observer_sha256: str
    observation: DispatchEvidence


@dataclass(frozen=True, slots=True)
class Reconciliation:
    unknown_sha256: str
    observer_sha256: str
    status: Literal["CONFIRMED", "NOT_POSTED"]
    observation: DispatchEvidence
    recorded_at_utc: str

    @classmethod
    def from_record(cls, value: dict) -> "Reconciliation":
        return cls(**{**value, "observation": DispatchEvidence.from_record(value["observation"])})


def reconcile_unknown(
    slot: LockedSlot,
    intent: Intent,
    observe: Callable[[Intent, Terminal], ResolutionEvidence | None],
    clock: Callable[[], str],
) -> Reconciliation | None:
    """Resolve an UNKNOWN using only the separately authorized observation port."""
    _require_intent(slot, intent)
    terminal = load_terminal(slot, intent)
    if terminal is None or terminal.status != "UNKNOWN":
        raise ValueError("reconciliation requires a durable UNKNOWN")
    existing = slot.read("reconciliation")
    if existing is None:
        result = observe(intent, terminal)
        if result is None:
            return None
        observation, now = result.observation, clock()
        status = _resolution_status(intent, terminal, observation, now)
        if not is_digest(result.observer_sha256) or status == "UNKNOWN":
            return None
        candidate = Reconciliation(terminal.sha256, result.observer_sha256, status, observation, now)
        existing = slot.commit_once("reconciliation", asdict(candidate)).value
    receipt = Reconciliation.from_record(existing)
    if (
        receipt.unknown_sha256 != terminal.sha256 or not is_digest(receipt.observer_sha256)
        or receipt.status not in ("CONFIRMED", "NOT_POSTED")
        or receipt.status != _resolution_status(intent, terminal, receipt.observation, receipt.recorded_at_utc)
    ):
        raise ValueError("reconciliation readback mismatch")
    return receipt


def _resolution_status(intent: Intent, unknown: Terminal, observation: DispatchEvidence, now: str) -> Status:
    if (
        not observation.scoped_to(intent, now)
        or observed_time(observation.observed_at_utc) < observed_time(unknown.observed_at_utc)
    ):
        return "UNKNOWN"
    status = observation.status(intent, reconciled=True)
    if status == "NOT_POSTED" and unknown.evidence is not None and unknown.evidence.native_presses == 1:
        return "UNKNOWN"
    return status


@dataclass(frozen=True, slots=True)
class LedgerUpdate:
    intent: Intent
    terminal: Terminal
    reconciliation: Reconciliation | None

    @property
    def sha256(self) -> str:
        return _digest(asdict(self))


@dataclass(frozen=True, slots=True)
class LedgerReadback:
    update_sha256: str
    committed_ledger_sha256: str


class CustodyWriter(Protocol):
    def check_ready(self, intent_id: str, expected_ledger_sha256: str) -> bool:
        """Check the independently configured custody role and current preimage."""
        ...

    def compare_and_append(self, update: LedgerUpdate) -> None:
        """Authenticate the custody role and commit gate-owned history under the expected preimage."""
        ...

    def readback(self, update: LedgerUpdate) -> LedgerReadback | None:
        """Verify the exact canonical resolution by slot and confirmed post ID in private custody."""
        ...


def sync_custody(slot: LockedSlot, writer: CustodyWriter, update: LedgerUpdate, *, read_only: bool = False) -> bool:
    """After an uncertain write, read by the same key without another append invocation."""
    _require_intent(slot, update.intent)
    if load_terminal(slot, update.intent) != update.terminal:
        raise ValueError("custody terminal mismatch")
    if update.terminal.status == "UNKNOWN":
        if (
            update.reconciliation is None or slot.read("reconciliation") != asdict(update.reconciliation)
            or update.reconciliation.unknown_sha256 != update.terminal.sha256
            or update.reconciliation.status != _resolution_status(
                update.intent, update.terminal, update.reconciliation.observation, update.reconciliation.recorded_at_utc,
            )
            or update.reconciliation.status == "UNKNOWN"
        ):
            raise ValueError("custody requires a verified reconciliation")
    elif update.reconciliation is not None:
        raise ValueError("unexpected custody reconciliation")
    mark = {"update_sha256": update.sha256}
    attempt = slot.read("custody-attempt")
    if attempt is not None and attempt != mark:
        raise ValueError("custody attempt binding mismatch")
    proof = writer.readback(update)
    if proof is None and attempt is None and not read_only:
        claim = slot.commit_once("custody-attempt", mark)
        if claim.value != mark:
            raise OSError("custody attempt readback mismatch")
        if not claim.created:
            return False
        try:
            writer.compare_and_append(update)
        except Exception:
            # The request may have reached custody. Its receipt decides whether it committed.
            proof = writer.readback(update)
            if proof is None:
                raise
        else:
            proof = writer.readback(update)
    return (
        proof is not None and proof.update_sha256 == update.sha256
        and is_digest(proof.committed_ledger_sha256)
    )
