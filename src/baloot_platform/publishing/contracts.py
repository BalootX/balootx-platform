"""Version 1 slot handoff shared by the publishing operator and its guards."""

from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta
from hashlib import sha256
import json
import re
from typing import Literal


GateDecision = Literal["NOT_RUN", "NEVER_POST", "AUDIT_STATE_UNCERTAIN", "RELEASED"]

_SHA256 = re.compile(r"[0-9a-f]{64}")
_UTC_SECONDS = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
# Packet IDs cross the gate and the operator as ASCII identifiers.
_PACKET_ID = re.compile(r"[0-9]{4}-[0-9]{9}-[0-9]{2}")
_AUDIT_ROW_ID = re.compile(r"[0-9a-f]{32}")
_SLOT_WINDOW = timedelta(seconds=120)


def _require_match(value: object, pattern: re.Pattern[str], field: str) -> None:
    if type(value) is not str or pattern.fullmatch(value) is None:
        raise ValueError(f"invalid {field}")


def parse_utc(value: str) -> datetime:
    """Accept an instant only in the contract's canonical UTC wire format."""
    _require_match(value, _UTC_SECONDS, "UTC timestamp")
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("invalid UTC timestamp") from None


def derive_intent_id(account_binding_sha256: str, slot_utc: str) -> str:
    """Derive the stable identity from the trusted scheduled account and slot."""
    _require_match(account_binding_sha256, _SHA256, "account_binding_sha256")
    parse_utc(slot_utc)
    basis = f"balootx/tiktok/intent/v1|{account_binding_sha256}|{slot_utc}"
    return sha256(basis.encode("ascii")).hexdigest()


def _unique_members(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON member")
        result[key] = value
    return result


@dataclass(frozen=True, slots=True, kw_only=True)
class SlotHandoff:
    """Validated identity and audit references for one slot, independent of authority."""

    schema_version: Literal[1]
    slot_utc: str
    deadline_utc: str
    account_binding_sha256: str
    day_pack_sha256: str
    packet_id: str
    clip_sha256: str
    caption_sha256: str
    gate_decision: GateDecision
    gate_audit_row_id: str | None
    gate_audit_sha256: str | None
    approval_authority_sha256: str
    intent_id: str

    def __post_init__(self) -> None:
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise ValueError("invalid schema_version")
        slot = parse_utc(self.slot_utc)
        deadline = parse_utc(self.deadline_utc)
        if deadline - slot != _SLOT_WINDOW:
            raise ValueError("invalid deadline_utc")
        for field in (
            "account_binding_sha256", "day_pack_sha256", "clip_sha256",
            "caption_sha256", "approval_authority_sha256", "intent_id",
        ):
            _require_match(getattr(self, field), _SHA256, field)
        _require_match(self.packet_id, _PACKET_ID, "packet_id")
        if self.intent_id != derive_intent_id(self.account_binding_sha256, self.slot_utc):
            raise ValueError("invalid intent_id")
        if type(self.gate_decision) is not str:
            raise ValueError("invalid gate_decision")
        match self.gate_decision:
            case "RELEASED":
                _require_match(self.gate_audit_row_id, _AUDIT_ROW_ID, "gate_audit_row_id")
                _require_match(self.gate_audit_sha256, _SHA256, "gate_audit_sha256")
            case "AUDIT_STATE_UNCERTAIN":
                if self.gate_audit_row_id is not None:
                    _require_match(self.gate_audit_row_id, _AUDIT_ROW_ID, "gate_audit_row_id")
                if self.gate_audit_sha256 is not None:
                    raise ValueError("committed audit digest on uncertain decision")
            case "NOT_RUN" | "NEVER_POST":
                if self.gate_audit_row_id is not None or self.gate_audit_sha256 is not None:
                    raise ValueError("audit references on held decision")
            case _:
                raise ValueError("invalid gate_decision")

    @classmethod
    def from_json(cls, payload: bytes | str) -> "SlotHandoff":
        if isinstance(payload, bytes):
            try:
                payload = payload.decode("utf-8")
            except UnicodeDecodeError:
                raise ValueError("handoff JSON must be UTF-8") from None
        if not isinstance(payload, str):
            raise ValueError("handoff must be JSON text")
        try:
            data = json.loads(payload, object_pairs_hook=_unique_members)
        except (json.JSONDecodeError, RecursionError):
            raise ValueError("invalid handoff JSON") from None
        if not isinstance(data, dict) or data.keys() != {item.name for item in fields(cls)}:
            raise ValueError("invalid handoff field set")
        return cls(**data)

    def to_json(self) -> bytes:
        """Encode the validated value deterministically for evidence binding."""
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":")).encode("ascii")
