from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from hashlib import sha256
import json
import os
from pathlib import Path
from stat import S_ISDIR
from threading import Lock

import pytest

from baloot_platform.publishing import outcome
from baloot_platform.publishing.contracts import SlotHandoff, derive_intent_id
from baloot_platform.publishing.outcome import (
    CommandCustodyWriter, CommandReply, CustodyRefused, CustodyTimedOut, DayGrantIssue, DayGrantRevocation, DayHold, DispatchEvidence,
    FileSlotState, Intent, LedgerReadback, LedgerUpdate, PostProof, ResolutionEvidence, VerifiedDayGrant,
    custody_budget, history_receipt, load_terminal, reconcile_unknown, record_outcome, require_current_day_grant,
)


OPEN = "2030-01-01T12:00:00Z"
EMITTED = "2030-01-01T12:00:05Z"
ACK = "2030-01-01T12:00:07Z"
LATER = "2030-01-01T12:03:00Z"


def custody_clock():
    return datetime.fromisoformat(ACK)


sync_custody = partial(outcome.sync_custody, clock=custody_clock)


def ledger_bytes(rows):
    return json.dumps({"schemaVersion": 1, "records": rows}, sort_keys=True).encode()


@pytest.fixture
def intent():
    handoff = SlotHandoff(
        schema_version=1, slot_utc=OPEN, deadline_utc="2030-01-01T12:02:00Z", account_binding_sha256="a" * 64,
        day_pack_sha256="b" * 64, packet_id="1200-000000001-01", clip_sha256="c" * 64, caption_sha256="d" * 64,
        gate_decision="RELEASED", gate_audit_row_id="e" * 32, gate_audit_sha256="f" * 64,
        approval_authority_sha256="1" * 64, intent_id=derive_intent_id("a" * 64, OPEN),
    )
    return Intent(
        handoff, "2" * 64, "3" * 64, "4" * 64, sha256(ledger_bytes([])).hexdigest(),
        "https://example.test/@fixture-account/video/", OPEN,
    )


def evidence_for(intent, *, presses=1, pairs=1, ack=True, observed=ACK, with_post=True):
    post = None
    if with_post:
        post_id = "2" * 19
        post = PostProof(post_id, intent.permalink_prefix + post_id, intent.handoff.account_binding_sha256,
                         intent.handoff.caption_sha256)
    return DispatchEvidence(intent.sha256, "5" * 64, presses, pairs, ack, EMITTED, observed, post)


def claim(slot, intent):
    readback = slot.commit_once("intent", asdict(intent))
    assert readback.created
    assert readback.value == asdict(intent)


class FixtureLedger:
    """Synthetic canonical snapshot and exact readback for the custody port."""

    def __init__(self):
        self.snapshot = ledger_bytes([])
        self.imported = {}
        self.calls = 0

    def check_ready(self, intent_id, expected_ledger_sha256, *, budget=None):
        return sha256(self.snapshot).hexdigest() == expected_ledger_sha256

    def compare_and_append(self, update, *, budget=None):
        self.calls += 1
        intent = update.intent
        key = intent.handoff.intent_id
        effective = update.reconciliation or update.terminal
        proof = effective.observation if update.reconciliation else effective.evidence
        if self.readback(update) is not None:
            return
        rows = json.loads(self.snapshot)["records"]
        post = proof.post
        if post is not None and any(row["id"] == post.post_id for row in rows):
            raise CustodyRefused("post identity conflict")
        if sha256(self.snapshot).hexdigest() != intent.ledger_preimage_sha256:
            raise ValueError("stale preimage")
        new_row = {
            "platform": "TikTok", "status": effective.status, "slotUtc": intent.handoff.slot_utc,
            "artifactSha256": intent.handoff.clip_sha256, "captionSha256": intent.handoff.caption_sha256,
            "id": None if post is None else post.post_id, "url": None if post is None else post.url,
            "nativeSubmitPressPairs": proof.native_press_pairs,
        }
        self.snapshot = ledger_bytes([*rows, new_row])
        self.imported[key] = (update.sha256, new_row)

    def readback(self, update, *, budget=None):
        stored = self.imported.get(update.intent.handoff.intent_id)
        if stored is None:
            return None
        digest, row = stored
        if digest != update.sha256 or json.loads(self.snapshot)["records"].count(row) != 1:
            raise ValueError("committed row differs")
        return LedgerReadback(digest, sha256(self.snapshot).hexdigest())


