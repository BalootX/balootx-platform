"""Durable per-slot receipts and the protected ledger handoff."""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from subprocess import TimeoutExpired
from tempfile import NamedTemporaryFile
from time import monotonic
from typing import Literal, Protocol

from baloot_platform.filesystem import acquire_file_lock

from .contracts import SlotHandoff, _SHA256, _unique_members, derive_intent_id, parse_utc


Status = Literal["CONFIRMED", "NOT_POSTED", "UNKNOWN"]
CustodyStatus = Literal["VERIFIED", "REFUSED", "UNKNOWN"]
Record = Literal[
    "gate-admission", "gate-conflict", "intent", "terminal", "reconciliation", "withdrawal", "post-ack-health",
    "custody-attempt", "custody-check", "custody-staged", "custody-refusal", "custody-unknown-intake", "master-notice",
    "gate-nonrelease", "gate-hold-resolved", "no-dispatch-proof",
]
_POST_ID = re.compile(r"[0-9]{19}")
_POST_PERMALINK = re.compile(r"https://[a-z0-9]+(?:[.-][a-z0-9]+)+/@([A-Za-z0-9_.-]+)/video/[0-9]{19}")
_CONFIRMATION_WINDOW = timedelta(seconds=120)
_CUSTODY_IO_WINDOW = timedelta(seconds=20)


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


@dataclass(frozen=True, slots=True)
class DayHold:
    account_binding_sha256: str
    slot_utc: str
    intent_id: str
    reason: Literal["LATE_POSSIBLE", "GATE_UNCERTAIN", "GATE_INVOCATION_CONFLICT"] = "LATE_POSSIBLE"

    def __post_init__(self) -> None:
        if (
            self.intent_id != derive_intent_id(self.account_binding_sha256, self.slot_utc)
            or self.reason not in ("LATE_POSSIBLE", "GATE_UNCERTAIN", "GATE_INVOCATION_CONFLICT")
        ):
            raise ValueError("invalid publication day hold")

    @property
    def utc_day(self) -> str:
        return self.slot_utc[:10]

    @property
    def sha256(self) -> str:
        return _digest(asdict(self))


@dataclass(frozen=True, slots=True)
class PendingAction:
    account_binding_sha256: str
    slot_utc: str
    intent_id: str
    gate_invocation_sha256: str
    stage: Literal["GATE", "NATIVE"]
    studio_observed_at_utc: str | None = None

    def __post_init__(self) -> None:
        if (
            self.intent_id != derive_intent_id(self.account_binding_sha256, self.slot_utc)
            or not is_digest(self.gate_invocation_sha256) or self.stage not in ("GATE", "NATIVE")
        ):
            raise ValueError("invalid pending publication action")
        if self.studio_observed_at_utc is not None:
            observed_time(self.studio_observed_at_utc)


