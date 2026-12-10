import json
import os
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from fractions import Fraction
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from hypothesis import given, strategies as st

from baloot_platform.research import slot_sequencer as sequencer

SLOTS = [f"2030-01-02T{hour:02d}:00:00Z" for hour in (9, 12, 15, 18)]
MECHANISMS = ("LEAD", "FOLLOW_SUIT_CAPTURE")


def route(slot, mechanism, label, binding=None):
    return sequencer.Route(
        Path(f"packet-{label}"),
        datetime.fromisoformat(slot),
        {
            "slotUtc": slot,
            "exactStateId": label,
            "account": "synthetic-user",
            "opener": {"mechanism": mechanism},
            **(binding or {}),
        },
        {
            "opusMediaQa": {"receipt": {"path": "qa.json"}},
            "R": {"receipt": {"path": "proof.json"}},
        },
        "2030-01-01",
        Fraction(75 if mechanism == MECHANISMS[0] else 70),
        Fraction(25),
        25,
        50,
        True,
    )


@pytest.fixture
def cli(monkeypatch, tmp_path):
    ledger = tmp_path / "ledger.json"
    ledger.write_text('{"records": []}', encoding="utf-8")
    policy = tmp_path / "gate" / "policy.md"
    policy.parent.mkdir()
    policy.write_text("synthetic policy", encoding="utf-8")
    gate_path = policy.with_name("gate.py")
    gate_path.write_text("synthetic gate", encoding="utf-8")
    payloads = {
        "buffer": {"routes": []},
        "pool": {},
        "private": {},
        "evidence": {"scope": "STANDING_TIKTOK"},
    }

    class Reject(ValueError):
        pass

    def read(path, expected):
        if path.name == "evidence" and expected != "evidence-digest":
            raise Reject("INPUT_SHA_MISMATCH")
        return json.dumps(payloads[path.name]).encode()

    gate = SimpleNamespace(
        LEDGER=ledger,
        Inputs=lambda: SimpleNamespace(read=read),
        Reject=Reject,
        CAPTION_POOL_SHA="pool-digest",
        PRIVATE=Path("private"),
        PRIVATE_SHA="private-digest",
        parse=json.loads,
        utc=datetime.fromisoformat,
        CONFIRMED="POSTED_ACTUAL_CAPTION_CONFIRMED",
    )
    monkeypatch.setattr(
        sequencer, "GATE_SHA", sha256(gate_path.read_bytes()).hexdigest()
    )
    monkeypatch.setattr(
        sequencer, "POLICY_SHA", sha256(policy.read_bytes()).hexdigest()
    )
    monkeypatch.setattr(sequencer, "load_gate", lambda *args: gate)
    inventory = [
        route(slot, mechanism, f"{i}-{j}")
        for i, slot in enumerate(SLOTS)
        for j, mechanism in enumerate(MECHANISMS)
    ]
    for candidate in inventory:
        candidate.binding.update(
            {
                "deal": "deal",
                "dealHash": "deal-digest",
                "mediaSha256": "media-digest",
                "captionSha256": "caption-digest",
                "contract": "sun",
                "trickBand": "1-8",
            }
        )
        candidate.binding["opener"].update(sha256="opener-digest", family="family")
    monkeypatch.setattr(sequencer, "released_routes", lambda *args: inventory)

    def eligible_rank(_gate, _inputs, history, candidate, _slot):
        posts = history["records"]
        if posts and posts[-1]["mechanism"] == candidate.mechanism:
            return None
        return (-candidate.base,)

    monkeypatch.setattr(sequencer, "eligible_rank", eligible_rank)
    output = tmp_path / "plan.json"
    argv = [
        "--buffer",
        "buffer",
        "--buffer-sha",
        "buffer-digest",
        "--ledger",
        str(ledger),
        "--caption-pool",
        "pool",
        "--gate",
        str(gate_path),
        "--policy",
        str(policy),
        "--account",
        "synthetic-user",
        "--evidence",
        "evidence",
        "--evidence-sha",
        "evidence-digest",
        "--output",
        str(output),
        "--slots",
        *SLOTS,
    ]
    return inventory, output, argv


@given(st.permutations(tuple(range(8))))
def test_full_buffer_is_ranked_independently_of_input_order(order):
    slots = list(map(datetime.fromisoformat, SLOTS))
    inventory = [
        route(slot, mechanism, f"{i}-{j}")
        for i, slot in enumerate(SLOTS)
        for j, mechanism in enumerate(MECHANISMS)
    ]

    def rank(candidate, prior):
        if prior and prior[-1].mechanism == candidate.mechanism:
            return None
        return (-candidate.base,)

    plan = sequencer.choose_slots([inventory[i] for i in order], slots, rank)
    assert [(primary.slot, fallback.slot) for primary, fallback in plan] == [
        (slot, slot) for slot in slots
    ]
    assert plan == [
        (inventory[2 * i + i % 2], inventory[2 * i + 1 - i % 2])
        for i in range(len(slots))
    ]


def test_repeated_clip_at_separate_slots_counts_once_in_buffer_coverage():
    first, second = (route(slot, MECHANISMS[0], "shared-state") for slot in SLOTS[:2])
    second = replace(second, packet=Path("packet-shared-state-second-slot"))
    assert sequencer.coverage_by_day([first, second], []) == [
        {
            "releasedDay": first.released_day,
            "releasedClips": 1,
            "distinctMechanisms": 1,
            "candidateSlots": 2,
            "primarySlots": 0,
            "fallbackSlots": 0,
        }
    ]


@pytest.mark.parametrize("portable", [False, True], ids=["r7", "portable"])
def test_released_buffer_checks_packet_binding_and_status(
    tmp_path, monkeypatch, portable
):
    deal_number = "000000001-01" if portable else "test"
    packet = tmp_path / f"0900-{deal_number}"
    packet.mkdir()
    opener = {
        "mechanism": MECHANISMS[0],
        "family": "synthetic-family",
        "sha256": "opener",
    }
    receipt = {"path": "synthetic-proof", "sha256": "proof"}
    binding = {
        "packetId": packet.name,
        "dealNumber": deal_number,
        "slotUtc": SLOTS[0],
        "account": "synthetic-user",
        "canonicalLedgerReadOnly": "ledger.json",
        "platforms": ["TikTok"],
        "authorizedPlatforms": ["TikTok"],
        "exactStateId": "state",
        "deal": "deal",
        "dealHash": "deal-digest",
        "mediaSha256": "media",
        "captionSha256": "caption",
        "opener": opener,
        "familyEvidence": {"selectedAction": "card"},
    }
    clip = {
        "clipId": deal_number,
        "slots": [{"packetId": packet.name, "slotUtc": SLOTS[0]}],
        **{
            key: binding[key]
            for key in ("exactStateId", "deal", "dealHash", "captionSha256")
        },
        "mechanism": opener["mechanism"],
        "family": opener["family"],
        "visibleOpenerSha256": opener["sha256"],
        "mp4Sha256": binding["mediaSha256"],
        "R": {"receipt": receipt},
        "unroundedScore": {"baseExact": 75},
    }
    evidence = {
        "files": {
            name: name for name in ("releaseRequests", "candidateIndex", "a2Index")
        },
        "packets": {packet.name: "binding"},
    }
    pinned = {
        "releaseRequests": {"clips": [clip]},
        "candidateIndex": {
            "ranking": [
                {
                    "shortId": deal_number,
                    "fixtureSha256": "fixture",
                    "B": {"difficultyPrior": 50},
                }
            ]
        },
        "a2Index": {"receipts": [{"id": deal_number, "receiptSha256": "proof"}]},
        "binding": binding,
    }
    gate = SimpleNamespace(
        LEDGER=Path("ledger.json"),
        MECHANISMS=MECHANISMS,
        utc=datetime.fromisoformat,
        unique=lambda rows, key, value: next(row for row in rows if row[key] == value),
        opener_hash=lambda opener: opener["sha256"],
        bound_asset=lambda *args: {"caption": "caption"},
        sha_text=lambda caption: caption,
        check_caption=lambda *args: [],
        check_viewer=lambda *args: {},
        score_components=lambda *args: (Fraction(25), 25, Fraction(75)),
    )

    def read_pin(pin, *, retained=False, **kwargs):
        if pin == receipt:
            assert retained == portable
            return {}
        return pinned[pin]

    inputs = SimpleNamespace(pinned=read_pin)
    if portable:
        monkeypatch.setattr(sequencer, "check_released_media", lambda *args: None)
        del gate.LEDGER
        legacy_ledger = "X:/synthetic/ledger.json"
        binding.update(
            canonicalLedgerReadOnly=legacy_ledger, rendererKind="native-manifest-v1"
        )
        inputs.locations = {"canonicalLedger": "ledger.json"}
        inputs.local_path = lambda path: Path(path).resolve(strict=True)
        inputs.retained_relative = {legacy_ledger: "ledger.json", "other": "other"}.get
    item = {"status": "RELEASED", "releasedDay": "2030-01-02", "packet": str(packet)}
    buffer = {
        "schemaVersion": 1,
        "routes": [item, {"status": "NEVER_POST"}],
    }
    args = (gate, inputs, buffer, evidence, {}, {}, binding["account"])
    assert len(sequencer.released_routes(*args)) == 1
    if portable:
        binding["canonicalLedgerReadOnly"] = "other"
        with pytest.raises(sequencer.PlanError, match="^INVALID_RELEASED_ROUTE$"):
            sequencer.released_routes(*args)
        binding["canonicalLedgerReadOnly"] = legacy_ledger
    buffer["routes"].append(dict(item))
    with pytest.raises(sequencer.PlanError, match="^INVALID_RELEASED_ROUTE$"):
        sequencer.released_routes(*args)