def test_first_durable_terminal_wins_and_requires_matching_intent(tmp_path, intent):
    with FileSlotState(tmp_path).lock(intent.handoff.intent_id) as slot:
        with pytest.raises(ValueError, match="durable intent"):
            record_outcome(slot, intent, evidence_for(intent), ACK)
        claim(slot, intent)
        first = record_outcome(slot, intent, evidence_for(intent), ACK)
        assert first.status == "CONFIRMED"
        zero = evidence_for(intent, presses=0, pairs=0, ack=False, with_post=False)
        assert record_outcome(slot, intent, zero, LATER) == first
    with FileSlotState(tmp_path).lock(intent.handoff.intent_id) as slot:
        terminal = load_terminal(slot, intent)
        assert terminal == first and terminal.gate_audit_sha256 == intent.handoff.gate_audit_sha256
        assert terminal.intent_sha256 == intent.sha256 and terminal.evidence.post.url.startswith(intent.permalink_prefix)


@pytest.mark.parametrize("change", ["account", "caption", "url", "ack", "intent", "late", "partial"])
def test_confirmation_requires_scoped_pair_acknowledgement_and_exact_post(tmp_path, intent, change):
    proof = evidence_for(intent)
    if change in {"account", "caption", "url"}:
        field = {"account": "account_binding_sha256", "caption": "caption_sha256", "url": "url"}[change]
        proof = replace(proof, post=replace(proof.post, **{field: "0" * 64}))
    else:
        field, value = {
            "ack": ("acknowledged", None), "intent": ("intent_sha256", "8" * 64),
            "late": ("observed_at_utc", LATER), "partial": ("native_press_pairs", 0),
        }[change]
        proof = replace(proof, **{field: value})
    with FileSlotState(tmp_path).lock(intent.handoff.intent_id) as slot:
        claim(slot, intent)
        assert record_outcome(slot, intent, proof, LATER).status == "UNKNOWN"


def test_unknown_keeps_first_bytes_and_adds_attributed_read_only_receipt(tmp_path, intent, monkeypatch):
    state = FileSlotState(tmp_path)
    with state.lock(intent.handoff.intent_id) as slot:
        claim(slot, intent)
        first = record_outcome(slot, intent, evidence_for(intent, ack=None, with_post=False), ACK)
        assert first.status == "UNKNOWN"
        assert reconcile_unknown(slot, intent, lambda *_: None, lambda: LATER) is None
        writer = FixtureLedger()
        with pytest.raises(ValueError, match="verified reconciliation"):
            sync_custody(slot, writer, LedgerUpdate(intent, first, None))
        assert writer.calls == 0
    terminal_file = next(tmp_path.glob("*.terminal.json"))
    first_bytes = terminal_file.read_bytes()
    with state.lock(intent.handoff.intent_id) as slot:
        proof = evidence_for(intent, observed=LATER, ack=None)
        resolution = reconcile_unknown(slot, intent, lambda *_: ResolutionEvidence("5" * 64, proof), lambda: LATER)
        assert resolution.status == "CONFIRMED"
        assert resolution.unknown_sha256 == first.sha256
        assert resolution.observer_sha256 == "5" * 64
        assert reconcile_unknown(slot, intent, lambda *_: pytest.fail("repeated observation"), lambda: LATER) == resolution
        writer = FixtureLedger()
        snapshot = writer.snapshot
        update = LedgerUpdate(intent, first, resolution)
        assert sync_custody(slot, writer, update) == "UNKNOWN"
        assert sync_custody(slot, writer, update, read_only=False) == "UNKNOWN"
        assert slot.read("custody-attempt") is None and writer.calls == 0
        assert writer.snapshot == snapshot

        def protected_readback(candidate, *, budget):
            assert candidate == update
            return LedgerReadback(update.sha256, "8" * 64)

        monkeypatch.setattr(writer, "readback", protected_readback)
        assert sync_custody(slot, writer, update) == "VERIFIED"
        assert slot.read("custody-attempt") is None and writer.calls == 0
        assert writer.snapshot == snapshot
    assert terminal_file.read_bytes() == first_bytes