class LockedSlot(Protocol):
    intent_id: str

    def read(self, record: Record) -> dict | None: ...

    def commit_once(self, record: Record, value: dict) -> CommitReadback:
        """Durably commit the first value and return the independently read back winner."""
        ...

    def day_holds(self) -> Iterator[DayHold]: ...

    def hold_day(self, hold: DayHold, *, cleared: DayHold | None = None) -> DayHold: ...

    def pending_action(self) -> PendingAction | None: ...

    def set_pending_action(self, expected: PendingAction | None, action: PendingAction | None) -> None: ...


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

    def _path(self, record: str) -> Path:
        return self.root / f"{self.intent_id}.{record}.json"

    def read(self, record: str) -> dict | None:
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

    def commit_once(self, record: str, value: dict) -> CommitReadback:
        return self._commit(record, value, replace_existing=False)

    def _commit(self, record: str, value: dict, *, replace_existing: bool) -> CommitReadback:
        destination = self._path(record)
        payload = _encode(value)
        with NamedTemporaryFile(dir=self.root, delete=False) as staged:
            try:
                if staged.write(payload) != len(payload):
                    raise OSError("short slot record write")
                staged.flush()
                os.fsync(staged.fileno())
                if replace_existing:
                    os.replace(staged.name, destination)
                    created = True
                else:
                    try:
                        os.link(staged.name, destination)
                    except FileExistsError:
                        created = False
                    else:
                        created = True
            finally:
                Path(staged.name).unlink(missing_ok=True)
        winner = self.read(record)
        if winner is None:
            raise OSError("slot record readback missing")
        return CommitReadback(created, winner)

    def day_holds(self) -> Iterator[DayHold]:
        os.fsync(self.directory)
        for path in self.root.glob(f"{self.intent_id}.day-hold-*.json"):
            record = path.stem.removeprefix(f"{self.intent_id}.")
            value = self.read(record)
            if value is None:
                raise OSError("day hold readback missing")
            hold = DayHold(**value)
            if record != f"day-hold-{hold.utc_day}":
                raise ValueError("day hold date mismatch")
            yield hold

    def hold_day(self, hold: DayHold, *, cleared: DayHold | None = None) -> DayHold:
        record = f"day-hold-{hold.utc_day}"
        if cleared is None:
            committed = self.commit_once(record, asdict(hold))
        else:
            if (
                cleared.account_binding_sha256 != hold.account_binding_sha256 or cleared.utc_day != hold.utc_day
                or cleared.slot_utc >= hold.slot_utc or self.read(record) != asdict(cleared)
            ):
                raise ValueError("day hold clearance binding mismatch")
            committed = self._commit(record, asdict(hold), replace_existing=True)
        winner = DayHold(**committed.value)
        if (winner.account_binding_sha256, winner.utc_day) != (hold.account_binding_sha256, hold.utc_day):
            raise ValueError("day hold binding mismatch")
        return winner

    def pending_action(self) -> PendingAction | None:
        record = self.read("pending-action")
        if record is None or record == {"action": None}:
            return None
        if record.keys() != {"action"}:
            raise ValueError("invalid account pending action")
        return PendingAction(**record["action"])

    def set_pending_action(self, expected: PendingAction | None, action: PendingAction | None) -> None:
        if self.pending_action() != expected:
            raise ValueError("account pending action changed")
        record = {"action": None if action is None else asdict(action)}
        if self._commit("pending-action", record, replace_existing=True).value != record:
            raise OSError("account pending action readback mismatch")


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
            started <= observed and started < parse_utc(intent.handoff.deadline_utc)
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


class CustodyRefused(Exception):
    """The protected writer refused the command."""


class CustodyUncertain(Exception):
    """The protected writer could not verify the canonical result."""


class CustodyTimedOut(CustodyUncertain):
    """Custody could not complete the exchange within its time budget."""


@dataclass(frozen=True, slots=True)
class CustodyBudget:
    """One absolute UTC cutoff and one monotonic deadline for a custody transaction."""

    deadline_utc: datetime
    deadline_monotonic: float
    clock: Callable[[], datetime]
    tick: Callable[[], float]

    def remaining_seconds(self) -> float:
        now = self.clock()
        if now.utcoffset() != timedelta(0) or self.deadline_utc.utcoffset() != timedelta(0):
            raise CustodyUncertain("custody deadlines require UTC")
        remaining = min((self.deadline_utc - now).total_seconds(), self.deadline_monotonic - self.tick())
        if not remaining > 0:
            raise CustodyTimedOut("custody exchange deadline expired")
        return remaining

    def cap_to(self, deadline_utc: datetime) -> "CustodyBudget":
        if self.deadline_utc <= deadline_utc:
            return self
        return replace(
            self, deadline_utc=deadline_utc,
            deadline_monotonic=self.deadline_monotonic - (self.deadline_utc - deadline_utc).total_seconds(),
        )


def custody_budget(
    slot_deadline: datetime, clock: Callable[[], datetime], *, recovery: bool = False,
    tick: Callable[[], float] | None = None,
) -> CustodyBudget:
    """Cap live custody at the slot and give post-slot recovery one bounded transaction."""
    tick = monotonic if tick is None else tick
    start = tick()
    now = clock()
    if now.utcoffset() != timedelta(0) or slot_deadline.utcoffset() != timedelta(0):
        raise CustodyUncertain("custody deadlines require UTC")
    duration = _CUSTODY_IO_WINDOW
    if not recovery or now < slot_deadline:
        duration = min(duration, slot_deadline - now)
    if duration <= timedelta(0):
        raise CustodyTimedOut("custody slot deadline expired")
    return CustodyBudget(now + duration, start + duration.total_seconds(), clock, tick)


