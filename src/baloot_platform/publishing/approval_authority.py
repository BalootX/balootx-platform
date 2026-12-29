"""Verify per-clip publishing approval against independently pinned custody.

Version 1 revisions are UTF-8 JSON objects with ``schema_version``,
``previous_sha256`` (null for the first revision), and ``entries``. Each
revision adds events. Each event has a ``decision`` of ``approved`` or
``withdrawn``, an ``at_utc`` timestamp, an ``actor``, a ``reason``, and the six
fields identifying the exact publishing scope. A withdrawal must extend a
revision that already sealed the approval. Withdrawal is terminal for that
scope. The digest identifies the exact revision bytes.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from hashlib import sha256
from typing import ClassVar, Literal, Protocol, TypeVar

from .contracts import _PACKET_ID, _SHA256, SlotHandoff, _unique_members, parse_utc


_SCOPE_FIELDS = (
    "account_binding_sha256",
    "day_pack_sha256",
    "packet_id",
    "clip_sha256",
    "caption_sha256",
    "slot_utc",
)
_ENTRY_FIELDS = {*_SCOPE_FIELDS, "decision", "at_utc", "actor", "reason"}
_REVISION_FIELDS = {"schema_version", "previous_sha256", "entries"}
_MAX_READBACK_AGE = timedelta(seconds=60)
_DispatchResult = TypeVar("_DispatchResult")


class ApprovalHold(StrEnum):
    GATE_NOT_RELEASED = "GATE_NOT_RELEASED"
    AUTHORITY_UNAVAILABLE = "AUTHORITY_UNAVAILABLE"
    AUTHORITY_PIN_MISSING = "AUTHORITY_PIN_MISSING"
    AUTHORITY_REVISION_MISMATCH = "AUTHORITY_REVISION_MISMATCH"
    AUTHORITY_STALE = "AUTHORITY_STALE"
    AUTHORITY_INVALID = "AUTHORITY_INVALID"
    APPROVAL_MISSING = "APPROVAL_MISSING"
    APPROVAL_WITHDRAWN = "APPROVAL_WITHDRAWN"


@dataclass(frozen=True, slots=True)
class SealedApprovalAuthority:
    """An independent custody pin and its complete chain, oldest revision first."""

    head_sha256: str | None
    revisions: tuple[bytes, ...]


@dataclass(frozen=True, slots=True)
class AuthorityRead:
    authority: SealedApprovalAuthority
    read_at_utc: datetime


class ApprovalAuthoritySource(Protocol):
    def read_current(self) -> AuthorityRead | None:
        """Read the committed head from custody at each call.

        The head read is ordered with withdrawal commits. Readback time is
        the UTC time of that observation. Use None or OSError when custody
        cannot establish the current head. The packet cannot supply the pin.
        """
        ...


@dataclass(frozen=True, slots=True)
class ApprovalProof:
    head_sha256: str
    read_at_utc: datetime


@dataclass(frozen=True, slots=True)
class HistoricalApprovalCheck:
    hold: ApprovalHold | None
    posting_enabled: ClassVar[Literal[False]] = False


def _is_sha256(value: object) -> bool:
    return type(value) is str and _SHA256.fullmatch(value) is not None


def _is_utc(value: object) -> bool:
    return isinstance(value, datetime) and value.utcoffset() == timedelta(0)


def _check_entries(
    revisions: tuple[bytes, ...],
    expected_head: str,
    as_of: datetime,
    wanted_scope: tuple[str, ...],
) -> ApprovalHold | None:
    sealed_events: dict[tuple[str, ...], tuple[str, datetime]] = {}
    previous_sha256 = None
    for raw in revisions:
        if type(raw) is not bytes:
            raise ValueError("revision must contain exact bytes")
        revision = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_members)
        if type(revision) is not dict or revision.keys() != _REVISION_FIELDS:
            raise ValueError("invalid revision fields")
        if type(revision["schema_version"]) is not int or revision["schema_version"] != 1:
            raise ValueError("invalid revision version")
        if revision["previous_sha256"] != previous_sha256:
            raise ValueError("broken revision chain")
        if type(revision["entries"]) is not list:
            raise ValueError("invalid revision entries")
        revision_events: dict[tuple[str, ...], tuple[str, datetime]] = {}
        for entry in revision["entries"]:
            if type(entry) is not dict or entry.keys() != _ENTRY_FIELDS:
                raise ValueError("invalid entry fields")
            if not all(
                _is_sha256(entry[field]) for field in _SCOPE_FIELDS if field.endswith("_sha256")
            ):
                raise ValueError("invalid scope digest")
            packet_id = entry["packet_id"]
            if type(packet_id) is not str or _PACKET_ID.fullmatch(packet_id) is None:
                raise ValueError("invalid packet id")
            parse_utc(entry["slot_utc"])
            event_at = parse_utc(entry["at_utc"])
            if event_at > as_of:
                raise ValueError("event postdates custody observation")
            if not all(
                type(entry[field]) is str and entry[field].strip() for field in ("actor", "reason")
            ):
                raise ValueError("missing attribution")
            scope = tuple(entry[field] for field in _SCOPE_FIELDS)
            if scope in revision_events:
                raise ValueError("multiple decisions for one scope in a revision")
            prior = sealed_events.get(scope)
            decision = entry["decision"]
            if decision == "approved" and prior is None:
                revision_events[scope] = (decision, event_at)
            elif (
                decision == "withdrawn"
                and prior is not None
                and prior[0] == "approved"
                and prior[1] < event_at
            ):
                revision_events[scope] = (decision, event_at)
            else:
                raise ValueError("invalid approval history")
        sealed_events.update(revision_events)
        previous_sha256 = sha256(raw).hexdigest()

    if previous_sha256 != expected_head:
        return ApprovalHold.AUTHORITY_REVISION_MISMATCH
    event = sealed_events.get(wanted_scope)
    if event is None:
        return ApprovalHold.APPROVAL_MISSING
    if event[0] == "withdrawn":
        return ApprovalHold.APPROVAL_WITHDRAWN
    return None


def _verify_seal(
    handoff: SlotHandoff,
    authority: SealedApprovalAuthority,
    grant_authority_sha256: str | None,
    as_of: datetime,
) -> ApprovalHold | None:
    head = authority.head_sha256
    pins = (head, grant_authority_sha256, handoff.approval_authority_sha256)
    if not all(_is_sha256(pin) for pin in pins):
        return ApprovalHold.AUTHORITY_PIN_MISSING
    if head != grant_authority_sha256 or head != handoff.approval_authority_sha256:
        return ApprovalHold.AUTHORITY_REVISION_MISMATCH
    if type(authority.revisions) is not tuple or not authority.revisions:
        return ApprovalHold.AUTHORITY_INVALID
    wanted_scope = tuple(getattr(handoff, field) for field in _SCOPE_FIELDS)
    try:
        return _check_entries(authority.revisions, head, as_of, wanted_scope)
    except (ValueError, RecursionError):
        return ApprovalHold.AUTHORITY_INVALID


def verify_current_approval(
    handoff: SlotHandoff,
    *,
    source: ApprovalAuthoritySource | None,
    grant_authority_sha256: str | None,
    clock: Callable[[], datetime],
) -> ApprovalProof | ApprovalHold:
    """Verify the handoff and its trusted grant against a new custody read."""
    if source is None:
        return ApprovalHold.AUTHORITY_UNAVAILABLE
    try:
        current = source.read_current()
    except OSError:
        return ApprovalHold.AUTHORITY_UNAVAILABLE
    if not isinstance(current, AuthorityRead) or not isinstance(
        current.authority, SealedApprovalAuthority
    ):
        return ApprovalHold.AUTHORITY_UNAVAILABLE
    if not _is_utc(current.read_at_utc):
        return ApprovalHold.AUTHORITY_STALE
    hold = _verify_seal(
        handoff, current.authority, grant_authority_sha256, current.read_at_utc
    )
    now = clock()
    if not _is_utc(now) or not timedelta(0) <= now - current.read_at_utc <= _MAX_READBACK_AGE:
        return ApprovalHold.AUTHORITY_STALE
    if hold is not None:
        return hold
    return ApprovalProof(handoff.approval_authority_sha256, current.read_at_utc)


def dispatch_with_current_approval(
    handoff: SlotHandoff,
    *,
    source: ApprovalAuthoritySource | None,
    grant_authority_sha256: str | None,
    clock: Callable[[], datetime],
    dispatch: Callable[[ApprovalProof], _DispatchResult],
) -> _DispatchResult | ApprovalHold:
    """Require a released gate and re-read approval at the native edge.

    Invoke this after the caller's other guards, at the emitter that dispatches
    synchronously. Retain the edge proof for read-only reconciliation of any
    withdrawal committed after the edge read. Propagate a dispatch failure so
    the caller can reconcile a possible press.
    """
    if handoff.gate_decision != "RELEASED":
        return ApprovalHold.GATE_NOT_RELEASED
    proof = verify_current_approval(
        handoff,
        source=source,
        grant_authority_sha256=grant_authority_sha256,
        clock=clock,
    )
    if isinstance(proof, ApprovalHold):
        return proof
    return dispatch(proof)


def verify_historical_approval(
    handoff: SlotHandoff,
    *,
    archive: SealedApprovalAuthority | None,
    grant_authority_sha256: str | None,
    evaluated_at_utc: datetime,
) -> HistoricalApprovalCheck:
    """Replay the approval check with the original pins and evaluation time."""
    if archive is None:
        return HistoricalApprovalCheck(ApprovalHold.AUTHORITY_UNAVAILABLE)
    if not _is_utc(evaluated_at_utc):
        return HistoricalApprovalCheck(ApprovalHold.AUTHORITY_INVALID)
    return HistoricalApprovalCheck(
        _verify_seal(handoff, archive, grant_authority_sha256, evaluated_at_utc)
    )