@pytest.mark.parametrize("press_observed", [False, True])
def test_later_zero_press_proof_cannot_erase_a_known_press(tmp_path, intent, press_observed):
    with FileSlotState(tmp_path).lock(intent.handoff.intent_id) as slot:
        claim(slot, intent)
        proof = evidence_for(intent, presses=1, pairs=0, ack=None, with_post=False) if press_observed else None
        terminal = record_outcome(slot, intent, proof, ACK)
        assert terminal.status == "UNKNOWN"
        zero = evidence_for(intent, presses=0, pairs=0, ack=False, observed=LATER, with_post=False)
        resolved = reconcile_unknown(slot, intent, lambda *_: ResolutionEvidence("5" * 64, zero), lambda: LATER)
        if press_observed:
            assert resolved is None
        else:
            assert resolved.status == "NOT_POSTED"
            assert resolved.observation.post is None


def test_repeated_ledger_import_and_conflicting_post_id(tmp_path, intent):
    writer = FixtureLedger()
    state = FileSlotState(tmp_path)
    with state.lock(intent.handoff.intent_id) as slot:
        claim(slot, intent)
        first = record_outcome(slot, intent, evidence_for(intent), ACK)
        update = LedgerUpdate(intent, first, None)
        assert sync_custody(slot, writer, update) == "VERIFIED"
        assert sync_custody(slot, writer, update) == "VERIFIED"
    rows = json.loads(writer.snapshot)["records"]
    assert writer.calls == len(rows) == 1
    with state.lock(intent.handoff.intent_id) as slot:
        stale = replace(intent, ledger_preimage_sha256="9" * 64)
        with pytest.raises(ValueError, match="durable intent"):
            sync_custody(slot, writer, LedgerUpdate(stale, first, None))
    conflicting_handoff = replace(
        intent.handoff, account_binding_sha256="9" * 64, intent_id=derive_intent_id("9" * 64, OPEN),
    )
    conflicting_intent = replace(
        intent, handoff=conflicting_handoff, ledger_preimage_sha256=sha256(writer.snapshot).hexdigest(),
    )
    with state.lock(conflicting_handoff.intent_id) as slot:
        claim(slot, conflicting_intent)
        conflict = record_outcome(slot, conflicting_intent, evidence_for(conflicting_intent), ACK)
        assert conflict.status == "CONFIRMED"
        conflicting_update = LedgerUpdate(conflicting_intent, conflict, None)
        assert sync_custody(slot, writer, conflicting_update) == "REFUSED"
        assert sync_custody(slot, writer, conflicting_update, read_only=True) == "REFUSED"
    assert writer.calls == 2
    assert json.loads(writer.snapshot)["records"] == rows


def test_crash_after_custody_attempt_link_reopens_read_only(tmp_path, intent, monkeypatch):
    writer = FixtureLedger()
    state = FileSlotState(tmp_path)
    commit = outcome._FileSlot.commit_once

    def interrupt_custody_commit(slot, record, value):
        saved = commit(slot, record, value)
        if record == "custody-attempt":
            raise OSError("injected interrupt after attempt commit")
        return saved

    with state.lock(intent.handoff.intent_id) as slot:
        claim(slot, intent)
        terminal = record_outcome(slot, intent, evidence_for(intent), ACK)
        update = LedgerUpdate(intent, terminal, None)
        with monkeypatch.context() as faults:
            faults.setattr(outcome._FileSlot, "commit_once", interrupt_custody_commit)
            with pytest.raises(OSError, match="injected interrupt"):
                sync_custody(slot, writer, update)
    with state.lock(intent.handoff.intent_id) as slot:
        assert sync_custody(slot, writer, update) == "UNKNOWN"
        assert writer.calls == 0