class CustodyWriter(Protocol):
    """Each exchange must enforce the shared UTC and monotonic budget."""

    def check_ready(self, intent_id: str, expected_ledger_sha256: str, *, budget: CustodyBudget) -> bool:
        """Check the independently configured custody role and current preimage."""
        ...

    def compare_and_append(self, update: LedgerUpdate, *, budget: CustodyBudget) -> None:
        """Authenticate the writer and current grant under the mutation lock."""
        ...

    def readback(self, update: LedgerUpdate, *, budget: CustodyBudget) -> LedgerReadback | None:
        """Verify canonical resolution by slot and post ID. None means verified absence."""
        ...


@dataclass(frozen=True, slots=True)
class CommandReply:
    exit_status: int
    stdout: bytes


def _decode_command_line(raw: bytes) -> dict:
    value = json.loads(raw.decode("ascii"), object_pairs_hook=_unique_members)
    if type(value) is not dict or raw != _encode(value) + b"\n":
        raise ValueError("invalid canonical command response")
    return value


@dataclass(frozen=True, slots=True)
class DayGrantIssue:
    entry_sha256: str
    issuer_sha256: str
    grant_sha256: str
    account_binding_sha256: str
    day_pack_sha256: str
    slots_utc: tuple[str, ...]
    expires_at_utc: str


@dataclass(frozen=True, slots=True)
class DayGrantRevocation:
    entry_sha256: str
    issue_entry_sha256: str


@dataclass(frozen=True, slots=True)
class VerifiedDayGrant:
    """Projection of a verified grant at one sealed, append-only journal head."""

    head_sha256: str
    issue: DayGrantIssue
    revocation: DayGrantRevocation | None


class ProtectedGrantAuthority(Protocol):
    @property
    def master_issuer_sha256(self) -> str:
        """The locally configured Master identity pinned independently of the grant journal."""
        ...

    def current_head_sha256(self, *, timeout_seconds: float) -> str:
        """Read the authenticated, current sealed head of the grant journal."""
        ...

    def read_verified(
        self, grant_sha256: str, *, head_sha256: str, timeout_seconds: float,
    ) -> VerifiedDayGrant | None:
        """Verify the chain through the requested head and resolve its issue and later revocation."""
        ...


def require_current_day_grant(
    authority: ProtectedGrantAuthority, intent: Intent, clock: Callable[[], datetime], *,
    budget: CustodyBudget | None = None,
) -> None:
    """Bind the publication intent to the current grant within the same custody budget."""
    if budget is None:
        budget = custody_budget(parse_utc(intent.handoff.deadline_utc), clock)
    master = authority.master_issuer_sha256
    try:
        head = authority.current_head_sha256(timeout_seconds=budget.remaining_seconds())
        if not is_digest(master) or not is_digest(head):
            raise CustodyRefused("sealed grant authority unavailable")
        grant = authority.read_verified(
            intent.grant_sha256, head_sha256=head, timeout_seconds=budget.remaining_seconds(),
        )
    except (TimeoutExpired, TimeoutError) as exc:
        raise CustodyTimedOut("custody grant read timed out") from exc
    budget.remaining_seconds()
    if grant is None or grant.head_sha256 != head or not is_digest(grant.issue.entry_sha256):
        raise CustodyRefused("current day grant proof unavailable")
    issue = grant.issue
    handoff = intent.handoff
    if (
        issue.issuer_sha256 != master or issue.grant_sha256 != intent.grant_sha256
        or issue.account_binding_sha256 != handoff.account_binding_sha256
        or issue.day_pack_sha256 != handoff.day_pack_sha256
        or type(issue.slots_utc) is not tuple or handoff.slot_utc not in issue.slots_utc
    ):
        raise CustodyRefused("current day grant scope refused")
    revocation = grant.revocation
    if revocation is not None:
        if (
            not is_digest(revocation.entry_sha256) or revocation.entry_sha256 == issue.entry_sha256
            or revocation.issue_entry_sha256 != issue.entry_sha256
        ):
            raise CustodyRefused("day grant revocation proof mismatch")
        raise CustodyRefused("current day grant revoked")
    expires = parse_utc(issue.expires_at_utc)
    now = clock()
    if now.utcoffset() != timedelta(0) or now >= expires or parse_utc(handoff.deadline_utc) > expires:
        raise CustodyRefused("current day grant expired")