@pytest.mark.parametrize(
    "indices", [(0, 0, 2, 3), (1, 0, 2, 3)], ids=["duplicate", "unsorted"]
)
def test_cli_rejects_non_increasing_slots(cli, capsys, indices):
    _, output, argv = cli
    argv[argv.index("--slots") + 1 :] = [SLOTS[i] for i in indices]
    assert sequencer.main(argv) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "INVALID_DAILY_SLOTS"
    assert not output.exists()


@pytest.mark.parametrize("count", [3, 5])
def test_cli_requires_exactly_four_slots(cli, capsys, count):
    _, output, argv = cli
    argv[argv.index("--slots") + 1 :] = [*SLOTS, "2030-01-02T21:00:00Z"][:count]
    assert sequencer.main(argv) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "INVALID_ARGUMENTS"
    assert not output.exists()


@pytest.mark.parametrize("offset_us", [-1, 0, 1], ids=["before", "exact", "after"])
def test_only_the_exact_slot_route_enters_the_plan(cli, capsys, offset_us):
    inventory, output, argv = cli
    fallback = inventory[1]
    slot = fallback.slot + timedelta(microseconds=offset_us)
    inventory[1] = replace(
        fallback, slot=slot, binding={**fallback.binding, "slotUtc": slot.isoformat()}
    )
    assert sequencer.main(argv) == int(offset_us != 0)
    report = json.loads(capsys.readouterr().out)
    if offset_us:
        assert report["reason"] == "SLOT_NO_DIFFERENT_MECHANISM_FALLBACK"
        assert report["slotUtc"] == SLOTS[0]
        assert not output.exists()
    else:
        assert report["plannedSlots"] == 4
        assert (
            json.loads(output.read_bytes())["slots"][0]["fallback"]["slot"]
            == slot.isoformat()
        )