@pytest.mark.parametrize("boundary", ["write", "file-fsync", "link", "directory-fsync", "readback"])
def test_file_commit_refuses_partial_receipt_and_reopens_after_fault(tmp_path, intent, monkeypatch, boundary):
    state = FileSlotState(tmp_path)
    original_tempfile = outcome.NamedTemporaryFile
    original_fsync = os.fsync
    original_read_bytes = Path.read_bytes

    @contextmanager
    def short_write(*args, **kwargs):
        with original_tempfile(*args, **kwargs) as stream:
            stream.write = lambda payload: len(payload) - 1
            yield stream

    def injected_fsync(fd):
        directory = S_ISDIR(os.fstat(fd).st_mode)
        if (boundary == "file-fsync" and not directory) or (
            boundary == "directory-fsync" and directory and list(tmp_path.glob("*.intent.json"))
        ):
            raise OSError("injected fsync failure")
        return original_fsync(fd)

    def failed_link(*args):
        raise OSError("injected link failure")

    def unreadable(path):
        if path.name.endswith(".intent.json"):
            raise OSError("injected readback failure")
        return original_read_bytes(path)

    with state.lock(intent.handoff.intent_id) as slot:
        with monkeypatch.context() as faults:
            if boundary == "write":
                faults.setattr(outcome, "NamedTemporaryFile", short_write)
            elif boundary in {"file-fsync", "directory-fsync"}:
                faults.setattr(os, "fsync", injected_fsync)
            elif boundary == "link":
                faults.setattr(os, "link", failed_link)
            else:
                faults.setattr(Path, "read_bytes", unreadable)
            with pytest.raises(OSError):
                slot.commit_once("intent", asdict(intent))
    with state.lock(intent.handoff.intent_id) as slot:
        if boundary in {"directory-fsync", "readback"}:
            assert slot.read("intent") == asdict(intent)
            assert not slot.commit_once("intent", asdict(intent)).created
        else:
            assert slot.read("intent") is None
            claim(slot, intent)