@dataclass(frozen=True, slots=True)
class CommandCustodyWriter:
    """Map the protected custody command protocol at the runtime boundary."""

    # The transport bounds the caller's wait. The receiver checks the sealed UTC
    # deadline under its mutation lock before committing an append.
    exchange: Callable[[bytes, float], CommandReply]
    grants: ProtectedGrantAuthority
    clock: Callable[[], datetime]

    def _request(self, operation: str, budget: CustodyBudget, **fields: object) -> CommandReply:
        request = _encode({"schema_version": 1, "operation": operation, **fields})
        timeout = budget.remaining_seconds()
        try:
            reply = self.exchange(request, timeout)
        except (TimeoutExpired, TimeoutError) as exc:
            raise CustodyTimedOut("custody command timed out") from exc
        budget.remaining_seconds()
        if type(reply.exit_status) is not int:
            raise CustodyUncertain("invalid custody exit status")
        if reply.exit_status == 2:
            raise CustodyRefused("custody command refused")
        if reply.exit_status == 3:
            raise CustodyUncertain("custody command uncertain")
        return reply

    def check_ready(self, intent_id: str, expected_ledger_sha256: str, *, budget: CustodyBudget) -> bool:
        try:
            reply = self._request(
                "check_ready", budget, intent_id=intent_id, expected_ledger_sha256=expected_ledger_sha256,
            )
        except CustodyRefused:
            return False
        return reply.exit_status == 0 and reply.stdout == b'{"ready":true}\n'

    def compare_and_append(self, update: LedgerUpdate, *, budget: CustodyBudget) -> None:
        budget = budget.cap_to(parse_utc(update.intent.handoff.deadline_utc))
        require_current_day_grant(self.grants, update.intent, self.clock, budget=budget)
        # The receiver rechecks the grant and sealed UTC deadline at the mutation boundary.
        reply = self._request(
            "compare_and_append", budget, day_grant_sha256=update.intent.grant_sha256, update=asdict(update),
        )
        if reply.exit_status not in (0, 10):
            raise CustodyUncertain("unexpected custody append response")
        self._proof(reply.stdout, update)

    def readback(self, update: LedgerUpdate, *, budget: CustodyBudget) -> LedgerReadback | None:
        reply = self._request("readback", budget, update=asdict(update))
        if reply.exit_status == 4:
            absence = _encode({"present": False, "update_sha256": update.sha256}) + b"\n"
            if reply.stdout == absence:
                return None
            raise CustodyUncertain("invalid custody absence proof")
        if reply.exit_status != 10:
            raise CustodyUncertain("unexpected custody readback response")
        return self._proof(reply.stdout, update)

    @staticmethod
    def _proof(raw: bytes, update: LedgerUpdate) -> LedgerReadback:
        try:
            proof = LedgerReadback(**_decode_command_line(raw))
            if proof.update_sha256 == update.sha256 and is_digest(proof.committed_ledger_sha256):
                return proof
        except (TypeError, ValueError):
            pass
        raise CustodyUncertain("invalid custody proof")