@pytest.mark.parametrize(
    ("wall_start", "step_seconds", "utc_start", "accepted"),
    [
        ("2032-02-29T12:00:00", 3 * 3600, "2032-02-29T09:00:00Z", True),
        ("2032-02-29T00:00:00", 1, "2032-02-28T21:00:00Z", True),
        ("2032-02-29T23:59:58", 1, "2032-02-29T20:59:58Z", True),
        ("2032-02-29T02:59:58", 1, "2032-02-28T23:59:58Z", False),
    ],
    ids=[
        "four-fixed-times",
        "local-leap-day",
        "cross-local-midnight",
        "cross-utc-midnight",
    ],
)
def test_fixed_utc_plus_three_slots_use_the_utc_day(
    cli, capsys, wall_start, step_seconds, utc_start, accepted
):
    inventory, output, argv = cli
    local = datetime.fromisoformat(wall_start).replace(
        tzinfo=timezone(timedelta(hours=3))
    )
    slots = [
        (local + timedelta(seconds=i * step_seconds)).astimezone(UTC) for i in range(4)
    ]
    slot_args = [slot.isoformat().replace("+00:00", "Z") for slot in slots]
    assert slot_args[0] == utc_start
    argv[argv.index("--slots") + 1 :] = slot_args
    for i, candidate in enumerate(inventory):
        inventory[i] = replace(
            candidate,
            slot=slots[i // 2],
            binding={**candidate.binding, "slotUtc": slot_args[i // 2]},
        )

    assert sequencer.main(argv) == int(not accepted)
    report = json.loads(capsys.readouterr().out)
    if accepted:
        assert report["dayUtc"] == utc_start[:10]
        assert [
            row["slotUtc"] for row in json.loads(output.read_bytes())["slots"]
        ] == slot_args
    else:
        assert report["reason"] == "INVALID_DAILY_SLOTS"
        assert not output.exists()


@pytest.mark.parametrize(
    ("remove", "reason", "failed_slot"),
    [
        (list(range(8)), "INSUFFICIENT_DISTINCT_MECHANISMS", None),
        ([1, 3, 5, 7], "INSUFFICIENT_DISTINCT_MECHANISMS", None),
        ([1], "SLOT_NO_DIFFERENT_MECHANISM_FALLBACK", SLOTS[0]),
    ],
)
def test_daily_hard_fail(cli, capsys, remove, reason, failed_slot):
    inventory, output, argv = cli
    inventory[:] = [row for index, row in enumerate(inventory) if index not in remove]
    assert sequencer.main(argv) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["reason"] == reason
    assert report.get("slotUtc") == failed_slot
    coverage = report["coverageByReleasedDay"]
    if inventory:
        assert coverage[0]["primarySlots"] == 0
    else:
        assert coverage == []
    assert not output.exists()


def test_valid_plan_publishes_coverage_and_standing_gate_arguments(
    cli, capsys, monkeypatch
):
    inventory, output, argv = cli
    rank = Mock(wraps=sequencer.eligible_rank)
    monkeypatch.setattr(sequencer, "eligible_rank", rank)
    assert sequencer.main(argv) == 0
    public_report = capsys.readouterr().out
    assert "synthetic-user" not in public_report and "packet-" not in public_report
    report = json.loads(public_report)
    assert report == {
        "status": "PLAN_READY",
        "platform": "TikTok",
        "dayUtc": "2030-01-02",
        "gateScriptSha256": sequencer.GATE_SHA,
        "gatePolicySha256": sequencer.POLICY_SHA,
        "evidenceScope": "STANDING_TIKTOK",
        "plannedSlots": 4,
        "coverageByReleasedDay": [
            {
                "releasedDay": "2030-01-01",
                "releasedClips": 8,
                "distinctMechanisms": 2,
                "candidateSlots": 4,
                "primarySlots": 4,
                "fallbackSlots": 4,
            }
        ],
    }
    plan = json.loads(output.read_bytes())
    assert plan["gatePolicySha256"] == sequencer.POLICY_SHA
    assert plan["gateScriptSha256"] == sequencer.GATE_SHA
    assert [row["slotUtc"] for row in plan["slots"]] == SLOTS
    histories = {
        (
            candidate.binding["exactStateId"],
            tuple(post["exactStateId"] for post in ledger["records"]),
        )
        for _, _, ledger, candidate, _ in (call.args for call in rank.call_args_list)
    }
    primaries = []
    for i, row in enumerate(plan["slots"]):
        primary, fallback = inventory[2 * i + i % 2], inventory[2 * i + 1 - i % 2]
        assert primary.mechanism != fallback.mechanism
        for label, candidate, history in (
            ("primary", primary, primaries),
            ("fallback", fallback, primaries[:-1]),
        ):
            assert (candidate.binding["exactStateId"], tuple(history)) in histories
            assert row[label] == {
                "packet": str(candidate.packet),
                "slot": SLOTS[i],
                "qa": "qa.json",
                "proof": "proof.json",
                "ledger": argv[argv.index("--ledger") + 1],
                "studio-account": "synthetic-user",
                "evidence": "evidence",
                "evidence-sha": "evidence-digest",
            }
        primaries.append(primary.binding["exactStateId"])
    assert sequencer.main(argv) == 1
    assert json.loads(output.read_bytes()) == plan


@pytest.mark.parametrize("change_locations", [False, True])
def test_portable_cli_binds_planning_receipt(
    cli, capsys, monkeypatch, change_locations
):
    _, output, argv = cli
    root = output.parent
    manifest = root / "locations.json"
    manifest.write_bytes(b'{"schemaVersion": 2}')
    manifest_sha = sha256(manifest.read_bytes()).hexdigest()
    ledger = root / "ledger.json"
    evidence = root / "evidence"
    evidence.touch()
    argv[argv.index("--evidence") + 1] = str(evidence)
    for flag, name in (("--buffer", "buffer"), ("--caption-pool", "pool")):
        path = root / name
        path.touch()
        argv[argv.index(flag) + 1] = str(path)
    gate = sequencer.load_gate()
    del gate.LEDGER, gate.PRIVATE
    inputs = gate.Inputs()
    inputs.locations = {
        "canonicalLedger": ledger.name,
        "tiktokOrigin": "https://example.test",
    }
    inputs.hashes = {}
    inputs.path = inputs.retained_path = lambda relative: root / relative
    inputs.local_path = lambda path: Path(path).resolve(strict=True)
    gate.load_locations = lambda *args: inputs.locations
    gate.ledger_location = lambda args, locations: inputs.path(
        locations["canonicalLedger"]
    )
    read = inputs.read

    def read_input(path, expected=None):
        if path == evidence:
            return b'{"schemaVersion": 2, "scope": "STANDING_TIKTOK"}'
        if path == ledger:
            return path.read_bytes()
        return read(path, expected)

    inputs.read = read_input
    monkeypatch.setattr(sequencer, "check_standing_catalog", lambda *args: None)
    pins = {"gateSha256": sequencer.GATE_SHA, "policySha256": sequencer.POLICY_SHA}
    monkeypatch.setattr(sequencer, "GATE_SHA", "0" * 64)
    monkeypatch.setattr(sequencer, "POLICY_SHA", "0" * 64)
    monkeypatch.setattr(sequencer, "portable_gate_pins", lambda: pins)

    def load(args, expected, *, input_files):
        assert expected == pins
        assert args.locations == manifest and args.locations_sha == manifest_sha
        input_files.pin(args.gate, pins["gateSha256"])
        input_files.pin(args.policy, pins["policySha256"])
        input_files.pin(manifest, manifest_sha)
        input_files.pin(ledger, sha256(ledger.read_bytes()).hexdigest())
        input_files.bind_ledger(args, inputs, ledger)
        return gate, (
            inputs,
            Path("private"),
            {**pins, "locationsSha256": manifest_sha},
        )

    monkeypatch.setattr(sequencer, "load_portable_gate", load)
    rank = sequencer.eligible_rank

    def check_rank(gate, inputs, projected, candidate, slot):
        for row in projected["records"]:
            assert (
                row["url"] == f"https://example.test/@synthetic-user/video/{row['id']}"
            )
        if change_locations:
            manifest.write_bytes(b"changed")
        return rank(gate, inputs, projected, candidate, slot)

    monkeypatch.setattr(sequencer, "eligible_rank", check_rank)
    argv += ["--locations", str(manifest), "--locations-sha", manifest_sha]
    if change_locations:
        assert sequencer.main(argv) == 1
        assert (
            json.loads(capsys.readouterr().out)["reason"]
            == "GATE_LOCATIONS_CHANGED_DURING_PLANNING"
        )
        assert not output.exists()
        return

    assert sequencer.main(argv) == 0
    plan = json.loads(output.read_bytes())
    report = json.loads(capsys.readouterr().out)
    assert plan["schemaVersion"] == 2
    for receipt in (plan, report):
        assert receipt["postingAuthorized"] is False
        assert receipt["gateScriptSha256"] == pins["gateSha256"]
        assert receipt["gatePolicySha256"] == pins["policySha256"]
        assert receipt["locationsSha256"] == manifest_sha
    for slot in plan["slots"]:
        for label in ("primary", "fallback"):
            arguments = slot[label]
            assert arguments["locations"] == str(manifest)
            assert arguments["locations-sha"] == manifest_sha
            assert arguments["qa"] == str(root / "qa.json")
            assert arguments["proof"] == str(root / "proof.json")
            assert arguments["ledger"] == str(ledger)
            assert "media-qa-approval" not in arguments
    assert sequencer.main(argv) == 1
    assert json.loads(output.read_bytes()) == plan


@pytest.mark.parametrize("flag", ["--locations", "--locations-sha"])
def test_portable_cli_requires_both_location_arguments(cli, capsys, flag):
    _, output, argv = cli
    assert sequencer.main([*argv, flag, "synthetic"]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "INVALID_ARGUMENTS"
    assert not output.exists()


def test_handoff_validation_finishes_before_publication(tmp_path):
    output = tmp_path / "plan.json"
    competing = b"another writer's handoff"

    @contextmanager
    def custody_changes():
        yield
        assert not output.exists()
        output.write_bytes(competing)
        raise sequencer.PlanError("CANONICAL_LEDGER_CHANGED_DURING_PLANNING")

    with pytest.raises(sequencer.PlanError, match="CANONICAL_LEDGER_CHANGED"):
        sequencer.write_handoff(
            output, {"postingAuthorized": False}, validation=custody_changes
        )

    assert output.read_bytes() == competing
    assert list(tmp_path.iterdir()) == [output]


def test_handoff_link_preserves_concurrent_writer(tmp_path, monkeypatch):
    output = tmp_path / "plan.json"
    competing = b"another writer's handoff"
    link = os.link

    def link_after_competing_write(source, destination):
        output.write_bytes(competing)
        return link(source, destination)

    monkeypatch.setattr(sequencer.os, "link", link_after_competing_write)
    with pytest.raises(FileExistsError):
        sequencer.write_handoff(output, {"postingAuthorized": False})

    assert output.read_bytes() == competing
    assert list(tmp_path.iterdir()) == [output]


def test_legacy_handoff_is_complete_at_publication(tmp_path, monkeypatch):
    output = tmp_path / "plan.json"
    link = os.link
    fsync = os.fsync
    synced = False

    def track_sync(fd):
        nonlocal synced
        fsync(fd)
        synced = True

    def inspect_link(source, destination):
        assert Path(source).read_bytes() == b'{"postingAuthorized": false}\n'
        assert synced
        return link(source, destination)

    monkeypatch.setattr(sequencer.os, "fsync", track_sync)
    monkeypatch.setattr(sequencer.os, "link", inspect_link)
    sequencer.write_handoff(output, {"postingAuthorized": False})
    assert output.read_bytes() == b'{"postingAuthorized": false}\n'


def test_legacy_handoff_close_failure_leaves_destination_available(tmp_path, monkeypatch):
    output = tmp_path / "plan.json"
    temporary = sequencer.NamedTemporaryFile

    @contextmanager
    def fail_close(*args, **kwargs):
        with temporary(*args, **kwargs) as file:
            yield file
        raise OSError("synthetic close error")

    monkeypatch.setattr(sequencer, "NamedTemporaryFile", fail_close)
    with pytest.raises(OSError, match="synthetic close error"):
        sequencer.write_handoff(output, {"postingAuthorized": False})
    assert not output.exists()
    monkeypatch.setattr(sequencer, "NamedTemporaryFile", temporary)
    sequencer.write_handoff(output, {"postingAuthorized": False})
    assert output.is_file()


def test_search_chooses_highest_ranked_primary_that_can_complete_the_day():
    inventory = [
        route(slot, mechanism, f"{i}-{j}")
        for i, slot in enumerate(SLOTS)
        for j, mechanism in enumerate(MECHANISMS)
    ]

    def rank(candidate, prior):
        if (
            candidate.binding["slotUtc"] == SLOTS[1]
            and prior
            and prior[0].mechanism == MECHANISMS[0]
        ):
            return None
        return (-candidate.base,)

    plan = sequencer.choose_slots(
        inventory, list(map(datetime.fromisoformat, SLOTS)), rank
    )
    assert plan[0] == (inventory[1], inventory[0])


@pytest.mark.parametrize("which", ["SCRIPT", "POLICY"])
def test_gate_digest_mismatch_rejected_before_execution(which, monkeypatch, tmp_path):
    script, policy = tmp_path / "gate.py", tmp_path / "policy.md"
    script.write_text(
        "raise AssertionError('unapproved code executed')", encoding="utf-8"
    )
    policy.write_text("changed policy", encoding="utf-8")
    if which == "POLICY":
        monkeypatch.setattr(
            sequencer, "GATE_SHA", sha256(script.read_bytes()).hexdigest()
        )
    with pytest.raises(sequencer.PlanError, match=f"^GATE_{which}_DIGEST_MISMATCH$"):
        sequencer.load_gate(script, policy)


def test_equivalent_utc_slots_keep_the_exact_bound_gate_argument(cli, capsys):
    inventory, output, argv = cli
    argv[argv.index("--slots") + 1] = SLOTS[0].replace("Z", "+00:00")
    bound_slot = SLOTS[1].replace("Z", "+00:00")
    inventory[2].binding["slotUtc"] = bound_slot
    assert sequencer.main(argv) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["plannedSlots"] == 4
    assert report["coverageByReleasedDay"][0]["candidateSlots"] == 4
    plan = json.loads(output.read_bytes())
    assert plan["slots"][1]["primary"]["slot"] == SLOTS[1]
    assert plan["slots"][1]["fallback"]["slot"] == bound_slot


def test_cli_preserves_gate_rejection_reason(cli, capsys):
    _, output, argv = cli
    argv[argv.index("--evidence-sha") + 1] = "changed-digest"
    assert sequencer.main(argv) == 1
    assert json.loads(capsys.readouterr().out) == {
        "status": "PLAN_REJECTED",
        "reason": "INPUT_SHA_MISMATCH",
    }
    assert not output.exists()


@pytest.fixture(scope="module")
def r7():
    path = os.environ.get("BALOOT_R7_GATE_TEST")
    if not path:
        pytest.skip(
            "approved external gate installation is required for the r7 compatibility tests"
        )
    script = Path(path)
    return sequencer.load_gate(script, script.parents[1] / "RELEASE-GATE-POLICY.md")


def synthetic_caption_history(gate):
    rows = []
    for i, card in enumerate(
        (
            "C7",
            "C8",
            "C9",
            "C10",
            "CJ",
            "CQ",
            "CK",
            "CA",
            "D7",
            "D8",
            "D9",
            "D10",
            "DJ",
            "DQ",
        )
    ):
        opener = {
            "hand": [card],
            "table": [],
            "family": f"family-{i}",
            "mechanism": MECHANISMS[1],
        }
        opener["sha256"] = gate.opener_hash(opener)
        instant = datetime(2030, 1, 1, tzinfo=UTC) + timedelta(minutes=i)
        post_id = f"{100 + i:019d}"
        tiktok = i < 3
        rows.append(
            {
                "id": post_id,
                "url": f"https://www.tiktok.com/@synthetic-user/video/{post_id}",
                "platform": "TikTok" if tiktok else "Instagram",
                "status": gate.CONFIRMED if tiktok else "REMOVED_ON_OWNER_WORD",
                "postedAtUtc": instant.isoformat(),
                "deal": f"deal-{i}",
                "exactStateId": f"state-{i}",
                "dealHash": gate.sha_text(f"deal-{i}"),
                "artifactSha256": gate.sha_text(f"media-{i}"),
                "captionSha256": gate.sha_text(f"Synthetic caption {i}."),
                "visibleOpener": opener,
                "visibleOpenerSha256": opener["sha256"],
                "visibleFingerprintSha256": opener["sha256"],
                "mechanism": opener["mechanism"],
                "scenarioFamily": opener["family"],
                "contract": "sun",
                "trickBand": "1-8",
            }
        )
    return rows


@pytest.fixture
def r7_history(r7):
    return synthetic_caption_history(r7)


caption_window_cases = pytest.mark.parametrize(
    ("index", "latest_tiktok", "eligible"),
    [(6, 2, False), (5, 2, True), (4, 2, True), (13, 2, False), (5, 5, False)],
    ids=[
        "seven-later",
        "eight-later",
        "nine-later",
        "cross-platform-consecutive",
        "latest-tiktok",
    ],
)


def caption_window_candidate(gate, rows, fixture, index, latest_tiktok):
    caption_sha = rows[index]["captionSha256"]
    fixture.write_bytes(b"{}")
    rows[2].update(platform="Instagram", status="REMOVED_ON_OWNER_WORD")
    rows[latest_tiktok].update(platform="TikTok", status=gate.CONFIRMED)
    previous = rows[latest_tiktok]
    opener = {
        "hand": ["SA"],
        "table": [],
        "family": "new-family",
        "mechanism": MECHANISMS[0],
    }
    opener["sha256"] = gate.opener_hash(opener)
    return route(
        SLOTS[0],
        MECHANISMS[0],
        "new-state",
        {
            "deal": "new-deal",
            "dealHash": gate.sha_text("new-deal"),
            "mediaSha256": gate.sha_text("new-media"),
            "opener": opener,
            "captionSha256": caption_sha,
            "contract": "hokum",
            "trickBand": "9-16",
            "knownMinimumIds": [row["id"] for row in rows],
            "familyCases": [
                {
                    "deal": previous["deal"],
                    "visibleFingerprintSha256": previous["visibleOpenerSha256"],
                    "family": previous["scenarioFamily"],
                    "mechanism": previous["mechanism"],
                    "visibleOpener": previous["visibleOpener"],
                    "fixture": {"path": str(fixture), "sha256": gate.digest(b"{}")},
                }
            ],
        },
    )


@caption_window_cases
def test_synthetic_caption_window_gate_contract(
    tmp_path, index, latest_tiktok, eligible
):
    def sha_text(value):
        return sha256(value.encode()).hexdigest()

    gate = SimpleNamespace(
        digest=lambda data: sha256(data).hexdigest(),
        sha_text=sha_text,
        opener_hash=lambda opener: sha_text(opener["hand"][0]),
        CONFIRMED="POSTED_ACTUAL_CAPTION_CONFIRMED",
    )
    rows = synthetic_caption_history(gate)
    candidate = caption_window_candidate(
        gate, rows, tmp_path / "fixture.json", index, latest_tiktok
    )
    ledger = {"schemaVersion": 1, "records": rows}
    slot = datetime.fromisoformat(SLOTS[0])
    inputs = SimpleNamespace(pinned=Mock())
    known = {row["id"] for row in rows}
    captions = [row["captionSha256"] for row in rows]
    recent = [rows[latest_tiktok]]
    forbidden = set()
    chronology = [(row["id"], row["postedAtUtc"], row) for row in rows]
    gate.history = Mock(
        return_value=(known, captions, recent, forbidden, chronology, [])
    )
    # The pinned gate owns the window decision. These rows exercise its public caller.
    gate.check_history = Mock(
        return_value=([] if eligible else ["CAPTION_HOLD"], Fraction(0))
    )
    gate.check_score = Mock(return_value=[])

    rank = sequencer.eligible_rank(gate, inputs, ledger, candidate, slot)

    gate.history.assert_called_once_with(ledger, candidate.binding, slot, inputs)
    gate.check_history.assert_called_once_with(
        known, captions, recent, forbidden, candidate.binding, chronology
    )
    inputs.pinned.assert_called_once_with(
        candidate.binding["familyCases"][0]["fixture"], decode=False
    )
    assert (rank is not None) is eligible


@caption_window_cases
def test_r7_caption_window(r7, r7_history, tmp_path, index, latest_tiktok, eligible):
    rows = r7_history
    inputs = r7.Inputs()
    candidate = caption_window_candidate(
        r7, rows, tmp_path / "fixture.json", index, latest_tiktok
    )
    rank = sequencer.eligible_rank(
        r7, inputs, {"schemaVersion": 1, "records": rows}, candidate, r7.utc(SLOTS[0])
    )
    assert (rank is not None) is eligible


def test_r7_builds_four_slots_with_valid_primary_and_fallback(
    r7, r7_history, monkeypatch, tmp_path
):
    def write(name, value):
        path = tmp_path / name
        data = json.dumps(value).encode()
        path.write_bytes(data)
        return path, sha256(data).hexdigest()

    ledger, _ = write("ledger.json", {"schemaVersion": 1, "records": r7_history})
    fixture, fixture_sha = write("fixture.json", {})
    captions = [f"Synthetic example {i}." for i in range(8)]
    pool_data = {
        **dict.fromkeys(
            "status recordedAtUtcDateU ownerVerbatim source derivedFromApprovals rules".split()
        ),
        "transform": '"retired phrase" to "replacement phrase"',
        "captions": [
            {"text": caption, "sha256": r7.sha_text(caption)} for caption in captions
        ],
    }
    private_data = {
        **dict.fromkeys(
            "LICENSE_only_allow_input_ids common_generic_synthetic_pool_not_denied old_ID_hash_prefix_policy".split()
        ),
        "entries": [
            dict(input_id="synthetic", origins=[], value="excluded phrase", variants=[])
        ],
    }
    pool, pool_sha = write("pool.json", pool_data)
    private, private_sha = write("private.json", private_data)
    evidence, evidence_sha = write("evidence.json", {"scope": "STANDING_TIKTOK"})
    buffer, buffer_sha = write("buffer.json", {})
    monkeypatch.setattr(r7, "LEDGER", ledger)
    monkeypatch.setattr(r7, "CAPTION_POOL_SHA", pool_sha)
    monkeypatch.setattr(r7, "PRIVATE", private)
    monkeypatch.setattr(r7, "PRIVATE_SHA", private_sha)

    lead, capture = MECHANISMS
    underplay = "FOLLOW_SUIT_UNDERPLAY"
    pairs = [
        (lead, underplay),
        (underplay, lead),
        (capture, underplay),
        (lead, capture),
    ]
    inventory = []
    cards = ("H7", "H8", "H9", "H10", "HJ", "HQ", "HK", "HA")
    known_ids = [row["id"] for row in r7_history]
    for i, (slot, pair) in enumerate(zip(SLOTS, pairs, strict=True)):
        for j, mechanism in enumerate(pair):
            label = f"{i}-{j}"
            opener = {
                "hand": [cards[2 * i + j]],
                "table": [],
                "mechanism": mechanism,
                "family": f"new-family-{label}",
            }
            opener["sha256"] = r7.opener_hash(opener)
            inventory.append(
                route(
                    slot,
                    mechanism,
                    label,
                    {
                        "deal": label,
                        "dealHash": r7.sha_text(f"deal {label}"),
                        "mediaSha256": r7.sha_text(f"media {label}"),
                        "captionSha256": r7.sha_text(captions[2 * i + j]),
                        "opener": opener,
                        "contract": "hokum",
                        "trickBand": "9-16",
                        "knownMinimumIds": known_ids,
                        "familyCases": [],
                    },
                )
            )

    previous = r7_history[2]
    predecessors = [(previous["deal"], previous["visibleOpener"])]
    for primary, fallback in zip(inventory[::2], inventory[1::2], strict=True):
        for option in (primary, fallback):
            option.binding["familyCases"].extend(
                {
                    "deal": deal,
                    "visibleFingerprintSha256": opener["sha256"],
                    "family": opener["family"],
                    "mechanism": opener["mechanism"],
                    "visibleOpener": opener,
                    "fixture": {"path": str(fixture), "sha256": fixture_sha},
                }
                for deal, opener in predecessors
            )
        predecessors.append((primary.binding["deal"], primary.binding["opener"]))

    # Isolate released-media intake. Planning, history and scoring use the verified r7 module.
    monkeypatch.setattr(sequencer, "released_routes", lambda *args: inventory)
    args = SimpleNamespace(
        ledger=ledger,
        buffer=buffer,
        buffer_sha=buffer_sha,
        evidence=evidence,
        evidence_sha=evidence_sha,
        caption_pool=pool,
        gate=Path(r7.__file__),
        policy=r7.POLICY,
        output=tmp_path / "plan.json",
        slots=SLOTS,
        account="synthetic-user",
    )
    report, plan = sequencer.build_plan(args, r7)
    assert report["status"] == "PLAN_READY"
    assert report["plannedSlots"] == len(plan["slots"]) == 4
    assert (
        report["gatePolicySha256"] == plan["gatePolicySha256"] == sequencer.POLICY_SHA
    )
    for i, slot in enumerate(plan["slots"]):
        for j, mode in enumerate(("primary", "fallback")):
            candidate = inventory[2 * i + j]
            assert slot[mode] == sequencer.gate_args(args, candidate)
            assert r7.check_caption(captions[2 * i + j], private_data, pool_data) == []


@pytest.fixture
def r2_source():
    path = os.environ.get("BALOOT_R2_GATE_TEST")
    if not path:
        pytest.skip(
            "approved code-only gate source is required for the R2 integration test"
        )
    return Path(path)


def native_viewer_evidence(gate, local, fixture):
    root_sha = gate.sha_text("synthetic-viewer-root")
    summary = {
        "status": "COMPLETE",
        "cliStatus": "exact_complete",
        "coverageComplete": True,
        "eligibleUnderRequestedRGate": True,
        "fixtureSha256": fixture,
        "selectedAction": "H7",
        "worldsCovered": 10,
        "worldsTotal": 10,
        "bestDeals": 10,
        "strictBestDeals": 10,
        "meanGapNumerator": 200,
        "dealRootValuesSha256": root_sha,
    }
    proof = {
        "schemaVersion": 1,
        "status": "exact_complete",
        "allocationMethod": "exhaustive_constrained_hidden_deals",
        "scope": "exhaustive_dealwise_double_dummy",
        "utility": "awarded_point_margin",
        "backend": "native_dd_mtdf_v1",
        "coverageComplete": True,
        "uniqueBest": True,
        "selectedAction": "H7",
        "scenarioSha256": fixture,
        "dealsTotal": 10,
        "dealsSolved": 10,
        "allocationsAttempted": 10,
        "budget": {"maximumAllocations": 10},
        "moves": [
            {
                "action": "H7",
                "bestDeals": 10,
                "strictBestDeals": 10,
                "meanGapNumerator": 200,
                "uniqueBest": True,
                "bestShare": 1.0,
                "strictShare": 1.0,
                "meanGap": 20.0,
            }
        ],
        "dealRootValuesSha256": root_sha,
        "scorerInputs": {
            "bestShare": 1.0,
            "strictShare": 1.0,
            "worldsComplete": True,
            "worldMeanGap": 20.0,
        },
        "R": 1.0,
        "D": 20.0,
    }
    viewer = {
        "localActorInformationSetEvidence": local,
        "worlds": 10,
        "bestWorlds": 10,
        "strictBestWorlds": 10,
        "share": 1.0,
    }
    return summary, proof, viewer


@pytest.fixture
def native_portable_plan(r2_source, tmp_path, monkeypatch, capsys):
    archive = tmp_path / "archive"
    archive.mkdir()

    def put(relative, payload):
        path = archive / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        path.write_bytes(raw)
        return {"path": relative, "sha256": sha256(raw).hexdigest()}

    policy = put("policy.md", b"synthetic policy\n")
    pins = {**sequencer.portable_gate_pins(), "policySha256": policy["sha256"]}
    gate = sequencer._load_gate_module(
        r2_source, archive / policy["path"], pins["gateSha256"], pins["policySha256"]
    )
    historical = {}

    def retained(pin):
        alias = "X:/synthetic/" + pin["path"]
        historical[gate.sha_text(alias)] = pin["path"]
        return {**pin, "path": alias}

    history = synthetic_caption_history(gate)
    origin = "https://example.test"
    for record in history:
        record["url"] = f"{origin}/@synthetic-user/video/{record['id']}"
    ledger_target = (
        archive
        / put("ledger-original.json", {"schemaVersion": 1, "records": history})["path"]
    )
    ledger = archive / "ledger.json"
    ledger.symlink_to(ledger_target)
    ledger_ref = retained({"path": ledger.name})["path"]
    family = retained(put("family.json", {"fixture": "synthetic"}))
    lead, capture = MECHANISMS
    underplay = "FOLLOW_SUIT_UNDERPLAY"
    pairs = [
        (lead, underplay),
        (underplay, lead),
        (capture, underplay),
        (lead, capture),
    ]
    predecessors = [(history[2]["deal"], history[2]["visibleOpener"])]
    clips, ranks, summaries, routes, captions = [], [], [], [], []
    packets, qa_rows = {}, {}
    fixture = gate.sha_text("synthetic-viewer-fixture")
    local = {
        "status": "exact_complete",
        "selectedAction": "H7",
        "coverage": {
            "complete": True,
            "count": 10,
            "coverage": {"method": "exhaustive_cp_sat_hidden_allocations_v1"},
        },
        "publishedProfileFailures": [],
        "roots": [],
    }
    for i, (slot, pair) in enumerate(zip(SLOTS, pairs, strict=True)):
        primary = None
        for j, mechanism in enumerate(pair):
            index = i * 2 + j
            label = f"fixture-{index}"
            deal = f"{index + 1:09d}-01"
            packet_id = f"{slot[11:13]}00-{deal}"
            packet = f"packets/{packet_id}"
            opener = {
                "hand": [f"H{('7', '8', '9', '10', 'J', 'Q', 'K', 'A')[index]}"],
                "table": [],
                "family": label,
                "mechanism": mechanism,
            }
            opener["sha256"] = gate.opener_hash(opener)
            caption = f"Synthetic candidate {index}."
            captions.append({"text": caption, "sha256": gate.sha_text(caption)})
            cap = retained(put(f"{packet}/caption.json", {"caption": caption}))
            media = f"Synthetic media {index}.".encode()
            video = retained(put(f"{packet}/clip.mp4", media))
            manifest = retained(
                put(
                    f"{packet}/manifest.json",
                    {
                        "files": {
                            "video": {
                                "name": "clip.mp4",
                                "bytes": len(media),
                                "sha256": video["sha256"],
                            }
                        },
                    },
                )
            )
            binding = {
                "packetId": packet_id,
                "dealNumber": deal,
                "slotUtc": slot,
                "account": "synthetic-user",
                "canonicalLedgerReadOnly": ledger_ref,
                "platforms": ["TikTok"],
                "authorizedPlatforms": ["TikTok"],
                "rendererKind": "native-manifest-v1",
                "opener": opener,
                "deal": label,
                "dealHash": gate.sha_text(label),
                "exactStateId": label,
                "contract": "hokum",
                "trickBand": "9-16",
                "familyEvidence": {"selectedAction": "H7"},
                "familyCases": [
                    {
                        "deal": previous,
                        "visibleFingerprintSha256": old["sha256"],
                        "mechanism": old["mechanism"],
                        "family": old["family"],
                        "visibleOpener": old,
                        "fixture": family,
                    }
                    for previous, old in predecessors
                ],
                "knownMinimumIds": [row["id"] for row in history],
                "captionPath": cap["path"],
                "captionSha256": captions[-1]["sha256"],
                "mediaPath": video["path"],
                "mediaBytes": len(media),
                "mediaSha256": video["sha256"],
                "manifestPath": manifest["path"],
                "inputPins": {
                    pin["path"]: pin["sha256"] for pin in (cap, video, manifest)
                },
            }
            packets[packet_id] = put(f"{packet}/binding.json", binding)
            if j == 0:
                primary = (label, opener)
            summary, proof, viewer = native_viewer_evidence(gate, local, fixture)
            viewer["receipt"] = retained(put(f"proof/{label}.json", proof))
            summaries.append(
                {"id": deal, "receiptSha256": viewer["receipt"]["sha256"], **summary}
            )
            ranks.append(
                {
                    "shortId": deal,
                    "best": "H7",
                    "fixtureSha256": fixture,
                    "R": {"localActorProof": local},
                    "baselineRegret": 20,
                    "naiveRegret": 20,
                    "outcomeFlip": True,
                    "ddSwing": 50,
                    "legal": ["H7", "H8", "H9"],
                    "B": {"difficultyPrior": 50},
                }
            )
            clips.append(
                {
                    "clipId": deal,
                    "slots": [{"slotUtc": slot, "packetId": packet_id}],
                    "family": label,
                    "mechanism": mechanism,
                    "visibleOpenerSha256": opener["sha256"],
                    "mp4Sha256": video["sha256"],
                    "unroundedScore": {"baseExact": "85"},
                    "R": viewer,
                    **{
                        key: binding[key]
                        for key in ("deal", "dealHash", "exactStateId", "captionSha256")
                    },
                }
            )
            qa_rows[label] = {
                "verdict": "RELEASE_OK",
                "holdReasons": [],
                "representativeFrame": {},
                "checks": {
                    "identity": {"pass": True, "dealIdentifier": label},
                    "container": {
                        "pass": True,
                        "mp4Sha256": video["sha256"],
                        "allClipFilesMatchReturnSums": True,
                        "streams": 2,
                    },
                },
            }
            routes.append(
                {
                    "status": "RELEASED",
                    "releasedDay": "2030-01-01",
                    "packet": str(archive / packet),
                }
            )
        predecessors.append(primary)

    qa = {
        "reviewer": gate.MEDIA_QA_REVIEWER,
        "reviewedAt": "2030-01-02",
        "batchVerdict": f"RELEASE_OK ({len(qa_rows)}/{len(qa_rows)})",
        "exclusions": [],
        "clips": qa_rows,
    }

    def save_qa_receipt():
        receipt = retained(put("qa.json", qa))
        for clip in clips:
            clip["opusMediaQa"] = {"receipt": receipt}

    save_qa_receipt()
    pool = put(
        "pool.json",
        {
            **dict.fromkeys(
                "status recordedAtUtcDateU ownerVerbatim source derivedFromApprovals rules".split()
            ),
            "transform": '"retired term" to "replacement term"',
            "captions": captions,
        },
    )
    private = put(
        "private.json",
        {
            **dict.fromkeys(
                "LICENSE_only_allow_input_ids common_generic_synthetic_pool_not_denied old_ID_hash_prefix_policy".split()
            ),
            "entries": [
                {
                    "input_id": "synthetic",
                    "origins": [],
                    "value": "excluded term",
                    "variants": [],
                }
            ],
        },
    )
    repository = "https://github.com/example/synthetic.git"
    catalog = {
        "schemaVersion": 2,
        "scope": "STANDING_TIKTOK",
        "packets": packets,
        "files": {
            "releaseRequests": put("requests.json", {"clips": clips}),
            "candidateIndex": put("candidate-index.json", {"ranking": ranks}),
            "a2Index": put("a2-index.json", {"receipts": summaries}),
            **{
                name: put(f"{name}.json", {})
                for name in (
                    "a2InputIndex",
                    "renderInputIndex",
                    "renderReview",
                    "syntheticNames",
                    "saudiProfile",
                    "sourceReceipt",
                    "towerQa",
                )
            },
        },
        "publicMain": {
            "remote": repository,
            "ref": "refs/remotes/origin/main",
            "status": "VERIFIED_ANCESTOR_AND_TREE",
            "tip": "1" * 40,
            "head": "1" * 40,
            "tree": "2" * 40,
        },
    }
    locations = tmp_path / "locations.json"
    locations.write_text(
        json.dumps(
            {
                "schemaVersion": 2,
                "archiveRoot": archive.name,
                "canonicalLedger": ledger.name,
                "policy": policy["path"],
                "privateCaptionRules": private["path"],
                "captionPool": pool["path"],
                "historicalPaths": historical,
                "publicRepository": repository,
                "tiktokOrigin": origin,
                "controllerExports": {
                    slot: {
                        "rootExecutionPin": f"unused/{packet}/ROOT-EXECUTION-PIN.json",
                        "terminal": "unused/terminal.json",
                    }
                    for (_, slot), (packet, _) in gate.CONTROLLER_EXPORTS.items()
                },
                "prepareFailedExport": {
                    "view": "unused/view.json",
                    "terminal": "unused/TERMINAL.json",
                },
            }
        )
    )
    locations_sha = sha256(locations.read_bytes()).hexdigest()
    evidence = tmp_path / "evidence.json"
    evidence_target = archive / "catalog.json"
    evidence.symlink_to(evidence_target)
    output = tmp_path / "plan.json"
    load = sequencer.load_portable_gate

    def load_with_synthetic_inputs(args, pinset, **kwargs):
        native, bound = load(args, pinset, **kwargs)
        native.CAPTION_POOL_SHA = pool["sha256"]
        native.PRIVATE_SHA = private["sha256"]
        return native, bound

    monkeypatch.setattr(sequencer, "portable_gate_pins", lambda: pins)
    monkeypatch.setattr(sequencer, "load_portable_gate", load_with_synthetic_inputs)

    def run(
        *,
        buffer_routes=None,
        catalog_override=None,
        manifest_sha=locations_sha,
        portable=True,
    ):
        evidence_pin = put(
            "catalog.json", catalog if catalog_override is None else catalog_override
        )
        buffer = put(
            "buffer.json",
            {
                "schemaVersion": 1,
                "routes": [
                    *(routes if buffer_routes is None else buffer_routes),
                    {"status": "NEVER_POST"},
                ],
            },
        )
        argv = [
            "--gate",
            str(r2_source),
            "--policy",
            str(archive / policy["path"]),
            "--ledger",
            str(ledger),
            "--caption-pool",
            str(archive / pool["path"]),
            "--account",
            "synthetic-user",
            "--evidence",
            str(evidence),
            "--evidence-sha",
            evidence_pin["sha256"],
            "--buffer",
            str(archive / buffer["path"]),
            "--buffer-sha",
            buffer["sha256"],
            "--locations",
            str(locations),
            "--locations-sha",
            manifest_sha,
            "--output",
            str(output),
            "--slots",
            *SLOTS,
        ]
        if not portable:
            start = argv.index("--locations")
            del argv[start : start + 4]
        status = sequencer.main(argv)
        return status, json.loads(capsys.readouterr().out)

    return SimpleNamespace(
        archive=archive,
        catalog=catalog,
        evidence=evidence,
        evidence_target=evidence_target,
        ledger=ledger,
        ledger_target=ledger_target,
        locations=locations,
        locations_sha=locations_sha,
        output=output,
        pins=pins,
        routes=routes,
        qa=qa,
        clips=clips,
        put=put,
        save_qa_receipt=save_qa_receipt,
        run=run,
    )


def test_verified_r2_portable_plan_fails_closed(native_portable_plan, monkeypatch):
    fixture = native_portable_plan

    def rejected(reason, **options):
        status, report = fixture.run(**options)
        assert status == 1 and report["status"] == "PLAN_REJECTED", report
        assert report["reason"] == reason, report
        assert not fixture.output.exists()
        return report

    status, report = fixture.run()
    assert status == 0 and report["plannedSlots"] == 4
    raw = fixture.output.read_bytes()
    plan = json.loads(raw)
    assert plan["schemaVersion"] == 2 and plan["postingAuthorized"] is False
    assert plan["gateScriptSha256"] == fixture.pins["gateSha256"]
    assert plan["gatePolicySha256"] == fixture.pins["policySha256"]
    assert plan["locationsSha256"] == fixture.locations_sha
    assert plan["coverageByReleasedDay"][0]["releasedClips"] == 8
    for slot in plan["slots"]:
        for label in ("primary", "fallback"):
            args = slot[label]
            assert args["evidence"] == str(fixture.evidence_target)
            assert args["ledger"] == str(fixture.ledger_target)
            assert args["qa"] == str(fixture.archive / "qa.json")
            assert "media-qa-approval" not in args
    assert fixture.run()[0] == 1 and fixture.output.read_bytes() == raw
    fixture.output.unlink()
    rejected("GATE_SCRIPT_DIGEST_MISMATCH", portable=False)

    for missing in ("publicMain", "towerQa"):
        catalog = json.loads(json.dumps(fixture.catalog))
        del (catalog if missing == "publicMain" else catalog["files"])[missing]
        assert "coverageByReleasedDay" not in rejected(
            "UNKNOWN_OR_MISSING_FIELD", catalog_override=catalog
        )
    catalog = {
        **fixture.catalog,
        "publicMain": {**fixture.catalog["publicMain"], "head": ""},
    }
    rejected("INVALID_PUBLIC_MAIN_EVIDENCE", catalog_override=catalog)

    qa = fixture.archive / "qa.json"
    video = Path(fixture.routes[0]["packet"]) / "clip.mp4"
    required_file = fixture.archive / fixture.catalog["files"]["towerQa"]["path"]
    for path in (qa, video, required_file):
        original = path.read_bytes()
        path.unlink()
        assert "coverageByReleasedDay" not in rejected(
            "MISSING_OR_INVALID_PLANNING_INPUT"
        )
        path.write_bytes(b"tampered")
        assert "coverageByReleasedDay" not in rejected("INPUT_SHA_MISMATCH")
        path.write_bytes(original)

    packet_id = video.parent.name
    damaged_catalog = json.loads(json.dumps(fixture.catalog))
    relative = damaged_catalog["packets"][packet_id]["path"]
    binding_path = fixture.archive / relative
    original_binding = binding_path.read_bytes()
    packet_binding = json.loads(original_binding)
    packet_binding["inputPins"][packet_binding["mediaPath"]] = "0" * 64
    damaged_catalog["packets"][packet_id] = fixture.put(relative, packet_binding)
    assert "coverageByReleasedDay" not in rejected(
        "RELEASED_MEDIA_BINDING_MISMATCH", catalog_override=damaged_catalog
    )
    binding_path.write_bytes(original_binding)

    first_qa = next(iter(fixture.qa["clips"].values()))
    first_qa["verdict"] = "HELD"
    fixture.save_qa_receipt()
    fixture.catalog["files"]["releaseRequests"] = fixture.put(
        "requests.json", {"clips": fixture.clips}
    )
    assert "coverageByReleasedDay" not in rejected("QA_NOT_RELEASE_OK")
    first_qa["verdict"] = "RELEASE_OK"
    fixture.save_qa_receipt()
    fixture.catalog["files"]["releaseRequests"] = fixture.put(
        "requests.json", {"clips": fixture.clips}
    )

    rejected("INVALID_OFFLINE_GATE_LOCATIONS", manifest_sha="0" * 64)
    rejected(
        "INSUFFICIENT_DISTINCT_MECHANISMS",
        buffer_routes=[fixture.routes[index] for index in (0, 3, 6)],
    )
    rejected("SLOT_NO_DIFFERENT_MECHANISM_FALLBACK", buffer_routes=fixture.routes[1:])

    write = sequencer.write_handoff

    def change_before_link(change, reason):
        def write_after_change(path, handoff, *, validation):
            def changed_validation():
                change()
                return validation()

            write(path, handoff, validation=changed_validation)

        with monkeypatch.context() as patch:
            patch.setattr(sequencer, "write_handoff", write_after_change)
            rejected(reason)

    for alias, target in (
        (fixture.ledger, fixture.ledger_target),
        (fixture.evidence, fixture.evidence_target),
    ):
        alternate = target.with_suffix(".alternate.json")

        def redirect():
            alternate.write_bytes(target.read_bytes())
            alias.unlink()
            alias.symlink_to(alternate)

        change_before_link(redirect, "PLANNING_INPUT_PATH_CHANGED")
        alias.unlink()
        alias.symlink_to(target)

    for path, reason in (
        (fixture.ledger_target, "CANONICAL_LEDGER_CHANGED_DURING_PLANNING"),
        (fixture.locations, "GATE_LOCATIONS_CHANGED_DURING_PLANNING"),
        (fixture.archive / "policy.md", "GATE_POLICY_DIGEST_MISMATCH"),
        (fixture.archive / "pool.json", "PLANNING_INPUT_CHANGED"),
        (fixture.archive / "private.json", "PLANNING_INPUT_CHANGED"),
        (fixture.evidence_target, "PLANNING_INPUT_CHANGED"),
        (fixture.archive / "buffer.json", "PLANNING_INPUT_CHANGED"),
        (qa, "PLANNING_INPUT_CHANGED"),
        (video, "PLANNING_INPUT_CHANGED"),
    ):
        original = path.read_bytes()
        change_before_link(lambda: path.write_bytes(b"tampered"), reason)
        path.write_bytes(original)
    raw_ledger = fixture.ledger_target.read_bytes()
    ledger = json.loads(raw_ledger)
    ledger["records"].append({"platform": "TikTok", "status": "UNRESOLVED_SYNTHETIC"})
    fixture.ledger_target.write_text(json.dumps(ledger))
    rejected("LEDGER_HISTORY_UNRESOLVED")
    fixture.ledger_target.write_bytes(raw_ledger)
    assert not list(fixture.output.parent.glob("tmp*"))

    for check in (
        assert_r2_keeps_the_native_ledger_binding,
        assert_r2_rejects_conflicting_pins,
        assert_r2_rejects_packet_locator_retargeting,
        assert_r2_rejects_archive_root_drift_during_hashing,
        assert_r2_rejects_alias_drift_during_readback,
        assert_r2_rejects_ledger_drift_during_staged_readback,
    ):
        with monkeypatch.context() as patch:
            check(fixture, patch)
    for phase in ("locator-check", "ledger-hash"):
        with monkeypatch.context() as patch:
            assert_r2_rejects_ledger_drift_during_verification(fixture, patch, phase)
    assert_r2_requires_exact_mp4_size(fixture)


def assert_native_rejection(fixture, reason, **options):
    status, report = fixture.run(**options)
    assert status == 1 and report["status"] == "PLAN_REJECTED", report
    assert report["reason"] == reason, report
    assert not fixture.output.exists()


def assert_r2_keeps_the_native_ledger_binding(fixture, monkeypatch):
    alternate = fixture.ledger_target.with_name("ledger-alternate.json")
    alternate.write_bytes(fixture.ledger_target.read_bytes())
    build = sequencer.build_plan

    def build_with_temporary_ledger_alias(*args, **kwargs):
        fixture.ledger.unlink()
        fixture.ledger.symlink_to(alternate)
        try:
            return build(*args, **kwargs)
        finally:
            fixture.ledger.unlink()
            fixture.ledger.symlink_to(fixture.ledger_target)

    monkeypatch.setattr(sequencer, "build_plan", build_with_temporary_ledger_alias)
    assert_native_rejection(fixture, "PLANNING_INPUT_PATH_CHANGED")


def assert_r2_rejects_ledger_drift_during_verification(fixture, monkeypatch, phase):
    original = fixture.ledger_target.read_bytes()
    if phase == "locator-check":
        verify = sequencer.PlanningFiles.verify

        def verify_with_ledger_update(self, args, gate, *rest):
            load = gate.load_locations

            def load_then_change_ledger(*args):
                locations = load(*args)
                fixture.ledger_target.write_bytes(b"changed during locator check")
                return locations

            monkeypatch.setattr(gate, "load_locations", load_then_change_ledger)
            return verify(self, args, gate, *rest)

        monkeypatch.setattr(
            sequencer.PlanningFiles, "verify", verify_with_ledger_update
        )
    else:
        hash_file = sequencer.file_digest

        def hash_then_change_ledger(source, algorithm):
            digest = hash_file(source, algorithm)
            if Path(source.name) == fixture.ledger_target:
                fixture.ledger_target.write_bytes(b"changed during digest check")
            return digest

        monkeypatch.setattr(sequencer, "file_digest", hash_then_change_ledger)
    try:
        assert_native_rejection(fixture, "CANONICAL_LEDGER_CHANGED_DURING_PLANNING")
    finally:
        fixture.ledger_target.write_bytes(original)


def assert_r2_rejects_conflicting_pins(fixture, monkeypatch):
    target = fixture.archive / "shared-index.json"
    first, second = b"first receipt", b"second receipt"
    target.write_bytes(first)
    first_alias = fixture.archive / "first-index.json"
    second_alias = fixture.archive / "second-index.json"
    first_alias.symlink_to(target)
    second_alias.symlink_to(target)
    first_pin = {"path": first_alias.name, "sha256": sha256(first).hexdigest()}
    second_pin = {"path": second_alias.name, "sha256": sha256(second).hexdigest()}
    catalog = {
        **fixture.catalog,
        "files": {
            **fixture.catalog["files"],
            "a2InputIndex": first_pin,
            "renderInputIndex": second_pin,
        },
    }
    load = sequencer.load_portable_gate

    def load_with_changing_index(*args, **kwargs):
        gate, bound = load(*args, **kwargs)
        read = gate.Inputs.read

        def read_with_changing_index(self, path, expected=None, size=None):
            if Path(path) == target and expected == second_pin["sha256"]:
                target.write_bytes(second)
            return read(self, path, expected, size)

        monkeypatch.setattr(gate.Inputs, "read", read_with_changing_index)
        return gate, bound

    monkeypatch.setattr(sequencer, "load_portable_gate", load_with_changing_index)
    assert_native_rejection(fixture, "CONFLICTING_INPUT_PINS", catalog_override=catalog)
    assert target.read_bytes() == first


def assert_r2_rejects_packet_locator_retargeting(fixture, monkeypatch):
    packet = Path(fixture.routes[0]["packet"])
    alias = fixture.archive / "packet-alias"
    alias.symlink_to(packet, target_is_directory=True)
    alternate = fixture.archive / "other" / packet.name
    alternate.mkdir(parents=True)
    routes = [{**fixture.routes[0], "packet": str(alias)}, *fixture.routes[1:]]
    assert fixture.run(buffer_routes=routes)[0] == 0
    fixture.output.unlink()
    release = sequencer.released_routes
    check_media = sequencer.check_released_media

    def retarget():
        alias.unlink()
        alias.symlink_to(alternate, target_is_directory=True)

    def retarget_during_route(gate, inputs, selected, *args):
        check_media(gate, inputs, selected, *args)
        if selected == packet:
            retarget()

    def restore_after_routes(*args):
        try:
            return release(*args)
        finally:
            alias.unlink()
            alias.symlink_to(packet, target_is_directory=True)

    with monkeypatch.context() as patch:
        patch.setattr(sequencer, "check_released_media", retarget_during_route)
        patch.setattr(sequencer, "released_routes", restore_after_routes)
        assert_native_rejection(
            fixture, "PLANNING_INPUT_PATH_CHANGED", buffer_routes=routes
        )

    write = sequencer.write_handoff

    def write_with_retargeted_packet(path, handoff, *, validation):
        def changed_validation():
            retarget()
            return validation()

        write(path, handoff, validation=changed_validation)

    monkeypatch.setattr(sequencer, "write_handoff", write_with_retargeted_packet)
    assert_native_rejection(
        fixture, "PLANNING_INPUT_PATH_CHANGED", buffer_routes=routes
    )


def assert_r2_requires_exact_mp4_size(fixture):
    packet = Path(fixture.routes[0]["packet"])
    binding_path = packet / "binding.json"
    manifest_path = packet / "manifest.json"
    binding = json.loads(binding_path.read_bytes())
    manifest = json.loads(manifest_path.read_bytes())
    catalog = json.loads(json.dumps(fixture.catalog))
    for size, reason in (
        (None, "RELEASED_MEDIA_BINDING_MISMATCH"),
        (binding["mediaBytes"] + 1, "INPUT_SIZE_MISMATCH"),
    ):
        binding["mediaBytes"] = manifest["files"]["video"]["bytes"] = size
        manifest_pin = fixture.put(
            manifest_path.relative_to(fixture.archive).as_posix(), manifest
        )
        binding["inputPins"][binding["manifestPath"]] = manifest_pin["sha256"]
        catalog["packets"][packet.name] = fixture.put(
            binding_path.relative_to(fixture.archive).as_posix(), binding
        )
        assert_native_rejection(fixture, reason, catalog_override=catalog)


def assert_r2_rejects_archive_root_drift_during_hashing(fixture, monkeypatch):
    original = fixture.locations.read_bytes()
    manifest = json.loads(original)
    alias = fixture.locations.parent / "archive-alias"
    alias.symlink_to(fixture.archive, target_is_directory=True)
    alternate = fixture.locations.parent / "alternate-archive"
    alternate.mkdir()
    manifest["archiveRoot"] = alias.name
    fixture.locations.write_text(json.dumps(manifest))
    manifest_sha = sha256(fixture.locations.read_bytes()).hexdigest()
    hash_file = sequencer.file_digest

    def hash_then_retarget_archive(source, algorithm):
        digest = hash_file(source, algorithm)
        if Path(source.name) == fixture.archive / "policy.md":
            alias.unlink()
            alias.symlink_to(alternate, target_is_directory=True)
        return digest

    monkeypatch.setattr(sequencer, "file_digest", hash_then_retarget_archive)
    try:
        assert_native_rejection(
            fixture, "PLANNING_INPUT_PATH_CHANGED", manifest_sha=manifest_sha
        )
    finally:
        fixture.locations.write_bytes(original)


def assert_r2_rejects_alias_drift_during_readback(fixture, monkeypatch):
    packet = Path(fixture.routes[0]["packet"])
    alias = fixture.archive / "boundary-packet-alias"
    alias.symlink_to(packet, target_is_directory=True)
    alternate = fixture.archive / "boundary-alternate" / packet.name
    alternate.mkdir(parents=True)
    routes = [{**fixture.routes[0], "packet": str(alias)}, *fixture.routes[1:]]
    resolve = sequencer.PlanningFiles.resolve

    def resolve_then_retarget(self, locator):
        path = resolve(self, locator)
        if locator == alias:
            alias.unlink()
            alias.symlink_to(alternate, target_is_directory=True)
        return path

    monkeypatch.setattr(sequencer.PlanningFiles, "resolve", resolve_then_retarget)
    assert_native_rejection(
        fixture, "PLANNING_INPUT_PATH_CHANGED", buffer_routes=routes
    )


def assert_r2_rejects_ledger_drift_during_staged_readback(fixture, monkeypatch):
    read = Path.read_bytes
    original = fixture.ledger_target.read_bytes()
    alternate = fixture.ledger_target.with_name("boundary-ledger-alternate.json")
    alternate.write_bytes(original)

    def change_ledger_bytes():
        fixture.ledger_target.write_bytes(b"changed during staged readback")

    def change_ledger_alias():
        fixture.ledger.unlink()
        fixture.ledger.symlink_to(alternate)

    def replace_ledger_with_identical_bytes():
        replacement = fixture.ledger_target.with_name("replacement-ledger.json")
        replacement.write_bytes(original)
        replacement.replace(fixture.ledger_target)

    for change, reason in (
        (change_ledger_bytes, "CANONICAL_LEDGER_CHANGED_DURING_PLANNING"),
        (change_ledger_alias, "PLANNING_INPUT_PATH_CHANGED"),
        (
            replace_ledger_with_identical_bytes,
            "CANONICAL_LEDGER_CHANGED_DURING_PLANNING",
        ),
    ):

        def read_with_ledger_change(path):
            raw = read(path)
            if path.parent.parent == fixture.output.parent and path.name.startswith(
                "tmp"
            ):
                assert not fixture.output.exists()
                change()
            return raw

        with monkeypatch.context() as patch:
            patch.setattr(Path, "read_bytes", read_with_ledger_change)
            try:
                assert_native_rejection(fixture, reason)
            finally:
                fixture.ledger_target.write_bytes(original)
                fixture.ledger.unlink()
                fixture.ledger.symlink_to(fixture.ledger_target)
    assert not list(fixture.output.parent.glob("tmp*"))