def encode_reply(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode("ascii") + b"\n"


@dataclass
class GrantJournalFixture:
    head: str
    snapshot: VerifiedDayGrant | None
    grant_sha256: str
    master_issuer_sha256: str = "a" * 64

    def current_head_sha256(self, *, timeout_seconds):
        return self.head

    def read_verified(self, grant_sha256, *, head_sha256, timeout_seconds):
        assert (grant_sha256, head_sha256) == (self.grant_sha256, self.head)
        return self.snapshot

    def append_revocation(self):
        revoked_head = "f" * 64
        issue = self.snapshot.issue
        self.snapshot = VerifiedDayGrant(revoked_head, issue, DayGrantRevocation(revoked_head, issue.entry_sha256))
        self.head = revoked_head


def grant_journal(intent):
    head, master = "6" * 64, "a" * 64
    handoff = intent.handoff
    issue = DayGrantIssue(
        head, master, intent.grant_sha256, handoff.account_binding_sha256, handoff.day_pack_sha256,
        (handoff.slot_utc,), LATER,
    )
    return GrantJournalFixture(head, VerifiedDayGrant(head, issue, None), intent.grant_sha256, master)


def command_writer(exchange, intent):
    return CommandCustodyWriter(exchange, grant_journal(intent), lambda: datetime.fromisoformat(ACK))


def absence_reply(update):
    return CommandReply(4, encode_reply({"present": False, "update_sha256": update.sha256}))


@pytest.mark.parametrize("grant_state", [
    "active", "missing", "different", "expired", "short-window", "revoked", "receiver-revoked", "stale-head",
    "invalid-head", "other-issuer", "wrong-account", "wrong-pack", "unapproved-slot",
])
def test_writer_command_enforces_independent_grant_at_append(tmp_path, intent, grant_state):
    writer = FixtureLedger()
    receiver_lock = Lock()
    receiver_journal = grant_journal(intent)
    calls = []
    journal = grant_journal(intent)
    issue_override = {
        "different": ("grant_sha256", "9" * 64),
        "expired": ("expires_at_utc", ACK),
        "short-window": ("expires_at_utc", "2030-01-01T12:01:00Z"),
        "other-issuer": ("issuer_sha256", "9" * 64),
        "wrong-account": ("account_binding_sha256", "9" * 64),
        "wrong-pack": ("day_pack_sha256", "9" * 64),
        "unapproved-slot": ("slots_utc", ("2030-01-01T15:00:00Z",)),
    }.get(grant_state)
    if issue_override is not None:
        field, value = issue_override
        journal.snapshot = replace(journal.snapshot, issue=replace(journal.snapshot.issue, **{field: value}))
    elif grant_state == "missing":
        journal.snapshot = None
    elif grant_state == "revoked":
        journal.append_revocation()
    elif grant_state == "stale-head":
        # A replayed snapshot omits the revocation now present at the current sealed head.
        old_snapshot = journal.snapshot
        journal.append_revocation()
        journal.snapshot = old_snapshot
    elif grant_state == "invalid-head":
        journal.head = "unavailable"

    def clock():
        return datetime.fromisoformat(ACK)

    def exchange(raw, timeout):
        request = json.loads(raw)
        assert raw == encode_reply(request)[:-1]
        assert request["schema_version"] == 1
        operation = request["operation"]
        calls.append(operation)
        if operation == "check_ready":
            assert request["intent_id"] == intent.handoff.intent_id
            return CommandReply(0, b'{"ready":true}\n')
        request_update = request["update"]
        assert request_update == asdict(update)
        if operation == "compare_and_append":
            assert request["day_grant_sha256"] == intent.grant_sha256
            with receiver_lock:
                if grant_state == "receiver-revoked":
                    receiver_journal.append_revocation()
                try:
                    require_current_day_grant(receiver_journal, update.intent, clock)
                except CustodyRefused:
                    return CommandReply(2, b"")
                writer.compare_and_append(update)
                return CommandReply(0, encode_reply(asdict(writer.readback(update))))
        proof = writer.readback(update)
        return absence_reply(update) if proof is None else CommandReply(10, encode_reply(asdict(proof)))

    command = CommandCustodyWriter(exchange, journal, clock)
    with FileSlotState(tmp_path).lock(intent.handoff.intent_id) as slot:
        claim(slot, intent)
        terminal = record_outcome(slot, intent, evidence_for(intent), ACK)
        update = LedgerUpdate(intent, terminal, None)
        budget = custody_budget(datetime.fromisoformat(intent.handoff.deadline_utc), clock)
        assert command.check_ready(intent.handoff.intent_id, intent.ledger_preimage_sha256, budget=budget)
        assert sync_custody(slot, command, update) == ("VERIFIED" if grant_state == "active" else "REFUSED")
        assert writer.calls == (1 if grant_state == "active" else 0)
    if grant_state in ("active", "receiver-revoked"):
        assert calls == ["check_ready", "readback", "compare_and_append", "readback"]
    else:
        assert calls == ["check_ready", "readback", "readback"]


def test_custody_append_cannot_extend_the_sealed_slot_deadline(tmp_path, intent):
    expired = datetime.fromisoformat(intent.handoff.deadline_utc)
    writer = CommandCustodyWriter(
        lambda *_: pytest.fail("expired append reached transport"), grant_journal(intent), lambda: expired,
    )
    with FileSlotState(tmp_path).lock(intent.handoff.intent_id) as slot:
        claim(slot, intent)
        terminal = record_outcome(slot, intent, evidence_for(intent), ACK)
        with pytest.raises(CustodyTimedOut):
            writer.compare_and_append(LedgerUpdate(intent, terminal, None), budget=custody_budget(expired, lambda: expired, recovery=True))


@pytest.mark.parametrize("bad_reply", [
    CommandReply(2, b""), CommandReply(3, b""), CommandReply(4, b"unexpected"),
    CommandReply(10, b""), CommandReply(255, b""),
])
def test_readback_refusal_or_uncertainty_cannot_authorize_an_append(tmp_path, intent, bad_reply):
    def exchange(raw, timeout):
        assert json.loads(raw)["operation"] == "readback"
        return bad_reply

    with FileSlotState(tmp_path).lock(intent.handoff.intent_id) as slot:
        claim(slot, intent)
        terminal = record_outcome(slot, intent, evidence_for(intent), ACK)
        assert sync_custody(slot, command_writer(exchange, intent), LedgerUpdate(intent, terminal, None)) == "UNKNOWN"
        assert slot.read("custody-attempt") is None


@pytest.mark.parametrize("mode", ["empty", "wrong-update", "wrong-presence", "extra-field", "noncanonical"])
def test_readback_requires_request_bound_absence(tmp_path, intent, mode):
    with FileSlotState(tmp_path).lock(intent.handoff.intent_id) as slot:
        claim(slot, intent)
        terminal = record_outcome(slot, intent, evidence_for(intent), ACK)
        update = LedgerUpdate(intent, terminal, None)
        invalid = {
            "empty": b"",
            "wrong-update": encode_reply({"present": False, "update_sha256": "9" * 64}),
            "wrong-presence": encode_reply({"present": 0, "update_sha256": update.sha256}),
            "extra-field": encode_reply({"present": False, "update_sha256": update.sha256, "extra": False}),
            "noncanonical": b" " + absence_reply(update).stdout,
        }[mode]

        def exchange(raw, timeout):
            assert json.loads(raw)["operation"] == "readback"
            return CommandReply(4, invalid)

        assert sync_custody(slot, command_writer(exchange, intent), update) == "UNKNOWN"
        assert slot.read("custody-attempt") is None


def test_already_present_requires_exact_canonical_readback(tmp_path, intent):
    with FileSlotState(tmp_path).lock(intent.handoff.intent_id) as slot:
        claim(slot, intent)
        terminal = record_outcome(slot, intent, evidence_for(intent), ACK)
        update = LedgerUpdate(intent, terminal, None)
        proof = LedgerReadback(update.sha256, "8" * 64)
        replies = iter((absence_reply(update), CommandReply(10, encode_reply(asdict(proof))),
                        CommandReply(10, encode_reply(asdict(proof)))))
        assert sync_custody(slot, command_writer(lambda raw, timeout: next(replies), intent), update) == "VERIFIED"
        corrupt = command_writer(lambda raw, timeout: CommandReply(10, encode_reply(
            asdict(replace(proof, update_sha256="9" * 64))
        )), intent)
        assert sync_custody(slot, corrupt, update) == "UNKNOWN"


def test_gate_history_receipt_for_zero_has_pinned_slot_and_exact_counters(tmp_path, intent):
    with FileSlotState(tmp_path).lock(intent.handoff.intent_id) as slot:
        claim(slot, intent)
        proof = evidence_for(intent, presses=0, pairs=0, ack=False, with_post=False)
        terminal = record_outcome(slot, intent, proof, ACK)
        raw = history_receipt(LedgerUpdate(intent, terminal, None))
        row = json.loads(raw)
        assert raw == encode_reply(row)
        assert row["packetId"] == intent.handoff.packet_id and row["slotUtc"] == intent.handoff.slot_utc
        assert row["status"] == "NOT_POSTED" and row["utc"] == ACK
        assert type(row["nativeSubmitPresses"]) is type(row["nativeSubmitPressPairs"]) is int
        assert row["nativeSubmitPresses"] == row["nativeSubmitPressPairs"] == 0
        assert set(row).isdisjoint({"id", "url", "postId"})


def test_confirmed_history_receipt_binds_actual_caption_account_and_native_range(tmp_path, intent):
    proof = evidence_for(intent)
    with FileSlotState(tmp_path).lock(intent.handoff.intent_id) as slot:
        claim(slot, intent)
        terminal = record_outcome(slot, intent, proof, ACK)
        raw = history_receipt(LedgerUpdate(intent, terminal, None))
    assert raw == encode_reply({
        "account": "fixture-account", "actualPublicCaptionSha256": proof.post.caption_sha256,
        "artifactSha256": intent.handoff.clip_sha256, "captionSha256": intent.handoff.caption_sha256,
        "id": proof.post.post_id, "nativeSubmitPressPairs": 1, "nativeSubmitPresses": 1,
        "packetId": intent.handoff.packet_id, "platform": "TikTok", "postedAtUtcRange": [EMITTED, ACK],
        "slotUtc": OPEN, "status": "POSTED_ACTUAL_CAPTION_CONFIRMED", "url": proof.post.url, "utc": ACK,
    })
    reversed_proof = replace(proof, started_at_utc=LATER)
    with pytest.raises(ValueError, match="proof mismatch"):
        history_receipt(LedgerUpdate(intent, replace(terminal, evidence=reversed_proof), None))


def test_confirmed_history_rejects_a_bound_but_noncanonical_permalink(tmp_path, intent):
    intent = replace(intent, permalink_prefix="https://example.test/@fixture-account/other/")
    with FileSlotState(tmp_path).lock(intent.handoff.intent_id) as slot:
        claim(slot, intent)
        terminal = record_outcome(slot, intent, evidence_for(intent), ACK)
        with pytest.raises(ValueError, match="canonical account permalink"):
            history_receipt(LedgerUpdate(intent, terminal, None))


def test_custody_refusal_is_durable_before_second_readback(tmp_path, intent):
    state = FileSlotState(tmp_path)
    calls = []
    with state.lock(intent.handoff.intent_id) as slot:
        claim(slot, intent)
        terminal = record_outcome(slot, intent, evidence_for(intent), ACK)
        update = LedgerUpdate(intent, terminal, None)

        def interrupted(raw, timeout):
            calls.append(json.loads(raw)["operation"])
            if len(calls) == 1:
                return absence_reply(update)
            if len(calls) == 2:
                return CommandReply(2, b"")
            raise KeyboardInterrupt()

        with pytest.raises(KeyboardInterrupt):
            sync_custody(slot, command_writer(interrupted, intent), update)
        assert slot.read("custody-refusal") == {"update_sha256": update.sha256}

    def read_only(raw, timeout):
        assert json.loads(raw)["operation"] == "readback"
        return absence_reply(update)

    with state.lock(intent.handoff.intent_id) as slot:
        assert sync_custody(slot, command_writer(read_only, intent), update, read_only=True) == "REFUSED"
    assert calls == ["readback", "compare_and_append", "readback"]


def test_cleared_day_receipt_can_be_replaced_only_by_a_later_hold(tmp_path):
    binding = "a" * 64
    later_slot = "2030-01-01T18:00:00Z"
    first = DayHold(binding, OPEN, derive_intent_id(binding, OPEN))
    later = DayHold(binding, later_slot, derive_intent_id(binding, later_slot))
    with FileSlotState(tmp_path).lock("f" * 64) as account:
        assert account.hold_day(first) == first
        assert account.hold_day(later) == first
        assert account.hold_day(later, cleared=first) == later
        with pytest.raises(ValueError, match="clearance binding"):
            account.hold_day(first, cleared=later)
        assert list(account.day_holds()) == [later]