def history_receipt(update: LedgerUpdate) -> bytes:
    """Encode outcome evidence for the gate's pinned packet evidence directory."""
    handoff = update.intent.handoff
    effective = update.reconciliation or update.terminal
    reconciled = update.reconciliation is not None
    proof = effective.observation if reconciled else effective.evidence
    recorded_at = effective.recorded_at_utc if reconciled else effective.observed_at_utc
    if proof is None or effective.status not in ("NOT_POSTED", "CONFIRMED"):
        raise ValueError("history receipt requires a resolved terminal")
    if (
        not proof.scoped_to(update.intent, recorded_at)
        or proof.status(update.intent, reconciled=reconciled) != effective.status
    ):
        raise ValueError("history receipt proof mismatch")
    posted = effective.status == "CONFIRMED"
    receipt = {
        "platform": "TikTok", "slotUtc": handoff.slot_utc, "packetId": handoff.packet_id,
        "status": "POSTED_ACTUAL_CAPTION_CONFIRMED" if posted else "NOT_POSTED",
        "utc": proof.observed_at_utc, "artifactSha256": handoff.clip_sha256,
        "captionSha256": handoff.caption_sha256, "nativeSubmitPresses": proof.native_presses,
        "nativeSubmitPressPairs": proof.native_press_pairs,
    }
    if posted:
        post = proof.post
        permalink = _POST_PERMALINK.fullmatch(post.url)
        if permalink is None:
            raise ValueError("history receipt requires a canonical account permalink")
        receipt.update(
            id=post.post_id, url=post.url, account=permalink[1], actualPublicCaptionSha256=post.caption_sha256,
            postedAtUtcRange=[proof.started_at_utc, proof.observed_at_utc],
        )
    return _encode(receipt) + b"\n"


def sync_custody(
    slot: LockedSlot, writer: CustodyWriter, update: LedgerUpdate, *,
    clock: Callable[[], datetime], read_only: bool = False, budget: CustodyBudget | None = None,
) -> CustodyStatus:
    """Verify custody readback, permitting an initial append only for a known terminal."""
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
        # A separate Master-authorized writer resolves any native UNKNOWN.
        read_only = True
    elif update.reconciliation is not None:
        raise ValueError("unexpected custody reconciliation")
    mark = {"update_sha256": update.sha256}
    attempt = slot.read("custody-attempt")
    refused = slot.read("custody-refusal")
    if (attempt is not None and attempt != mark) or (refused is not None and refused != mark):
        raise ValueError("custody attempt binding mismatch")
    try:
        slot_deadline = parse_utc(update.intent.handoff.deadline_utc)
        recovery = read_only or attempt is not None
        if budget is None:
            budget = custody_budget(slot_deadline, clock, recovery=recovery)
        elif not recovery:
            budget = budget.cap_to(slot_deadline)
        budget.remaining_seconds()
        proof = writer.readback(update, budget=budget)
        budget.remaining_seconds()
    except (CustodyRefused, CustodyUncertain, OSError, TimeoutExpired):
        return "UNKNOWN"
    status: CustodyStatus = "REFUSED" if refused is not None else "UNKNOWN"
    if proof is None and attempt is None and not read_only:
        claim = slot.commit_once("custody-attempt", mark)
        if claim.value != mark:
            raise OSError("custody attempt readback mismatch")
        if not claim.created:
            return "UNKNOWN"
        try:
            budget.remaining_seconds()
            writer.compare_and_append(update, budget=budget)
            budget.remaining_seconds()
        except (CustodyTimedOut, TimeoutExpired, TimeoutError):
            # The exclusive attempt remains durable. Recovery must use readback.
            return "UNKNOWN"
        except CustodyRefused:
            if slot.commit_once("custody-refusal", mark).value != mark:
                raise OSError("custody refusal readback mismatch")
            status = "REFUSED"
        except (CustodyUncertain, OSError):
            # The request may have reached custody. Its readback decides.
            pass
        try:
            budget.remaining_seconds()
            proof = writer.readback(update, budget=budget)
            budget.remaining_seconds()
        except (CustodyRefused, CustodyUncertain, OSError, TimeoutExpired):
            return "UNKNOWN"
    if isinstance(proof, LedgerReadback) and proof.update_sha256 == update.sha256 and is_digest(
        proof.committed_ledger_sha256
    ):
        return "VERIFIED"
    if proof is None and status == "REFUSED":
        return "REFUSED"
    return "UNKNOWN"
