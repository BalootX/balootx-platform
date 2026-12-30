import ast
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import shutil
from stat import S_ISDIR
import subprocess
import sys
from types import SimpleNamespace

import pytest
from hypothesis import example, given, strategies as st

from baloot_platform.research import slot_sequencer
from baloot_platform.video import media_validation
from scripts import build_nightly_shadow_day as shadow
from scripts import nightly_candidates as nightly
from scripts import pick_nightly_candidates as picker
from scripts import render_kickoff


@pytest.fixture
def portable_gate(tmp_path, monkeypatch):
    archive = tmp_path / "custody"
    archive.mkdir()
    policy = archive / "policy.md"
    policy.write_bytes(b"approved policy")
    ledger = archive / "ledger.json"
    ledger.write_bytes(b"{}")
    captions = archive / "captions.json"
    captions.write_bytes(b"{}")
    private = archive / "private.json"
    private.write_bytes(b"{}")
    script = tmp_path / "gate.py"
    script.write_text(
        """
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path

class Reject(ValueError):
    pass

class Inputs:
    def path(self, name):
        root = Path(self.locations["archiveRoot"])
        member = (root / name).resolve(strict=True)
        if not member.is_relative_to(root):
            raise Reject("outside archive")
        return member

def load_locations(args, inputs):
    raw = args.locations.read_bytes()
    if not args.locations.is_absolute() or sha256(raw).hexdigest() != args.locations_sha:
        raise Reject("invalid locations")
    locations = json.loads(raw)
    if locations["schemaVersion"] != 2:
        raise Reject("unsupported locations")
    locations["archiveRoot"] = (args.locations.parent / locations["archiveRoot"]).resolve().as_posix()
    inputs.locations = locations
    return locations

def ledger_location(args, locations):
    if not args.ledger.is_absolute() or args.ledger.resolve() != (
        Path(locations["archiveRoot"]) / locations["canonicalLedger"]
    ):
        raise Reject("wrong ledger")
    return args.ledger.resolve()
""",
        encoding="utf-8",
    )
    locations = tmp_path / "locations.json"
    locations.write_text(json.dumps({
        "schemaVersion": 2,
        "archiveRoot": archive.name,
        "canonicalLedger": ledger.name,
        "policy": policy.name,
        "privateCaptionRules": private.name,
        "captionPool": captions.name,
    }), encoding="utf-8")
    pins = {
        "schemaVersion": 1,
        "gateSha256": sha256(script.read_bytes()).hexdigest(),
        "policySha256": sha256(policy.read_bytes()).hexdigest(),
    }
    monkeypatch.setattr(render_kickoff, "load_policy", lambda: {"offlineGate": pins})
    args = SimpleNamespace(
        gate=script,
        policy=policy,
        ledger=ledger,
        caption_pool=captions,
        locations=locations,
        locations_sha=sha256(locations.read_bytes()).hexdigest(),
    )
    return args, private


@pytest.mark.parametrize("command", ["pick", "shadow"])
def test_offline_entry_points_bind_portable_gate(command, portable_gate, monkeypatch, tmp_path):
    args, private = portable_gate
    seen = []

    def check(gate, bound_inputs):
        inputs, private_path, binding = bound_inputs
        assert inputs.path(inputs.locations["canonicalLedger"]) == args.ledger
        assert private_path == private
        assert binding["locationsSha256"] == args.locations_sha
        assert not hasattr(gate, "PRIVATE")
        seen.append(True)
        return []

    module = picker if command == "pick" else shadow
    if command == "pick":
        monkeypatch.setattr(
            picker, "prepare", lambda args, gate, *, bound_inputs: check(gate, bound_inputs)
        )
        extra = [
            "--artifact", str(tmp_path / "pool"),
            "--public-source-record", str(tmp_path / "public-source.json"),
        ]
    else:
        monkeypatch.setattr(
            shadow,
            "build_day",
            lambda *args, gate, caption_pool, bound_inputs: check(gate, bound_inputs),
        )
        extra = [
            "--pick", str(tmp_path / "pick.json"),
            "--reference", str(tmp_path / "reference.json"),
            "--reference-sha", "a" * 64,
        ]
    monkeypatch.setattr(sys, "argv", [
        command,
        "--gate", str(args.gate),
        "--policy", str(args.policy),
        "--ledger", str(args.ledger),
        "--caption-pool", str(args.caption_pool),
        "--locations", str(args.locations),
        "--locations-sha", args.locations_sha,
        "--output", str(tmp_path / "out"),
        *extra,
    ])
    assert module.main() == 0
    assert seen == [True]


@pytest.mark.parametrize(("mutation", "reason"), [
    ("gate", "GATE_SCRIPT_DIGEST_MISMATCH"),
    ("policy", "GATE_POLICY_DIGEST_MISMATCH"),
    ("locations", "INVALID_OFFLINE_GATE_LOCATIONS"),
    ("windows-ledger", "INVALID_OFFLINE_GATE_LOCATIONS"),
    ("policy-copy", "GATE_POLICY_PATH_MISMATCH"),
    ("caption-copy", "GATE_CAPTION_POOL_PATH_MISMATCH"),
])
def test_portable_gate_rejects_wrong_pins_or_bindings(mutation, reason, portable_gate, tmp_path):
    args, _ = portable_gate
    if mutation == "gate":
        args.gate.write_text("raise AssertionError('unapproved gate executed')", encoding="utf-8")
    elif mutation == "policy":
        args.policy.write_bytes(b"changed policy")
    elif mutation == "locations":
        args.locations_sha = "0" * 64
    elif mutation == "windows-ledger":
        args.ledger = Path("D:/custody/ledger.json")
    elif mutation == "policy-copy":
        args.policy = Path(shutil.copyfile(args.policy, tmp_path / "policy-copy.md"))
    elif mutation == "caption-copy":
        args.caption_pool = Path(shutil.copyfile(args.caption_pool, tmp_path / "caption-copy.json"))
    with pytest.raises(picker.PlanError, match=f"^{reason}$"):
        picker.load_nightly_gate(args)


def test_shadow_rejects_a_pick_bound_to_different_gate_locations(tmp_path):
    binding = {
        "gateSha256": "1" * 64,
        "policySha256": "2" * 64,
        "locationsSha256": "3" * 64,
    }
    pick = {
        "schemaVersion": 1,
        "status": "NEVER_POST",
        "postingAuthorized": False,
        "ledgerSha256": "4" * 64,
        "captionPoolSha256": "5" * 64,
        "gateBinding": {**binding, "locationsSha256": "6" * 64},
    }
    with pytest.raises(picker.PlanError, match="^SHADOW_PICK_BINDING_MISMATCH$"):
        picker.verify_handoff(
            tmp_path / "candidate-pick.json",
            pick,
            pick["ledgerSha256"],
            pick["captionPoolSha256"],
            day_indices=(0,),
            gate_binding=binding,
        )


@pytest.fixture(scope="module")
def sample(rules, tmp_path_factory):
    engine = nightly.BalootEngine(rules)
    profile = nightly.notice.notice_profile()
    profile["identity"] = nightly.synthetic_identity()
    source = "a" * 40
    seed = 140250512009021371
    prefixes = list(nightly.synthetic_prefixes(engine, seed, nightly.Contract.SUN))
    assert prefixes == list(
        nightly.synthetic_prefixes(engine, seed, nightly.Contract.SUN)
    )
    prefix, possible = next(
        item for item in prefixes if len(item[0]["playActions"]) == 25
    )
    exact = nightly.ExactStateNormalizerV1(rules).normalize(prefix)
    service = nightly.UnifiedScenarioProofServiceV1.from_repository(nightly.notice.ROOT)
    scenario_id = "synthetic-candidate"
    fixture, wins = nightly.winning_fixture(
        exact, prefix, service, nightly.canonical_sha256(profile), scenario_id
    )
    assert fixture["expected"]["selectedAction"] == "HA"
    assert wins == {"HK": -1, "HA": 1}
    assert nightly.variety_inputs(exact, "HA", rules)["mechanism"] in possible
    raw = nightly.viewer.receipt_bytes(fixture)
    digest = nightly.write_json(
        tmp_path_factory.mktemp("scenario") / "fixture.json", fixture
    )["sha256"]
    receipt = nightly.viewer.prove_fixture(
        raw,
        fixture_sha=digest,
        source_sha=source,
        maximum_allocations=4096,
        maximum_nodes=2_000_000,
        cp_work=1,
        backend="ortools",
    )
    assert receipt["status"] == "exact_complete" and receipt["R"] == 1
    margins, _ = nightly.viewer.cp_sat_values(engine, exact.round_state, 2_000_000, 1)
    return SimpleNamespace(
        engine=engine,
        profile=profile,
        source=source,
        prefix=prefix,
        exact=exact,
        service=service,
        scenario_id=scenario_id,
        raw=raw,
        digest=digest,
        receipt=receipt,
        margins=margins,
    )


def test_public_pickup_holds_after_reverted_producer_change(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    checkout.mkdir()

    def git(*args):
        return render_kickoff.git(checkout, *args, timeout=10)

    def commit(message):
        git("add", "--", ".")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", message)
        return git("rev-parse", "HEAD")

    git("init", "--quiet", "--template=")
    rule = checkout / "configs/rules/saudi_common_v1.yaml"
    rule.parent.mkdir(parents=True)
    rule.write_text("synthetic: original\n", encoding="utf-8")
    design = checkout / "DESIGN.md"
    design.write_text("Original design\n", encoding="utf-8")
    source = commit("Pool source")
    rule.write_text("synthetic: changed\n", encoding="utf-8")
    commit("Change the producer input")
    rule.write_text("synthetic: original\n", encoding="utf-8")
    design.write_text("Updated design\n", encoding="utf-8")
    main = commit("Restore input and update design")
    assert git("diff", "--name-only", source, main) == "DESIGN.md"

    def download(_repo, pool, _now):
        pool.mkdir()
        (pool / picker.SEAL).write_bytes(b"synthetic seal")
        return {"headSha": source, "databaseId": 42, "createdAt": "2025-12-31T23:50:00Z"}

    monkeypatch.setattr(picker, "download_pool", download)
    monkeypatch.setattr(render_kickoff, "TRUSTED_ROOT", checkout)
    monkeypatch.setattr(render_kickoff, "public_main_head", lambda _: main)
    monkeypatch.setattr(render_kickoff, "verify_public_authority", lambda *_, **__: None)
    output = tmp_path / "handoff"
    with pytest.raises(picker.PlanError, match="PUBLIC_POOL_NOT_CURRENT_MAIN") as error:
        picker.fetch_public_pool(output)
    assert error.value.details["public_source_history"] == "PRODUCING_PATH_CHANGED"
    assert not output.exists()


@pytest.mark.parametrize(("override", "change", "error"), [
    ({}, None, None),
    ({"head_branch": "topic"}, None, "PUBLIC_POOL_DISPATCH_SOURCE_INVALID"),
    ({"head_sha": "topic"}, None, "PUBLIC_POOL_DISPATCH_SOURCE_INVALID"),
    ({"head_sha": "b" * 40}, "diverged", "PUBLIC_POOL_NOT_CURRENT_MAIN"),
    ({"triggering_actor": None}, None, "PUBLIC_POOL_DISPATCH_ACTOR_INVALID"),
    ({"triggering_actor": {"id": 17, "type": "User"}}, None, "PUBLIC_POOL_DISPATCH_ACTOR_INVALID"),
    ({"triggering_actor": {"id": 18, "type": "Bot"}}, None, "PUBLIC_POOL_DISPATCH_ACTOR_INVALID"),
    ({"conclusion": "failure"}, None, "PUBLIC_POOL_DISPATCH_UNSUCCESSFUL"),
    ({"status": "in_progress"}, None, "PUBLIC_POOL_DISPATCH_UNSUCCESSFUL"),
    ({"event": "schedule"}, None, "PUBLIC_POOL_DISPATCH_SOURCE_INVALID"),
    ({"path": ".github/workflows/ci.yml"}, None, "PUBLIC_POOL_DISPATCH_SOURCE_INVALID"),
    ({"id": 41}, None, "PUBLIC_POOL_DISPATCH_SOURCE_INVALID"),
    ({"run_attempt": None}, None, "PUBLIC_POOL_DISPATCH_ATTEMPT_INVALID"),
    ({"run_attempt": 0}, None, "PUBLIC_POOL_DISPATCH_ATTEMPT_INVALID"),
    ({}, "missing-actor-config", "PUBLIC_POOL_DISPATCH_ACTOR_UNCONFIGURED"),
    ({}, "missing-attempt-on-readback", "PUBLIC_POOL_DISPATCH_ATTEMPT_INVALID"),
    ({}, "new-attempt", "PUBLIC_POOL_DISPATCH_CHANGED"),
    ({}, "changed-head-on-readback", "PUBLIC_POOL_DISPATCH_CHANGED"),
    ({}, "main-moved", "PUBLIC_POOL_NOT_CURRENT_MAIN"),
])
def test_public_pickup_checks_dispatch_metadata(tmp_path, monkeypatch, override, change, error):
    main = "a" * 40
    tree = "b" * 40
    now = datetime(2026, 1, 1, tzinfo=UTC)
    policy = {**render_kickoff.load_policy(), "nightlyDispatchActorId": 17}
    if change == "missing-actor-config":
        del policy["nightlyDispatchActorId"]
    after_download = change in {
        "missing-attempt-on-readback", "new-attempt", "changed-head-on-readback",
        "main-moved", "diverged",
    }
    observed_main = "c" * 40 if change == "main-moved" else main
    run = {
        "id": 42,
        "run_attempt": 1,
        "event": "workflow_dispatch",
        "path": f".github/workflows/{picker.WORKFLOW}",
        "head_branch": "main",
        "head_sha": main,
        "status": "completed",
        "conclusion": "success",
        "triggering_actor": {"id": 17, "type": "Bot"},
        "created_at": "2025-12-31T23:50:00Z",
        **override,
    }
    output = tmp_path / "public-handover"
    calls = []

    def gh(*args, **kwargs):
        calls.append(args)
        if args[0] == "api":
            assert args == ("api", "--hostname", "github.com", f"repos/{picker.PUBLIC_REPO}/actions/runs/42")
            snapshot = dict(run)
            if len(calls) == 3:
                if change == "missing-attempt-on-readback":
                    del snapshot["run_attempt"]
                elif change == "new-attempt":
                    snapshot["run_attempt"] += 1
                elif change == "changed-head-on-readback":
                    snapshot["head_sha"] = "d" * 40
            return json.dumps(snapshot).encode()
        assert error is None or after_download
        assert args[:8] == (
            "run", "download", "42", "--repo", f"github.com/{picker.PUBLIC_REPO}", "--name",
            picker.ARTIFACT, "--dir",
        )
        directory = Path(args[8])
        directory.mkdir()
        (directory / picker.SEAL).write_bytes(b"synthetic seal")

    monkeypatch.setattr(
        picker, "datetime", SimpleNamespace(now=lambda tz: now, fromisoformat=datetime.fromisoformat),
    )
    monkeypatch.setattr(picker, "gh", gh)
    monkeypatch.setattr(render_kickoff, "load_policy", lambda: policy)
    monkeypatch.setattr(render_kickoff, "public_main_head", lambda _: observed_main)
    monkeypatch.setattr(render_kickoff, "git", lambda *_args, **_kwargs: tree)
    if error:
        with pytest.raises(picker.PlanError, match=error):
            picker.fetch_public_pool(output, dispatch_run_id=42)
        assert not output.exists()
    else:
        monkeypatch.setattr(sys, "argv", [
            "pick", "--fetch-public-pool", str(output), "--dispatch-run-id", "42",
        ])
        assert picker.main() == 0
        assert (output / "pool" / picker.SEAL).is_file()
        source = json.loads((output / picker.PUBLIC_SOURCE).read_bytes())
        assert source["runId"] == 42 and source["mainHead"] == observed_main and source["mainTree"] == tree
    expected = ["api", "run", "api"] if error is None or after_download else ["api"]
    assert [call[0] for call in calls] == expected


@pytest.mark.parametrize("args", [
    ["--dispatch-run-id", "42"],
    ["--fetch-public-pool", "public-output", "--dispatch-run-id", "0"],
])
def test_dispatch_run_flag_requires_positive_id_and_public_pickup(monkeypatch, capsys, args):
    monkeypatch.setattr(sys, "argv", ["pick", *args])
    with pytest.raises(SystemExit) as error:
        picker.main()
    assert error.value.code == 2
    assert "--dispatch-run-id requires --fetch-public-pool and a positive run ID" in capsys.readouterr().err


def test_viewer_score_requires_exact_status_and_matching_rules(sample, rules):
    assert (
        nightly.exact_viewer_inputs(sample.receipt, rules_sha=rules.sha256)
        == sample.receipt["scorerInputs"]
    )
    with pytest.raises(nightly.Rejected, match="viewer_proof_binding_failed"):
        nightly.exact_viewer_inputs(sample.receipt, rules_sha="d" * 64)
    with pytest.raises(nightly.Rejected, match="maximum_nodes"):
        nightly.exact_viewer_inputs(
            {"status": "INCOMPLETE", "reason": "maximum_nodes"}, rules_sha=rules.sha256
        )


@pytest.mark.parametrize(
    ("failure", "decoded_samples", "meter_reason"),
    [
        ("input", None, None),
        ("hook_layout", None, None),
        ("media_preflight", None, "encoded_meter_decode_failed"),
        ("media_preflight", 47_999, "encoded_meter_decode_short"),
        ("media_preflight", 48_000, "encoded_meter_integrated_block_count_invalid"),
        ("time_budget", None, None),
        (None, 48_000, None),
    ],
)
def test_only_passing_media_enters_the_artifact(
    tmp_path,
    monkeypatch,
    sample,
    encoded_aac_receipt,
    encoded_meter_log,
    failure,
    decoded_samples,
    meter_reason,
):
    raw_log_marker = "synthetic FFmpeg diagnostic that must stay out of the shard"
    if decoded_samples is not None:
        audio = encoded_aac_receipt("")["audioStream"]
        blocks = 10 if meter_reason is None else 9
        log = encoded_meter_log(decoded_samples, blocks=blocks) + raw_log_marker
        monkeypatch.setattr(
            media_validation,
            "probe_first_audio_packets",
            lambda *_args, **_kwargs: (audio, 48, 48_000),
        )
        monkeypatch.setattr(
            media_validation,
            "run_media_command",
            lambda *_args, **_kwargs: SimpleNamespace(stderr=log),
        )

    def prove(raw, **options):
        assert (raw, options["fixture_sha"], options["source_sha"]) == (
            sample.raw,
            sample.digest,
            sample.source,
        )
        return sample.receipt

    def hook(bundle_file, bundle_sha, output):
        assert json.loads(bundle_file.read_bytes())["bundleSha256"] == bundle_sha
        nightly.write_json(output / "hook-layout-evidence.json", {"synthetic": True})
        if failure == "hook_layout":
            raise subprocess.CalledProcessError(1, "synthetic-hook")

    def media(bundle, renderer, scratch, ffmpeg):
        video = scratch / "candidate.mp4"
        video.write_bytes(b"synthetic media")
        if decoded_samples is not None:
            media_validation.probe_encoded_loudness(
                video, ffmpeg=Path("ffmpeg"), ffprobe=Path("ffprobe")
            )
        elif failure == "media_preflight":
            raise nightly.EncodedLoudnessError(
                "encoded_meter_decode_failed", raw_log_marker
            )
        if failure == "time_budget":
            raise nightly.SearchBudgetExhausted
        return video, [], {"bundleSha256": bundle.bundle_sha256, "status": "passed"}

    monkeypatch.setattr(nightly.viewer, "prove_fixture", prove)
    monkeypatch.setattr(nightly, "check_hook", hook)
    monkeypatch.setattr(nightly, "render_candidate", media)
    solver = SimpleNamespace(
        solve=lambda *args, **kwargs: {
            "status": "exact",
            "rootActions": [
                {"action": key, "value": value} for key, value in sample.margins.items()
            ],
        }
    )
    prefix = sample.prefix if failure != "input" else {**sample.prefix, "deckOrder": []}
    row = {"id": sample.scenario_id}

    def qualify():
        return nightly.qualify(
            row,
            prefix,
            tmp_path,
            engine=sample.engine,
            solver=solver,
            profile=sample.profile,
            proof_service=sample.service,
            renderer=None,
            source=sample.source,
            library=None,
            ffmpeg=None,
        )

    if failure == "time_budget":
        with pytest.raises(nightly.SearchBudgetExhausted):
            qualify()
        assert row["status"] == "rejected" and row["reasons"] == ["time_budget"]
        assert row["stage"] == "media_preflight"
        assert not (tmp_path / "candidate.mp4").exists()
        return
    passed = qualify()

    assert passed is (failure is None)
    assert (tmp_path / "candidate.mp4").exists() is passed
    assert row["status"] == ("passed" if passed else "rejected")
    assert row["stage"] == (failure or "media_preflight")
    if failure == "media_preflight":
        assert row["id"] == sample.scenario_id
        assert row["reasons"] == [meter_reason]
        assert raw_log_marker not in json.dumps(row)
    if failure != "input":
        assert row["scorecard"]["score"] >= 60
        assert row["scorecard"]["postAllowed"] is False
        assert row["scorecard"]["exactActorProofSha256"] == row["viewerProof"]["sha256"]
        assert {entry["file"] for entry in row["hookLayout"]["files"]} == {
            "hook-layout-evidence.json"
        }
    if passed:
        assert row["video"] == nightly.file_receipt(tmp_path / "candidate.mp4")


def test_hook_check_requires_the_receipt_for_the_exact_bundle(tmp_path, monkeypatch):
    bundle = tmp_path / "bundle.json"
    bundle.write_bytes(b"synthetic bundle")
    hook = tmp_path / "hook"
    table = nightly.REMOTION / "scripts/approved-layout-adjacencies.json"
    receipt = {
        "scope": "hook",
        "status": "stills_passed",
        "postingAuthorized": False,
        "binding": {
            "mode": "qualification",
            "bundleSha256": "a" * 64,
            "bundleFileSha256": nightly.file_receipt(bundle)["sha256"],
            "tableSha256": nightly.file_receipt(table)["sha256"],
        },
    }

    def run(args, **kwargs):
        assert args[2:] == ["--check-hook", str(bundle), str(hook)]
        hook.mkdir(exist_ok=True)
        (hook / "layout-table.json").write_bytes(table.read_bytes())
        png = hook / "layout-hook.png"
        png.write_bytes(b"synthetic png")
        receipt["items"] = [
            {
                "phase": "hook",
                "source": png.name,
                "pngSha256": nightly.file_receipt(png)["sha256"],
                "validation": {"status": "passed"},
            }
        ]
        nightly.write_json(hook / "hook-layout-evidence.json", receipt)

    monkeypatch.setattr(nightly.subprocess, "run", run)
    nightly.check_hook(bundle, "a" * 64, hook)
    bundle.write_bytes(b"changed")
    with pytest.raises(nightly.Rejected, match="hook_layout_binding_failed"):
        nightly.check_hook(bundle, "a" * 64, hook)


@pytest.fixture
def batch(tmp_path, monkeypatch, rules):
    output = tmp_path / "candidates"
    monkeypatch.delenv("BALOOT_NIGHTLY_BUDGET_SECONDS", raising=False)
    monkeypatch.delenv("BALOOT_NIGHTLY_JOB_DEADLINE", raising=False)
    monkeypatch.setattr(nightly, "signal", SimpleNamespace())
    monkeypatch.setattr(nightly.RuleBook, "load", lambda path: rules)
    monkeypatch.setattr(nightly.notice, "notice_profile", lambda: {})
    monkeypatch.setattr(
        nightly.UnifiedScenarioProofServiceV1, "from_repository", lambda path: None
    )
    monkeypatch.setattr(nightly, "media_tool", lambda *args: None)
    monkeypatch.setattr(
        nightly.viewer,
        "DoubleDummySolver",
        lambda *args: SimpleNamespace(close=lambda: None),
    )
    monkeypatch.setattr(
        nightly,
        "synthetic_prefixes",
        lambda *args: [
            ({"playActions": []}, {"LEAD"}),
            ({"playActions": [{}]}, {"FOLLOW_SUIT_CAPTURE"}),
        ],
    )

    def run(*, renderer_root=None):
        monkeypatch.setattr(
            nightly.notice,
            "RemotionProfessionalRenderer",
            lambda *args, **kwargs: SimpleNamespace(renderer_root=renderer_root),
        )
        if renderer_root is None:
            monkeypatch.setattr(nightly, "check_renderer_runtime", lambda *args: None)
        code = nightly.generate(
            output,
            run_id=1,
            source="a" * 40,
            tree="b" * 40,
            library=None,
            rounds=3,
            target=2,
        )
        return code, json.loads((output / "candidate-index.json").read_bytes())

    return run


@pytest.mark.parametrize("qualified", [False, True])
def test_budget_stops_before_the_next_candidate(batch, monkeypatch, qualified):
    clock = 0
    attempts = []
    monkeypatch.setattr(nightly, "time", SimpleNamespace(monotonic=lambda: clock))
    assert nightly.budget_seconds() == 18 * 60

    def qualify(row, *args, **kwargs):
        nonlocal clock
        attempts.append(row["id"])
        clock += 18 * 60
        row["status"] = "passed" if qualified else "rejected"
        if qualified:
            row["scoreInputs"] = {"mechanism": "LEAD"}
            row["scorecard"] = {"parts": {"D": 25, "S": 25, "R": 10, "V": 15}}
        return qualified

    monkeypatch.setattr(nightly, "qualify", qualify)
    code, index = batch()
    assert len(attempts) == 1
    assert code == (0 if qualified else 1)
    assert index["status"] == ("passed" if qualified else "failed")
    assert index["stopReason"] == "time_budget"
    assert index["qualified"] == (attempts if qualified else [])


def test_search_prefers_missing_mechanisms_and_counts_only_qualified_plays(
    tmp_path, monkeypatch
):
    lead, capture = "LEAD", "FOLLOW_SUIT_CAPTURE"
    attempts = []
    deals = iter(
        [
            [([], {lead}), ([{}], {capture})],
            [([], {lead}), ([{}], {lead, capture})],
            [([], {lead}), ([{}], {capture}), ([{}, {}], {capture})],
            [([], {lead}), ([{}], {capture})],
        ]
    )
    monkeypatch.setattr(
        nightly,
        "synthetic_prefixes",
        lambda *_: (({"playActions": plays}, possible) for plays, possible in next(deals)),
    )
    outcomes = iter(
        [
            (lead, True),
            (lead, True),
            (capture, False),
            (capture, False),
            (lead, True),
            (capture, True),
        ]
    )

    def qualify(row, prefix, *_args, **_kwargs):
        mechanism, passed = next(outcomes)
        attempts.append((len(prefix["playActions"]), mechanism, passed))
        row["scoreInputs"] = {"mechanism": mechanism}
        row["scorecard"] = {"parts": {"D": 25, "S": 25, "R": 10, "V": 15}}
        return passed

    monkeypatch.setattr(nightly, "qualify", qualify)
    monkeypatch.setattr(nightly, "time", SimpleNamespace(monotonic=lambda: 0))
    index = {
        "runId": 1,
        "shard": 0,
        "roundBudget": 4,
        "sourceCommit": "a" * 40,
        "qualified": [],
        "candidates": [],
        "target": 4,
    }
    nightly.search(
        tmp_path, index, 1, tmp_path / "index.json", None, None, None, None, None, None, None
    )

    assert attempts == [
        (0, lead, True),
        (1, lead, True),
        (1, capture, False),
        (2, capture, False),
        (0, lead, True),
        (1, capture, True),
    ]
    assert len(index["qualified"]) == 4
    assert len(
        {row["seed"] for row in index["candidates"] if row["id"] in index["qualified"]}
    ) == 4


def test_search_keeps_preferring_undersupplied_mechanisms_after_three(tmp_path, monkeypatch):
    lead, capture, discard, ruff = (
        "LEAD", "FOLLOW_SUIT_CAPTURE", "VOID_OFF_SUIT_DISCARD", "TRUMP_RUFF"
    )
    deals = iter([(lead,), (lead, capture), (lead, discard), (lead, ruff), (lead, capture)])
    qualified = []

    def prefixes(*_):
        for play_index, mechanism in enumerate(next(deals)):
            yield {"playActions": [{}] * play_index, "mechanism": mechanism}, {mechanism}

    def qualify(row, prefix, *_args, **_kwargs):
        mechanism = prefix["mechanism"]
        row["scoreInputs"] = {"mechanism": mechanism}
        row["scorecard"] = {"parts": {"D": 25, "S": 15, "R": 10, "C": 10,
                                      "K": 0 if mechanism == capture else 5, "B": -5, "V": 15}}
        qualified.append(mechanism)
        return True

    monkeypatch.setattr(nightly, "synthetic_prefixes", prefixes)
    monkeypatch.setattr(nightly, "qualify", qualify)
    monkeypatch.setattr(nightly, "time", SimpleNamespace(monotonic=lambda: 0))
    index = {"runId": 1, "shard": 0, "roundBudget": 5, "sourceCommit": "a" * 40,
             "qualified": [], "candidates": [], "target": 5}
    nightly.search(
        tmp_path, index, 1, tmp_path / "index.json", None, None, None, None, None, None, None
    )

    assert qualified == [lead, capture, discard, ruff, capture]


@pytest.mark.parametrize(
    "outcome", ["qualified", "no_target", "priority_deadline", "same_deal", "earlier_prefix"]
)
def test_complementary_search_reserves_room_and_fills_without_reproof(
    tmp_path, monkeypatch, rules, outcome
):
    from baloot_platform.core.cards import Card, cards_to_mask
    from baloot_platform.core.enums import GamePhase, Suit
    from baloot_platform.core.models import PlayedCard, Trick

    engine = nightly.BalootEngine(rules)
    lead, ruff = "LEAD", "TRUMP_RUFF"
    target = nightly.COMPLEMENTARY_MECHANISM
    states = {}
    selected = {}
    round_values = {}

    def position(name, deal, play_index, cards, action, *, led="H"):
        contract = (nightly.Contract.SUN, nightly.Contract.HOKUM)[deal % 2]
        north, west, south = nightly.Seat.NORTH, nightly.Seat.WEST, nightly.Seat.SOUTH
        trick_index = play_index // 4
        assert len(cards) == 8 - trick_index
        state = engine.create_round(seed=deal, dealer=west)
        engine.shuffle_and_initial_deal(state, cut_position=1)
        state.phase = GamePhase.PLAYING
        state.contract = contract
        state.trump_suit = Suit.SPADES if contract == nightly.Contract.HOKUM else None
        state.current_player = south
        state.hands[south] = cards_to_mask(map(Card.parse, cards))
        plays = [
            PlayedCard(north, Card.parse(f"{led}A"), trick_index, 0),
            PlayedCard(west, Card.parse(f"{led}K"), trick_index, 1),
        ] if led else []
        state.current_trick = Trick(trick_index, north if led else south, plays)
        current_trick = state.current_trick.public_dict()
        legal = {card.code for card in engine.legal_actions(state)}
        assert legal == set(cards) and action in legal
        states[name] = SimpleNamespace(
            exact_state_id=name, round_state=state,
            state={"currentTrick": current_trick, "trumpSuit": state.trump_suit},
        )
        selected[name] = action
        hints = {
            nightly.classify_public_mechanism_v1(
                rules=rules, current_trick=current_trick, contract=contract,
                trump=state.trump_suit, action=card,
            )
            for card in legal
        }
        return {"playActions": [{}] * play_index, "case": name}, hints

    rejected = position("score", 0, 22, ("D7", "C7", "S7"), "D7")
    # North's ace lets its void Hokum partner either ruff or discard.
    only_ruff = position("ruff", 1, 22, ("S7", "D7", "D8"), "S7")
    assert only_ruff[1] == {ruff, target}
    deals = [
        [rejected],
        [only_ruff],
        [position("lead", 2, 20, ("D8", "C8", "H8"), "D8", led=None)],
        [position("other_lead", 3, 20, ("S8", "D9", "H9"), "D9", led=None)],
        [position("later_lead", 4, 20, ("C9", "D10", "S10"), "C9", led=None)],
        [],
    ]
    if outcome == "same_deal":
        deals[1].append(position("discard", 1, 26, ("S7", "D7"), "D7", led="C"))
    elif outcome in {"qualified", "earlier_prefix"}:
        deals[5].append(position("discard", 5, 22, ("S8", "C8", "C9"), "C8"))
    if outcome == "earlier_prefix":
        deals[1].insert(0, position("earlier_lead", 1, 20, ("S7", "D7", "D8"), "D8", led=None))
    deals = iter(deals)
    normalized, round_proofs, viewer_proofs = [], [], []
    clock = 0

    def normalize(prefix):
        name = prefix["case"]
        normalized.append(name)
        return states[name]

    def winning_fixture(exact, prefix, _service, _profile, _candidate_id):
        name = prefix["case"]
        assert exact is states[name]
        round_proofs.append(name)
        round_values[name] = {selected[name]: 1}
        return {"case": name, "expected": {"selectedAction": selected[name]}}, round_values[name]

    def viewer_proof(raw, **_):
        fixture = json.loads(raw)
        name = fixture["case"]
        viewer_proofs.append(name)
        return {
            "case": name, "selectedAction": selected[name], "status": "exact_complete",
            "rulesSha256": rules.sha256, "scorerInputs": {},
        }

    def score(exact, proof, _inputs, _sha, round_win, *_):
        nonlocal clock
        name = proof["case"]
        assert exact is states[name] and round_win is round_values[name]
        if outcome == "priority_deadline" and name == "score":
            clock = 1
        return {
            "gateReasons": ["score_below_minimum"] if name == "score" else [],
            "parts": {"D": 25, "S": 25, "R": 10, "V": 15},
        }, {}

    def media(_bundle, _renderer, scratch, _ffmpeg):
        video = scratch / "candidate.mp4"
        video.write_bytes(b"synthetic media")
        return video, [], {"status": "passed"}

    monkeypatch.setattr(nightly, "synthetic_prefixes", lambda *_: iter(next(deals)))
    monkeypatch.setattr(nightly, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(nightly, "ExactStateNormalizerV1", lambda _: SimpleNamespace(normalize=normalize))
    monkeypatch.setattr(nightly, "winning_fixture", winning_fixture)
    monkeypatch.setattr(nightly.viewer, "prove_fixture", viewer_proof)
    monkeypatch.setattr(nightly, "candidate_score", score)
    monkeypatch.setattr(nightly.notice, "engine_round_result", lambda *_: {"roundScore": {"awardedPoints": [1, 0]}})
    monkeypatch.setattr(
        nightly.notice, "build_notice_bundle",
        lambda *_, **__: SimpleNamespace(
            value={"identity": {}}, to_dict=lambda: {}, bundle_sha256="a" * 64,
        ),
    )
    monkeypatch.setattr(nightly.notice, "validate_notice_bundle", lambda *_, **__: None)
    monkeypatch.setattr(nightly, "check_names", lambda *_: None)
    monkeypatch.setattr(nightly, "check_hook", lambda *_: None)
    monkeypatch.setattr(nightly, "render_candidate", media)
    index = {
        "runId": 1,
        "shard": nightly.COMPLEMENTARY_SHARD,
        "roundBudget": 24,
        "sourceCommit": "a" * 40,
        "qualified": [],
        "candidates": [],
        "target": 2,
    }
    nightly.search(
        tmp_path, index, 4, tmp_path / "index.json", None, engine, None, {}, None, None, None
    )

    expected_round = {
        "qualified": ["score", "ruff", "discard"],
        "no_target": ["score", "ruff", "lead"],
        "priority_deadline": ["score", "ruff", "lead"],
        "same_deal": ["score", "ruff", "discard", "lead"],
        "earlier_prefix": ["score", "ruff", "discard", "earlier_lead"],
    }[outcome]
    expected_viewer = {
        "qualified": ["score", "discard", "ruff"],
        "same_deal": ["score", "discard", "lead"],
        "earlier_prefix": ["score", "discard", "earlier_lead"],
    }.get(outcome, ["score", "ruff", "lead"])
    assert normalized == round_proofs == expected_round
    assert viewer_proofs == expected_viewer
    rows = {row["id"]: row for row in index["candidates"]}
    qualified = [rows[key] for key in index["qualified"]]
    assert len({row["seed"] for row in qualified}) == len(qualified) == index["target"]
    assert len({row["scoreInputs"]["visibleOpenerSha256"] for row in qualified}) == 2
    assert [row["exactStateId"] for row in qualified] == expected_viewer[1:]
    assert len(rows) == len(round_proofs) == len(index["candidates"])
    assert index["candidates"][0]["reasons"] == ["score_below_minimum"]
    counts = json.loads((tmp_path / "index.json").read_bytes())["mechanismCounts"]
    assert counts["hinted"][target] == 2 + ("discard" in round_proofs)
    assert counts["proved"] == {
        target: 1 + ("discard" in round_proofs), ruff: 1,
        **({lead: 1} if outcome != "qualified" else {}),
    }
    assert counts["rejected"] == {target: 1}
    if outcome in {"same_deal", "earlier_prefix"}:
        assert index["candidates"][1]["status"] == "deferred"


def test_job_deadline_reserves_cleanup_time(monkeypatch):
    monkeypatch.setenv("BALOOT_NIGHTLY_BUDGET_SECONDS", "20")
    monkeypatch.setenv("BALOOT_NIGHTLY_JOB_DEADLINE", "130")
    monkeypatch.setattr(nightly, "time", SimpleNamespace(time=lambda: 100))
    assert nightly.budget_seconds() == 15
    monkeypatch.setenv("BALOOT_NIGHTLY_BUDGET_SECONDS", "10")
    assert nightly.budget_seconds() == 10


@pytest.mark.parametrize("stage", ["setup", "search"])
def test_unexpected_failure_finalizes_index(batch, monkeypatch, stage):
    def fail(*args, **kwargs):
        raise AssertionError("synthetic failure")

    if stage == "setup":
        monkeypatch.setattr(nightly, "media_tool", fail)
    else:
        monkeypatch.setattr(nightly, "qualify", fail)
    code, index = batch()
    assert code == 1
    assert index["status"] == "failed"
    assert index["stage"] == stage
    assert index["reason"] == "AssertionError"


def test_r8_synthetic_fixtures_replay_to_the_exact_expected_scores(rules):
    from baloot_platform.research.lesson_tags import classify_public_mechanism_v1

    fixture_dir = nightly.notice.ROOT / "examples" / "research-r8"
    fixtures = sorted(fixture_dir.glob("*.json"))
    assert len(fixtures) == 10
    profile = nightly.notice.notice_profile()
    normalizer = nightly.ExactStateNormalizerV1(rules)
    deal_hashes = set()
    families = set()

    for fixture in fixtures:
        data = json.loads(fixture.read_bytes())
        expected = data["expected"]
        state = normalizer.normalize(data["exactTracePrefix"])
        assert state.next_actor == expected["actingSeat"]
        assert state.state["buyer"] == expected["buyer"]
        assert [row["code"] for row in state.legal_actions] == expected[
            "legalRootActions"
        ]
        mechanism = classify_public_mechanism_v1(
            rules=rules,
            current_trick=state.state["currentTrick"] or {"plays": []},
            contract=state.state["contract"],
            trump=state.state.get("trumpSuit"),
            action=expected["selectedAction"],
        )
        assert mechanism == data["rulesMeaning"]["mechanism"]
        assert "caption" not in data
        families.add(data["scenarioFamily"])
        deal_hashes.add(state.round_state.shuffle.deck_commitment)

        final = nightly.notice.engine_round_result(rules, fixture)
        assert all(
            final["roundScore"][key] == value
            for key, value in expected["roundScore"].items()
        )
        bundle = nightly.notice.build_notice_bundle(
            rules, profile, fixture=fixture, golden=data["scenarioId"]
        )
        nightly.notice.validate_notice_bundle(bundle, final, fixture=fixture)

    assert len(deal_hashes) == len(families) == len(fixtures)


def test_nightly_identity_rejects_generic_labels():
    seed = "synthetic-fixture"
    names = nightly.notice.seeded_player_names(nightly.synthetic_identity(), seed)
    nightly.check_names({"gameSerial": seed, "players": names})
    with pytest.raises(nightly.Rejected, match="generic_or_unapproved_player_names"):
        nightly.check_names(
            {
                "gameSerial": seed,
                "players": {**names, "north": "Player 01"},
            }
        )


@pytest.mark.parametrize("version", ["1.0.0", "2.0.0"], ids=["stale", "matching"])
def test_nightly_checks_renderer_runtime_before_search(
    batch, tmp_path, monkeypatch, version
):
    monkeypatch.setattr(nightly, "REMOTION", tmp_path)
    package = tmp_path / "node_modules" / "renderer"
    package.mkdir(parents=True)
    lock = tmp_path / "package-lock.json"
    lock.write_text(
        json.dumps(
            {
                "lockfileVersion": 3,
                "packages": {"node_modules/renderer": {"version": "2.0.0"}},
            }
        ),
        encoding="utf-8",
    )
    (package / "package.json").write_text(
        json.dumps({"version": version}), encoding="utf-8"
    )
    calls = []

    def search(_output, index, *_args):
        calls.append("search")
        index["qualified"].append("synthetic")

    monkeypatch.setattr(nightly, "media_tool", lambda *_: calls.append("media"))
    monkeypatch.setattr(nightly, "search", search)

    code, index = batch(renderer_root=tmp_path)

    if version == "1.0.0":
        assert code == 1
        assert index["stage"] == "setup"
        assert index["reason"] == "stale_render_runtime"
        assert calls == []
    else:
        assert code == 0
        assert index["qualified"] == ["synthetic"]
        assert calls == ["media", "media", "search"]


def test_early_caption_selection_excludes_recent_unapproved_and_retired():
    def check_caption(text, private, pool):
        if text == "unapproved":
            return ["CAPTION_NOT_IN_APPROVED_POOL"]
        return ["BANNED_CAPTION_PHRASE"] if text in private else []

    records = [{"text": f"approved-{i}", "sha256": f"id-{i}"} for i in range(10)]
    records += [{"text": text, "sha256": text} for text in ("unapproved", "retired")]
    gate = SimpleNamespace(check_caption=check_caption)
    result = picker.caption_options(
        gate, {"captions": records}, {"retired"}, {"id-0", "id-1"}
    )
    assert result == [f"id-{i}" for i in range(2, 10)]
    with pytest.raises(picker.PlanError, match="INSUFFICIENT_APPROVED_CAPTIONS"):
        picker.caption_options(
            gate, {"captions": records}, {"retired"}, {"id-0", "id-1", "id-2"}
        )


def test_picker_applies_live_variety_before_filling_two_days():
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    live_history = [{"mechanism": "lead", "scenarioFamily": "used-family"}]
    live_chronology = [(stamp, stamp, live_history[0])]

    def check_history(known, captions, latest, forbidden, binding, chronology):
        assert known[:1] == live_history
        assert latest == [entry[2] for entry in chronology]
        assert "recent" in captions and forbidden == []
        if binding["opener"]["family"] == latest[-1]["scenarioFamily"]:
            return ["CONSECUTIVE_FAMILY"], 0
        return (
            (["CONSECUTIVE_MECHANISM"], 0)
            if binding["opener"]["mechanism"] == latest[-1]["mechanism"]
            else ([], 15)
        )

    gate = SimpleNamespace(
        CONFIRMED="CONFIRMED",
        variety_windows=lambda chronology: (
            [entry[2] for entry in chronology],
            chronology,
        ),
        check_history=check_history,
        check_score=lambda base, variety, *args: ["SCORE_BELOW_60"]
        if base + variety < 60
        else [],
    )
    rows = [
        {
            "id": str(i),
            "video": {"sha256": "test"},
            "scoreInputs": {
                "mechanism": ("lead", "ruff", "discard")[i % 3],
                "scenarioFamily": "used-family" if i == 1 else f"fresh-{i}",
                "visibleOpenerSha256": str(i),
                "dealHash": f"deal-{i}",
                "exactStateId": str(i),
                "contract": "sun",
                "trickBand": "0-7",
            },
            "scorecard": {
                "parts": {"D": 25, "S": 10, "R": 10, "C": 10, "V": 15},
                "difficultyPrior": 50,
                "mechanismFrequency": 0,
                "exactStateId": str(i),
            },
        }
        for i in range(18)
    ]
    days, fallbacks = picker.select(
        gate,
        rows,
        [str(i) for i in range(8)],
        (live_history, {"recent"}, [], [], live_chronology, []),
    )
    picks = days[0] + days[1]
    assert list(map(len, days)) == [4, 4]
    assert all(
        item["id"] != "1" and item["mechanism"] != "lead" for item in picks + fallbacks
    )
    assert all(
        left["mechanism"] != right["mechanism"] for left, right in zip(picks, picks[1:])
    )
    assert len({item["id"] for item in picks + fallbacks}) == len(picks + fallbacks)


@pytest.mark.parametrize("score_losses", [False, True])
def test_picker_hold_reports_only_aggregate_selection_counts(monkeypatch, capsys, score_losses):
    lead, capture, discard, ruff = (
        "LEAD", "FOLLOW_SUIT_CAPTURE", "VOID_OFF_SUIT_DISCARD", "TRUMP_RUFF"
    )
    untrusted = "sensitive-input-value"
    mechanisms = [lead] * 10 + [capture] * 2 + [discard, ruff, untrusted]
    rows = [
        {
            "id": f"private-candidate-{i}",
            "video": {"sha256": f"media-{i}"},
            "scoreInputs": {
                "mechanism": mechanism, "scenarioFamily": f"family-{i}",
                "visibleOpenerSha256": f"opener-{i}",
                "dealHash": f"deal-{i}", "exactStateId": str(i),
                "contract": "sun", "trickBand": "0-7",
            },
            "scorecard": {
                "parts": {"D": 25, "S": 20, "C": 10 if score_losses and i in (0, 1, 10) else 15},
                "difficultyPrior": 50, "mechanismFrequency": 0, "exactStateId": str(i),
            },
        }
        for i, mechanism in enumerate(mechanisms)
    ]
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    past = {"mechanism": capture}
    live = ([past], set(), [], [], [(stamp, stamp, past)], [])

    def check_history(_known, _recent, latest, _forbidden, binding, _chronology):
        if binding["mechanism"] == untrusted:
            return ["private-repeat-one", "private-repeat-two"], 0
        return (
            ["CONSECUTIVE_MECHANISM"]
            if binding["mechanism"] == latest[-1]["mechanism"]
            else []
        ), 0

    gate = SimpleNamespace(
        CONFIRMED="CONFIRMED",
        variety_windows=lambda chronology: ([entry[2] for entry in chronology], None),
        check_history=check_history,
        check_score=lambda base, *_: ["private-score-reason"] if base < 60 else [],
    )
    monkeypatch.setattr(picker, "load_nightly_gate", lambda args: (gate, None))
    monkeypatch.setattr(picker, "prepare", lambda *_args, **_kwargs: picker.select(
        gate, rows, [f"approved-caption-{i}" for i in range(picker.PICKS)], live,
    ))
    monkeypatch.setattr(sys, "argv", ["picker", "--ledger", "a", "--caption-pool", "b",
                     "--gate", "c", "--policy", "d", "--output", "e"])

    assert picker.main() == 1
    receipt, status = capsys.readouterr().out.splitlines()
    prefix, payload = receipt.split(" ", 1)
    assert prefix == "NIGHTLY_PICK_HOLD_COUNTS"
    assert json.loads(payload) == {
        "rawMechanisms": {lead: 10, capture: 2, discard: 1, ruff: 1, "OTHER": 1},
        "historyRejected": 1,
        "scoreRejectedMechanisms": {lead: 2, capture: 1} if score_losses else {},
        "eligibleMechanisms": {lead: 8, capture: 1, discard: 1, ruff: 1}
        if score_losses else {lead: 10, capture: 2, discard: 1, ruff: 1},
        "stopSlotIndex": 8 if score_losses else None,
    }
    assert status == "NIGHTLY_PICK_HELD " + (
        "INSUFFICIENT_DIVERSE_CANDIDATES" if score_losses else "INSUFFICIENT_DISTINCT_FALLBACKS"
    )


@pytest.fixture
def pool_binding():
    return {"source": "a" * 40, "tree": "b" * 40, "run_id": 123}


def write_pool_shard(shard, indices, audio_finishing_receipt, *, source, tree, run_id):
    rows = []
    for i in indices:
        key = f"candidate-{i:016x}-24"
        folder = shard / key
        folder.mkdir(parents=True)
        video = folder / "candidate.mp4"
        video.write_bytes(bytes([i]))
        video_receipt = nightly.file_receipt(video)
        finishing = audio_finishing_receipt(video_receipt["sha256"], video_size=video.stat().st_size)
        loudness = finishing["loudness"]
        media = nightly.write_json(folder / "media.json", {
            "status": "passed", "fullDecode": "passed", "videoSha256": video_receipt["sha256"],
            "bundleSha256": finishing["bundleSha256"],
            "mediaProbe": {"audio": loudness["audioStream"]}, "loudness": loudness, "audioFinishing": finishing,
        })
        rows.append(
            {
                "id": key,
                "status": "passed",
                "video": video_receipt,
                "mediaPreflight": media,
                "scorecard": {
                    "score": 70.0,
                    "parts": {
                        "D": 25, "R": 9, "S": 10, "K": 5, "C": 6, "B": 0, "V": 15
                    },
                    "difficultyPrior": 50,
                    "mechanismFrequency": None,
                    "exactStateId": str(i),
                },
                "scoreInputs": {
                    "mechanism": f"mechanism-{i % 3}",
                    "contract": "sun",
                    "trickBand": "0-7",
                    **{
                        field: str(i)
                        for field in (
                            "exactStateId",
                            "dealHash",
                            "scenarioFamily",
                            "visibleOpenerSha256",
                        )
                    },
                },
            }
        )
    index = {
        "status": "passed",
        "postingAuthorized": False,
        "sourceCommit": source,
        "sourceTree": tree,
        "runId": run_id,
        "qualified": [row["id"] for row in rows],
        "candidates": rows,
    }
    nightly.write_json(shard / "candidate-index.json", index)
    return index


@pytest.fixture
def sealed_nightly_pool(tmp_path, pool_binding, audio_finishing_receipt, first_audio_probe_standin):
    shards = tmp_path / "shards"
    shard = write_pool_shard(
        shards / "nightly-candidate-shard-0",
        range(nightly.MINIMUM_POOL_SIZE),
        audio_finishing_receipt,
        **pool_binding,
    )
    output = tmp_path / "pool"
    nightly.seal_pool(shards, output, **pool_binding)
    run = {"databaseId": pool_binding["run_id"], "headSha": pool_binding["source"]}
    return output, run, shard["qualified"][0]


def test_sealed_pool_binds_media_and_exact_run(sealed_nightly_pool):
    output, run, first_id = sealed_nightly_pool
    index, seal = picker.verified_pool(output, run)
    assert index["status"] == "NEVER_POST" and len(index["qualified"]) == 14
    assert len(seal) == 64
    with pytest.raises(picker.PlanError, match="POOL_RUN_BINDING_MISMATCH"):
        picker.verified_pool(output, {**run, "databaseId": run["databaseId"] + 1})
    (output / first_id / "candidate.mp4").write_bytes(b"tampered")
    with pytest.raises(picker.PlanError, match="POOL_HASH_MISMATCH"):
        picker.verified_pool(output)


def test_pool_refuses_to_seal_bytes_replaced_during_copy(tmp_path, monkeypatch, sealed_nightly_pool, pool_binding):
    _, _, first_id = sealed_nightly_pool
    copytree = shutil.copytree

    def tamper(source, destination, *args, **kwargs):
        copied = copytree(source, destination, *args, **kwargs)
        if Path(destination).name == first_id:
            (Path(destination) / "candidate.mp4").write_bytes(b"replacement")
        return copied

    monkeypatch.setattr(nightly.shutil, "copytree", tamper)
    output = tmp_path / "replaced-pool"
    with pytest.raises(nightly.Rejected, match=f"qualified_media_binding_mismatch {first_id}"):
        nightly.seal_pool(tmp_path / "shards", output, **pool_binding)
    assert not (output / "SHA256SUMS.txt").exists()


@pytest.mark.parametrize(("failure", "reason"), [
    ("legacy-meter", "encoded_receipt_binding_invalid"),
    ("second-track", "encoded_stream_binding_invalid"),
    ("missing-finisher", "audio_finishing_failed"),
    ("failed-finisher", "audio_finishing_failed"),
    ("conflicting-measurement", "audio_finishing_measurement_conflict"),
    ("agreeing-false-receipts", "encoded_measurement_mismatch"),
])
def test_pool_seal_and_picker_refuse_invalid_audio_with_recomputed_seals(
    tmp_path, pool_binding, sealed_nightly_pool, audio_finishing_receipt, failure, reason,
):
    output, _, first_id = sealed_nightly_pool
    shards = tmp_path / "shards"
    shard = shards / "nightly-candidate-shard-0"

    def stale_index(directory):
        index_path = directory / "candidate-index.json"
        index = json.loads(index_path.read_bytes())
        row = next(row for row in index["candidates"] if row["id"] == first_id)
        path = directory / first_id / "media.json"
        media = json.loads(path.read_bytes())
        if failure == "second-track":
            media["mediaProbe"]["audio"]["index"] = 2
            media["loudness"]["audioStream"]["index"] = 2
        elif failure == "legacy-meter":
            media["loudness"].pop("method")
        elif failure == "missing-finisher":
            media.pop("audioFinishing")
        elif failure == "failed-finisher":
            media["audioFinishing"] = audio_finishing_receipt(
                media["videoSha256"], video_size=(path.parent / "candidate.mp4").stat().st_size,
                receipt_changes={"videoStreamPreserved": False},
            )
        elif failure == "agreeing-false-receipts":
            media["audioFinishing"] = audio_finishing_receipt(
                media["videoSha256"], video_size=(path.parent / "candidate.mp4").stat().st_size,
                audioPackets=1, decodedSamplesPerChannel=19_200, integratedLufs=-19.8,
            )
            media["loudness"] = dict(media["audioFinishing"]["loudness"])
        else:
            media["loudness"]["truePeakDbtp"] = -2.1
        row["mediaPreflight"] = nightly.write_json(path, media)
        nightly.write_json(index_path, index)

    stale_index(shard)
    refused = tmp_path / "refused-pool"
    with pytest.raises(nightly.Rejected, match=f"qualified_media_evidence_invalid {first_id} {reason}"):
        nightly.seal_pool(shards, refused, **pool_binding)
    assert not refused.exists()

    stale_index(output)
    seal = output / "SHA256SUMS.txt"
    paths = [line.split("  ", 1)[1] for line in seal.read_text(encoding="ascii").splitlines()]
    seal.write_text("".join(
        f"{nightly.file_receipt(output / path)['sha256']}  {path}\n" for path in paths
    ), encoding="ascii")
    with pytest.raises(picker.PlanError, match=f"POOL_CANDIDATE_MEDIA_INVALID {first_id} {reason}"):
        picker.verified_pool(output)


@pytest.mark.parametrize(
    ("field", "tied_score"),
    [
        ("visibleOpenerSha256", False),
        ("visibleOpenerSha256", True),
        ("exactStateId", False),
        ("dealHash", False),
        ("scenarioFamily", False),
    ],
)
@pytest.mark.usefixtures("first_audio_probe_standin")
def test_sealed_pool_excludes_cross_shard_repeats(
    tmp_path, pool_binding, capsys, field, tied_score, audio_finishing_receipt,
):
    shards = tmp_path / "shards"
    first_shard, second_shard = shards / "shard-0", shards / "shard-1"
    first = write_pool_shard(first_shard, range(14), audio_finishing_receipt, **pool_binding)["candidates"][0]
    second = write_pool_shard(second_shard, [14], audio_finishing_receipt, **pool_binding)
    (duplicate,) = second["candidates"]
    duplicate["scoreInputs"][field] = first["scoreInputs"][field]
    if field == "exactStateId":
        duplicate["scorecard"][field] = first["scorecard"][field]
    parts = duplicate["scorecard"]["parts"]
    if tied_score:
        parts["S"] += 1
        parts["K"] -= 1
    else:
        parts["R"] += 0.01
    nightly.write_json(second_shard / "candidate-index.json", second)
    winner, excluded = (first, duplicate) if tied_score else (duplicate, first)

    output = tmp_path / "pool"
    nightly.seal_pool(shards, output, **pool_binding)
    index, seal = picker.verified_pool(output)
    reason = f"repeat_{field}"
    assert index["exclusions"] == [
        {"id": excluded["id"], "reason": reason, "repeatsId": winner["id"]}
    ]
    assert len(index["qualified"]) == 14 and index["qualified"][0] == winner["id"]
    assert excluded["id"] not in index["qualified"]
    assert {path.name for path in output.iterdir() if path.is_dir()} == set(
        index["qualified"]
    )
    assert f"{reason} {excluded['id']} repeats {winner['id']}" in capsys.readouterr().out

    first_shard.rename(shards / "shard-2")
    reversed_output = tmp_path / "reversed-pool"
    nightly.seal_pool(shards, reversed_output, **pool_binding)
    assert picker.verified_pool(reversed_output) == (index, seal)


@pytest.mark.parametrize(
    ("count", "mechanisms", "shortfall"), [(14, 3, "size"), (15, 2, "mechanisms")]
)
@pytest.mark.usefixtures("first_audio_probe_standin")
def test_sealed_pool_checks_minimums_after_exclusion(
    tmp_path, pool_binding, capsys, count, mechanisms, shortfall, audio_finishing_receipt,
):
    shards = tmp_path / "shards"
    shard = shards / "shard-0"
    index = write_pool_shard(shard, range(count), audio_finishing_receipt, **pool_binding)
    rows = index["candidates"]
    first, duplicate = rows[0], rows[-1]
    for i, row in enumerate(rows[:-1]):
        row["scoreInputs"]["mechanism"] = i % mechanisms
    duplicate["scoreInputs"]["visibleOpenerSha256"] = first["scoreInputs"][
        "visibleOpenerSha256"
    ]
    nightly.write_json(shard / "candidate-index.json", index)

    output = tmp_path / "pool"
    with pytest.raises(nightly.Rejected, match=f"^pool_{shortfall}_below_minimum$"):
        nightly.seal_pool(shards, output, **pool_binding)
    log = capsys.readouterr().out
    assert (
        f"qualified={count} admitted={count - 1} excluded=1 mechanisms={mechanisms}"
        in log
    )
    assert f"repeat_visibleOpenerSha256 {duplicate['id']} repeats {first['id']}" in log
    assert not output.exists()


@pytest.mark.parametrize(("lead_count", "duplicate"), [(10, False), (9, False), (9, True), (8, False)])
@pytest.mark.usefixtures("first_audio_probe_standin")
def test_seal_requires_six_clips_outside_the_largest_mechanism(
    tmp_path, pool_binding, audio_finishing_receipt, lead_count, duplicate
):
    shards = tmp_path / "shards"
    shard = shards / "one"
    index = write_pool_shard(shard, range(14 + duplicate), audio_finishing_receipt, **pool_binding)
    alternatives = ("FOLLOW_SUIT_CAPTURE", "VOID_OFF_SUIT_DISCARD", "TRUMP_RUFF")
    for position, row in enumerate(index["candidates"]):
        row["scoreInputs"]["mechanism"] = (
            "LEAD" if position < lead_count else alternatives[(position - lead_count) % 3]
        )
    if duplicate:
        index["candidates"][-1]["scoreInputs"]["dealHash"] = (
            index["candidates"][lead_count]["scoreInputs"]["dealHash"]
        )
    nightly.write_json(shard / "candidate-index.json", index)
    output = tmp_path / "pool"
    if lead_count > 8:
        with pytest.raises(nightly.Rejected, match="^pool_non_dominant_supply_below_minimum$"):
            nightly.seal_pool(shards, output, **pool_binding)
        assert not output.exists()
    else:
        nightly.seal_pool(shards, output, **pool_binding)
        sealed, _ = picker.verified_pool(output)
        assert len(sealed["qualified"]) == 14 and sealed["postingAuthorized"] is False


@pytest.fixture
def nightly_pick(tmp_path, monkeypatch, capsys, sealed_nightly_pool):
    artifact, run, _ = sealed_nightly_pool
    ledger = tmp_path / "history.json"
    output = tmp_path / "picks"
    output.mkdir()
    caption_pool = tmp_path / "captions.json"
    private = tmp_path / "caption-rules.json"
    reference = tmp_path / "slots.json"
    now = datetime(2026, 1, 1, tzinfo=UTC)
    clock = SimpleNamespace(now=lambda _: now, fromisoformat=datetime.fromisoformat)
    history = [
        {
            "id": "1",
            "status": "CONFIRMED",
            "platform": "TikTok",
            "url": "https://example.test/@synthetic/video/1",
            "mechanism": "opening",
        }
    ]
    nightly.write_json(ledger, {"records": history})
    caption_sha = nightly.write_json(
        caption_pool,
        {
            "captions": [
                {"text": f"synthetic-{i}", "sha256": f"{i:064x}"}
                for i in range(picker.PICKS)
            ]
        },
    )["sha256"]
    private_sha = nightly.write_json(private, {})["sha256"]
    reference_sha = nightly.write_json(
        reference,
        {
            "slots": [
                {"slotUtc": f"2026-01-01T{hour:02}:00:00Z"} for hour in (9, 12, 15, 18)
            ]
        },
    )["sha256"]

    def read_pinned(path, digest):
        raw = path.read_bytes()
        assert sha256(raw).hexdigest() == digest
        return raw

    def read_history(value, binding, at, inputs):
        assert at == now
        known = [row for row in value["records"] if row["status"] == "CONFIRMED"]
        return known, set(), [], [], [(now, now, row) for row in known], []

    gate = SimpleNamespace(
        LEDGER=ledger,
        PRIVATE=private,
        PRIVATE_SHA=private_sha,
        CAPTION_POOL_SHA=caption_sha,
        CONFIRMED="CONFIRMED",
        POST_STATUSES={"CONFIRMED"},
        Inputs=lambda: SimpleNamespace(read=read_pinned),
        parse=json.loads,
        history=read_history,
        check_caption=lambda *args: [],
        check_history=lambda *args: ([], 15),
        check_score=lambda *args: [],
        variety_windows=lambda chronology: ([entry[2] for entry in chronology], []),
    )
    for module in (picker, shadow):
        monkeypatch.setattr(module, "datetime", clock)
    monkeypatch.setattr(picker, "load_gate", lambda *args: gate)

    def pick(*, download=False, verify_source=False, public_bundle=None):
        capsys.readouterr()
        flags = {
            "ledger": ledger,
            "caption-pool": caption_pool,
            "gate": tmp_path / "gate.py",
            "policy": tmp_path / "policy" / "gate.json",
            "output": output,
        }
        if not download:
            flags["artifact"] = artifact
        if public_bundle is not None:
            flags["artifact"] = public_bundle / "pool"
            flags["public-source-record"] = public_bundle / picker.PUBLIC_SOURCE
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "picker",
                *(
                    str(arg)
                    for key, value in flags.items()
                    for arg in (f"--{key}", value)
                ),
            ],
        )
        with monkeypatch.context() as context:
            if not verify_source:
                context.setattr(render_kickoff, "verify_source_freshness", lambda *args: None)
            code = picker.main()
        return code, capsys.readouterr().out.strip()

    handoff = output / f"pick-{run['databaseId']}" / "candidate-pick.json"

    def build():
        return shadow.build_day(
            handoff,
            ledger,
            reference,
            reference_sha,
            0,
            tmp_path / "shadow",
            gate=gate,
            caption_pool=caption_pool,
        )

    return SimpleNamespace(
        pick=pick,
        handoff=handoff,
        build=build,
        ledger=ledger,
        history=history,
        artifact=artifact,
        run=run,
        gate=gate,
        caption_pool=caption_pool,
        reference=reference,
        reference_sha=reference_sha,
    )


@pytest.mark.parametrize("case", ["match", "tree-mismatch", "expired", "stale-code", "stale-policy", "missing-main"])
def test_pick_uses_the_recorded_public_source_offline(tmp_path, monkeypatch, nightly_pick, case):
    index = json.loads((nightly_pick.artifact / picker.INDEX).read_bytes())
    main = index["sourceCommit"]
    tree = index["sourceTree"]
    now = datetime(2026, 1, 1, tzinfo=UTC)

    def download(repo, output, observed_at):
        assert (repo, observed_at) == ("github.com/BalootX/balootx-platform", now)
        shutil.copytree(nightly_pick.artifact, output)
        return {**nightly_pick.run, "createdAt": "2025-12-31T23:50:00Z"}

    monkeypatch.setattr(picker, "download_pool", download)
    monkeypatch.setattr(render_kickoff, "public_main_head", lambda policy: main)

    def git(checkout, command, *args, **kwargs):
        assert command in ("rev-parse", "hash-object")
        if case == "missing-main":
            raise ValueError("missing main tree")
        stale = {"stale-code": "pick_nightly_candidates.py", "stale-policy": "render-kickoff.json"}
        if command == "hash-object" and Path(args[-1]).name == stale.get(case):
            return "f" * 40
        return tree

    monkeypatch.setattr(render_kickoff, "git", git)
    handover = tmp_path / "public-handover"
    if case in ("stale-code", "stale-policy", "missing-main"):
        reason = "CHECKOUT" if case == "missing-main" else "AUTHORITY"
        with pytest.raises(picker.PlanError, match=f"PUBLIC_POOL_PICKUP_{reason}_STALE"):
            picker.fetch_public_pool(handover)
        assert not handover.exists()
        return
    picker.fetch_public_pool(handover)
    record = handover / picker.PUBLIC_SOURCE
    body = json.loads(record.read_bytes())
    assert body["mainHead"] == main and body["mainTree"] == tree
    if case == "tree-mismatch":
        body["mainTree"] = "f" * 40
        record.write_text(json.dumps(body), encoding="utf-8")
    elif case == "expired":
        index_age_seconds = render_kickoff.load_policy()["maxReceiptAgeSeconds"]
        body["runCreatedAt"] = (now - timedelta(hours=1)).isoformat()
        body["checkedAt"] = (now - timedelta(seconds=index_age_seconds + 1)).isoformat()
        record.write_text(json.dumps(body), encoding="utf-8")

    def unexpected_network(*args, **kwargs):
        pytest.fail("An offline scheduled pick must not fetch Git data or an Actions artifact")

    monkeypatch.setattr(render_kickoff, "git", unexpected_network)
    monkeypatch.setattr(render_kickoff, "public_main_head", unexpected_network)
    monkeypatch.setattr(picker, "download_pool", unexpected_network)
    status, message = nightly_pick.pick(verify_source=True, public_bundle=handover)
    if case == "match":
        assert (status, message) == (0, "NIGHTLY_PICK_READY")
        assert json.loads(nightly_pick.handoff.read_bytes())["status"] == "NEVER_POST"
    else:
        reason = "MISMATCH" if case == "tree-mismatch" else "STALE"
        assert (status, message) == (1, f"NIGHTLY_PICK_HELD PUBLIC_POOL_SOURCE_{reason}")
        assert not nightly_pick.handoff.exists()


@pytest.mark.parametrize(("change", "dispatch", "tamper"), [
    ("DESIGN.md", False, None),
    ("src/baloot_platform/service/foundry_dashboard/e2e/foundry_ortools_operator.spec.ts", True, None),
    ("DESIGN.md", False, "sourceTree"),
    ("DESIGN.md", False, "sourceCommit"),
    ("DESIGN.md", False, "mainTree"),
])
def test_public_pool_crosses_a_nonproducing_merge_and_is_picked_offline(
    tmp_path, monkeypatch, nightly_pick, change, dispatch, tamper,
):
    checkout = tmp_path / "checkout"
    scripts = checkout / "scripts"
    scripts.mkdir(parents=True)
    for path in (Path(picker.__file__), Path(render_kickoff.__file__),
                 render_kickoff.POLICY, render_kickoff.POLICY_SCHEMA):
        shutil.copyfile(path, scripts / path.name)
    monkeypatch.setattr(picker, "__file__", str(scripts / "pick_nightly_candidates.py"))
    monkeypatch.setattr(render_kickoff, "TRUSTED_ROOT", checkout)
    monkeypatch.setattr(render_kickoff, "POLICY", scripts / "render-kickoff.json")
    monkeypatch.setattr(render_kickoff, "POLICY_SCHEMA", scripts / "render-kickoff.schema.json")

    def git(*args):
        return render_kickoff.git(checkout, *args, timeout=10)

    def commit(message):
        git("add", "--", ".")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", message)
        return git("rev-parse", "HEAD", "HEAD^{tree}").splitlines()

    git("init", "--quiet", "--template=", "--initial-branch=main")
    target = checkout / change
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("Original synthetic fixture\n", encoding="utf-8")
    source, source_tree = commit("Pool source")
    target.write_text("Revised synthetic fixture\n", encoding="utf-8")
    main, main_tree = commit("Update nonproducing source")
    assert main != source and main_tree != source_tree
    monkeypatch.setattr(render_kickoff, "public_main_head", lambda _: main)

    index_path = nightly_pick.artifact / picker.INDEX
    seal = nightly_pick.artifact / picker.SEAL
    old_digest = sha256(index_path.read_bytes()).hexdigest()
    index = json.loads(index_path.read_bytes())
    index.update(sourceCommit=source, sourceTree=source_tree)
    new_digest = nightly.write_json(index_path, index)["sha256"]
    seal.write_text(
        seal.read_text(encoding="ascii").replace(
            f"{old_digest}  {picker.INDEX}", f"{new_digest}  {picker.INDEX}",
        ),
        encoding="ascii",
    )
    run_id = nightly_pick.run["databaseId"]
    created = "2025-12-31T23:50:00Z"
    repo = f"{picker.PUBLIC_HOST}/{picker.PUBLIC_REPO}"

    def gh(*args, **kwargs):
        if args[0] == "api":
            assert dispatch
            assert args == (
                "api", "--hostname", picker.PUBLIC_HOST,
                f"repos/{picker.PUBLIC_REPO}/actions/runs/{run_id}",
            )
            return json.dumps({
                "id": run_id, "run_attempt": 1, "event": "workflow_dispatch",
                "path": f".github/workflows/{picker.WORKFLOW}", "head_branch": "main",
                "head_sha": source, "status": "completed", "conclusion": "success",
                "triggering_actor": {
                    "id": render_kickoff.load_policy()["nightlyDispatchActorId"], "type": "Bot",
                },
                "created_at": created,
            }).encode()
        if args[:2] == ("run", "list"):
            assert not dispatch
            assert args[2:10] == (
                "--repo", repo, "--workflow", picker.WORKFLOW, "--branch", "main", "--event", "schedule",
            )
            return json.dumps([{"databaseId": run_id, "headSha": source, "createdAt": created}]).encode()
        assert args[:8] == ("run", "download", str(run_id), "--repo", repo, "--name", picker.ARTIFACT, "--dir")
        shutil.copytree(nightly_pick.artifact, Path(args[8]))

    monkeypatch.setattr(picker, "gh", gh)
    handoff = tmp_path / "public-handoff"
    picker.fetch_public_pool(handoff, dispatch_run_id=run_id if dispatch else None)
    record_path = handoff / picker.PUBLIC_SOURCE
    record = json.loads(record_path.read_bytes())
    assert (record["schemaVersion"], record["runId"], record["poolSealSha256"]) == (
        2, run_id, sha256(seal.read_bytes()).hexdigest(),
    )
    assert (record["sourceCommit"], record["sourceTree"]) == (source, source_tree)
    assert (record["mainHead"], record["mainTree"]) == (main, main_tree)
    if tamper:
        record[tamper] = "invalid" if tamper == "mainTree" else "f" * 40
        record_path.write_text(json.dumps(record), encoding="utf-8")

    def unexpected_network(*args, **kwargs):
        pytest.fail("Offline pickup must not contact Git or GitHub")

    monkeypatch.setattr(render_kickoff, "git", unexpected_network)
    monkeypatch.setattr(render_kickoff, "public_main_head", unexpected_network)
    monkeypatch.setattr(picker, "gh", unexpected_network)
    status, message = nightly_pick.pick(verify_source=True, public_bundle=handoff)
    if tamper:
        reason = "RECORD_INVALID" if tamper == "mainTree" else "MISMATCH"
        assert (status, message) == (1, f"NIGHTLY_PICK_HELD PUBLIC_POOL_SOURCE_{reason}")
        assert not nightly_pick.handoff.exists()
    else:
        assert (status, message) == (0, "NIGHTLY_PICK_READY")
        assert json.loads(nightly_pick.handoff.read_bytes())["status"] == "NEVER_POST"


@pytest.mark.parametrize(("case", "diagnostic"), [
    ("new-excluded-file", "PRODUCING_PATH_CHANGED"),
    ("checkout-attributes", "PRODUCING_PATH_CHANGED"),
    ("rename", "PRODUCING_PATH_CHANGED"),
    ("missing", "UNAVAILABLE"),
    ("shallow", "UNAVAILABLE"),
    ("merge", "NONLINEAR_OR_NOT_ANCESTOR"),
    ("non-ancestor", "NONLINEAR_OR_NOT_ANCESTOR"),
])
def test_public_pickup_holds_on_unsafe_or_unavailable_history(
    tmp_path, monkeypatch, capsys, case, diagnostic,
):
    checkout = tmp_path / "checkout"
    checkout.mkdir()

    def git(*args):
        return render_kickoff.git(checkout, *args, timeout=10)

    def commit(message):
        git("add", "--", ".")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", message)
        return git("rev-parse", "HEAD")

    git("init", "--quiet", "--template=", "--initial-branch=main")
    design = checkout / "DESIGN.md"
    design.write_text("Original design", encoding="utf-8")
    source = commit("Pool source")
    if case in {"merge", "non-ancestor"}:
        git("switch", "-qc", "side")
        (checkout / "side.txt").touch()
        side = commit("Side change")
        git("switch", "-q", "main")
    design.write_text("Revised design", encoding="utf-8")
    if case == "new-excluded-file":
        test_dir = checkout / "tests"
        test_dir.mkdir()
        (test_dir / "test_new.py").touch()
    elif case == "checkout-attributes":
        foundry = checkout / "src/baloot_platform/service/foundry_dashboard"
        foundry.mkdir(parents=True)
        (foundry / ".gitattributes").write_text("*.txt text eol=crlf\n", encoding="utf-8")
    elif case == "rename":
        path = checkout / "docs/ENGINE_GUIDE_AR.md"
        path.parent.mkdir()
        design.rename(path)
    main = commit("Update design")
    if case == "merge":
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "merge", "--no-ff", "--quiet", "side")
        main = git("rev-parse", "HEAD")
    elif case == "non-ancestor":
        source = side
    elif case == "missing":
        source = "a" * 40
    elif case == "shallow":
        clone = tmp_path / "shallow"
        git("clone", "--quiet", "--depth=1", checkout.as_uri(), str(clone))
        checkout = clone

    def download(_repo, pool, _now):
        pool.mkdir()
        (pool / picker.SEAL).write_bytes(b"synthetic seal")
        return {"headSha": source, "databaseId": 42, "createdAt": "2025-12-31T23:50:00Z"}

    monkeypatch.setattr(picker, "download_pool", download)
    monkeypatch.setattr(render_kickoff, "TRUSTED_ROOT", checkout)
    monkeypatch.setattr(render_kickoff, "public_main_head", lambda _: main)
    monkeypatch.setattr(render_kickoff, "verify_public_authority", lambda *_, **__: None)
    output = tmp_path / "handoff"
    monkeypatch.setattr(sys, "argv", ["pick", "--fetch-public-pool", str(output)])
    assert picker.main() == 1
    assert not output.exists()
    streams = capsys.readouterr()
    assert streams.out.strip() == "PUBLIC_POOL_HELD PUBLIC_POOL_NOT_CURRENT_MAIN"
    assert streams.err.strip() == f"PUBLIC_POOL_SOURCE_HISTORY {diagnostic}"


def test_public_pickup_rejects_a_different_repository(tmp_path, monkeypatch, capsys):
    bundle = tmp_path / "public-handover"
    monkeypatch.setattr(sys, "argv", ["picker", "--fetch-public-pool", str(bundle), "--repo", "fixture/other"])
    with pytest.raises(SystemExit) as error:
        picker.main()
    assert error.value.code == 2
    assert f"--fetch-public-pool requires {picker.PUBLIC_REPO}" in capsys.readouterr().err
    assert not bundle.exists()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("publicRemote", "https://example.invalid/BalootX/balootx-platform.git"),
        ("publicRemote", "https://github.com/fixture/other.git"),
        ("mainRef", "refs/heads/other"),
    ],
)
def test_public_pickup_rejects_changed_source_before_lookup(tmp_path, monkeypatch, key, value):
    policy = {**render_kickoff.load_policy(), key: value}
    monkeypatch.setattr(render_kickoff, "load_policy", lambda: policy)

    def unexpected_io(*args, **kwargs):
        pytest.fail("Unapproved pickup sources must be refused before staging or lookup")

    monkeypatch.setattr(picker, "TemporaryDirectory", unexpected_io)
    monkeypatch.setattr(picker, "download_pool", unexpected_io)
    monkeypatch.setattr(render_kickoff, "public_main_head", unexpected_io)
    with pytest.raises(picker.PlanError, match="PUBLIC_POOL_PICKUP_SOURCE_INVALID"):
        picker.fetch_public_pool(tmp_path / "public-handover")


def test_public_pickup_rejects_checkout_output_before_staging(tmp_path, monkeypatch):
    monkeypatch.setattr(render_kickoff, "TRUSTED_ROOT", tmp_path)

    def unexpected_stage(*args, **kwargs):
        pytest.fail("Pickup must never write into the trusted checkout")

    monkeypatch.setattr(picker, "TemporaryDirectory", unexpected_stage)
    with pytest.raises(picker.PlanError, match="PUBLIC_POOL_OUTPUT_OUTSIDE_CHECKOUT_REQUIRED"):
        picker.fetch_public_pool(tmp_path / "public-handover")


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("current", None),
        ("stale", "MANUAL_POOL_STALE: generate and seal a pool from current main"),
        ("foundry-attributes", "MANUAL_POOL_STALE: generate and seal a pool from current main"),
        ("different-tree", "MANUAL_POOL_SOURCE_TREE_MISMATCH: generate and seal a pool from current main"),
        ("missing-tree", "MANUAL_POOL_SOURCE_TREE_MISMATCH: generate and seal a pool from current main"),
        ("stale-authority", "MANUAL_POOL_FRESHNESS_UNVERIFIED: update the checkout and restore access to public main before retrying"),
        ("main-unavailable", "MANUAL_POOL_FRESHNESS_UNVERIFIED: update the checkout and restore access to public main before retrying"),
    ],
)
def test_manual_pool_uses_live_render_source_comparison(
    tmp_path, monkeypatch, nightly_pick, case, reason
):
    public = tmp_path / "public"
    scripts = public / "scripts"
    scripts.mkdir(parents=True)
    authority = (
        render_kickoff.TRUSTED_ROOT / "scripts/render_kickoff.py",
        render_kickoff.POLICY,
        render_kickoff.POLICY_SCHEMA,
    )
    for path in authority:
        shutil.copyfile(path, scripts / path.name)
    policy = {**render_kickoff.load_policy(), "publicRemote": public.as_uri()}
    monkeypatch.setattr(render_kickoff, "load_policy", lambda: policy)
    monkeypatch.setattr(render_kickoff, "TRUSTED_ROOT", public)
    monkeypatch.setattr(render_kickoff, "POLICY", scripts / authority[1].name)
    monkeypatch.setattr(render_kickoff, "POLICY_SCHEMA", scripts / authority[2].name)

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@users.noreply.github.com",
             "-c", "commit.gpgsign=false", *args], cwd=public, text=True, timeout=10,
        ).strip()

    git("init", "--initial-branch=main")
    layout = public / "layout.txt"
    layout.write_text("old renderer", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "Original renderer")
    old = git("rev-parse", "HEAD")
    if case == "foundry-attributes":
        attributes = public / "src/baloot_platform/service/foundry_dashboard/.gitattributes"
        attributes.parent.mkdir(parents=True)
        attributes.write_text("*.ts text eol=crlf\n", encoding="utf-8")
    else:
        layout.write_text("fixed renderer", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "Update renderer source")
    source = old if case in {"stale", "foundry-attributes"} else git("rev-parse", "HEAD")
    if case == "stale-authority":
        render_kickoff.POLICY.write_bytes(render_kickoff.POLICY.read_bytes() + b"\n")
    if case == "main-unavailable":
        policy["publicRemote"] = (tmp_path / "absent").as_uri()

    pool = nightly_pick.artifact
    index_path = pool / picker.INDEX
    index = json.loads(index_path.read_bytes())
    seal = pool / picker.SEAL
    old_entry = f"{sha256(index_path.read_bytes()).hexdigest()}  {picker.INDEX}"
    tree_commit = old if case == "different-tree" else source
    index.update(sourceCommit=source, sourceTree=git("rev-parse", f"{tree_commit}^{{tree}}"))
    if case == "missing-tree":
        del index["sourceTree"]
    digest = nightly.write_json(index_path, index)["sha256"]
    seal.write_text(
        seal.read_text(encoding="ascii").replace(old_entry, f"{digest}  {picker.INDEX}"),
        encoding="ascii",
    )

    code, status = nightly_pick.pick(verify_source=True)
    if reason is None:
        assert (code, status) == (0, "NIGHTLY_PICK_READY")
        assert json.loads(nightly_pick.handoff.read_bytes())["sourceCommit"] == source
    else:
        assert (code, status) == (1, f"NIGHTLY_PICK_HELD {reason}")
        assert not nightly_pick.handoff.exists()


def test_picker_holds_when_shadow_rejects_stale_history(nightly_pick):
    assert nightly_pick.pick() == (0, "NIGHTLY_PICK_READY")
    original = nightly_pick.handoff.read_bytes()
    nightly.write_json(
        nightly_pick.ledger, {"records": [*nightly_pick.history, {"status": "pending"}]}
    )
    with pytest.raises(picker.PlanError, match="SHADOW_PICK_BINDING_MISMATCH"):
        nightly_pick.build()
    code, status = nightly_pick.pick()
    assert (code, status) == (1, "NIGHTLY_PICK_HELD SHADOW_PICK_BINDING_MISMATCH")
    assert nightly_pick.handoff.read_bytes() == original


def private_slot_authority(tmp_path):
    authority = tmp_path / "slot-authority"
    authority.mkdir(mode=0o700)
    return authority


@pytest.mark.parametrize(("case", "outcome", "branch", "reason"), [
    ("primary", "PREPARED", "PRIMARY", None),
    ("reserve", "PREPARED", "RESERVE", None),
    ("reserve-held", "SKIP", "NO_POST", "NO_POLICY_C_ELIGIBLE_CLIP"),
    ("skip", "SKIP", "NO_POST", "NO_POLICY_C_ELIGIBLE_CLIP"),
    ("posted", "SKIP", "NO_POST", "SLOT_ALREADY_POSTED"),
    ("post-time", "SKIP", "NO_POST", "SLOT_ALREADY_POSTED"),
    ("post-range", "UNKNOWN", None, "SLOT_HISTORY_ATTRIBUTION_AMBIGUOUS"),
    ("historical-time", "SKIP", "NO_POST", "SLOT_ALREADY_POSTED"),
    ("historical-range", "UNKNOWN", None, "SLOT_HISTORY_ATTRIBUTION_AMBIGUOUS"),
    ("unresolved", "UNKNOWN", None, "LEDGER_HISTORY_UNRESOLVED"),
    ("tampered", "UNKNOWN", None, "POOL_HASH_MISMATCH"),
    ("ledger-race", "UNKNOWN", None, "CANONICAL_LEDGER_CHANGED_DURING_PLANNING"),
    ("ledger-at-link", "UNKNOWN", None, "CANONICAL_LEDGER_CHANGED_DURING_PLANNING"),
    ("ledger-retarget", "UNKNOWN", None, "PLANNING_INPUT_PATH_CHANGED"),
    ("interrupted", "UNKNOWN", None, "SLOT_COMMIT_UNVERIFIED"),
    ("deadline-at-completion", "UNKNOWN", None, "SLOT_PREPARATION_DEADLINE_EXCEEDED"),
    ("commit-time", "PREPARED", "PRIMARY", None),
    ("backward-clock", "UNKNOWN", None, "SLOT_CLOCK_ORDER_INVALID"),
    ("late", "UNKNOWN", None, "SLOT_PREPARATION_DEADLINE_EXCEEDED"),
    ("last-utc-day", "PREPARED", "PRIMARY", None),
])
def test_scheduled_slot_handoff(tmp_path, monkeypatch, capsys, nightly_pick, case, outcome, branch, reason):
    fcntl = pytest.importorskip("fcntl")
    job = nightly_pick
    assert job.pick() == (0, "NIGHTLY_PICK_READY")
    gate = job.gate
    script = tmp_path / "gate.py"
    script.write_bytes(b"synthetic pinned gate")
    policy = tmp_path / "policy.md"
    policy.write_bytes(b"synthetic pinned policy")
    locations = tmp_path / "locations.json"
    locations_sha = nightly.write_json(locations, {
        "archiveRoot": ".", "canonicalLedger": job.ledger.name,
        "captionPool": job.caption_pool.name, "privateCaptionRules": gate.PRIVATE.name,
        "policy": policy.name,
    })["sha256"]
    pins = {
        "gateSha256": nightly.file_receipt(script)["sha256"],
        "policySha256": nightly.file_receipt(policy)["sha256"],
        "locationsSha256": locations_sha,
    }
    bound = (gate.Inputs(), gate.PRIVATE, pins)
    pick = json.loads(job.handoff.read_bytes())
    pick["gateBinding"] = pins
    nightly.write_json(job.handoff, pick)
    if case == "reserve-held":
        due = pick["days"][0][0]

        def sealed_screen(_known, _captions, _latest, _forbidden, binding, _chronology):
            if binding["captionSha256"] == due["captionSha256"] and binding["deal"] != due["id"]:
                return ["CONSECUTIVE_MECHANISM"], 0
            return [], 15

        gate.check_history = sealed_screen
    if case == "last-utc-day":
        reference = json.loads(job.reference.read_bytes())
        for row in reference["slots"]:
            row["slotUtc"] = "9999-12-31" + row["slotUtc"][10:]
        job.reference_sha = nightly.write_json(job.reference, reference)["sha256"]
    monkeypatch.setattr(shadow, "verify_clip", lambda _directory, row, _source: {
        "videoSha256": row["video"]["sha256"],
    })
    shadow_dir = tmp_path / "shadow"
    assert shadow.build_day(
        job.handoff, job.ledger, job.reference, job.reference_sha, 0, shadow_dir,
        gate=gate, caption_pool=job.caption_pool, bound_inputs=bound,
    ) == []
    day = json.loads((shadow_dir / shadow.SHADOW_DAY).read_bytes())
    primary = day["slots"][-1 if case == "last-utc-day" else 0]
    slot = primary["slotUtc"]
    stamp = datetime.fromisoformat(slot)
    deadline = stamp + timedelta(minutes=30)
    now = deadline if case == "late" else stamp + timedelta(minutes=1)
    tick = 0
    monkeypatch.setattr(shadow, "datetime", SimpleNamespace(now=lambda _: now, fromisoformat=datetime.fromisoformat))
    monkeypatch.setattr(shadow, "boottime_ns", lambda: tick)
    monkeypatch.setattr(shadow, "boot_clock_identity", lambda: "c" * 64)
    monkeypatch.setattr(slot_sequencer, "_load_gate_module", lambda *_: gate)
    monkeypatch.setattr(render_kickoff, "load_policy", lambda: {"offlineGate": pins})

    class GateInputs:
        def __init__(self):
            self.hashes = {}

        def read(self, path, expected=None, size=None):
            raw = path.read_bytes()
            digest = self.hashes[path.as_posix()] = sha256(raw).hexdigest()
            assert expected in (None, digest)
            return raw

        def path(self, relative):
            return (Path(self.locations["archiveRoot"]) / relative).resolve(strict=True)

    def load_locations(args, inputs):
        manifest = json.loads(inputs.read(args.locations, args.locations_sha))
        manifest["archiveRoot"] = str((args.locations.parent / manifest["archiveRoot"]).resolve())
        inputs.locations = manifest
        return manifest

    gate.Inputs = GateInputs
    gate.load_locations = load_locations
    gate.ledger_location = lambda args, _: args.ledger.resolve(strict=True)
    gate.relative_path = gate.sha = lambda value: value
    gate.Reject = ValueError
    # Keep the original pick and PASS report while the canonical ledger advances.
    extra = {**job.history[0], "id": "2", "mechanism": primary["mechanism"]}
    if case == "posted":
        extra["slotUtc"] = slot.replace("Z", "+00:00")
    if case.startswith("historical-"):
        extra["status"] = "HISTORICAL_POST_DEAL_VISUALLY_VERIFIED"
        gate.POST_STATUSES.add(extra["status"])
    nightly.write_json(job.ledger, {"records": [*job.history, extra]})
    ledger_arg = job.ledger
    if case == "ledger-retarget":
        ledger_arg = tmp_path / "ledger-alias.json"
        ledger_arg.symlink_to(job.ledger)
        alternate = tmp_path / "other-ledger.json"
        nightly.write_json(alternate, {"records": job.history})
        verify = shadow.verify_handoff

        def verify_and_retarget(*args, **kwargs):
            result = verify(*args, **kwargs)
            ledger_arg.unlink()
            ledger_arg.symlink_to(alternate)
            return result

        monkeypatch.setattr(shadow, "verify_handoff", verify_and_retarget)
    seen_history = []

    def read_history(value, _binding, at, _inputs):
        assert at == now
        assert value["records"][-1] == extra
        seen_history.append(True)
        older = stamp - timedelta(minutes=1)
        first = stamp if case in ("post-time", "historical-time") else older
        last = stamp if case in ("post-time", "post-range", "historical-time", "historical-range") else older
        chronology = [(older, older, value["records"][0]), (first, last, extra)]
        return value["records"], set(), [], [], chronology, [1] if case == "unresolved" else []

    def screen(known, _captions, _latest, _forbidden, binding, _chronology):
        nonlocal now
        assert known[-1] == extra
        if case == "ledger-race":
            job.ledger.write_bytes(b"{}")
        if case == "skip" or (case in ("reserve", "reserve-held") and binding["deal"] == primary["id"]):
            return ["CONSECUTIVE_MECHANISM"], 0
        if case == "backward-clock":
            now -= timedelta(seconds=1)
        return [], 15

    gate.history = read_history
    gate.check_history = screen
    if case == "tampered":
        (shadow_dir / shadow.COMBINATIONS).write_bytes(b"{}")
    output = tmp_path / "slot-records"
    output.mkdir(mode=0o700)
    authority = private_slot_authority(tmp_path)
    static_checks = set()
    if case == "primary":
        def checked_outside_custody(check, label):
            def checked(*args, **kwargs):
                for directory in (output, authority):
                    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        try:
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            pytest.fail(f"{label} ran while custody was locked")
                    finally:
                        os.close(fd)
                static_checks.add(label)
                return check(*args, **kwargs)

            return checked

        monkeypatch.setattr(shadow, "read_slots", checked_outside_custody(shadow.read_slots, "reference"))
        monkeypatch.setattr(shadow, "verified_shadow", checked_outside_custody(shadow.verified_shadow, "shadow"))
        monkeypatch.setattr(shadow, "verify_handoff", checked_outside_custody(shadow.verify_handoff, "pick and pool"))
    if case in ("ledger-at-link", "interrupted", "deadline-at-completion", "commit-time"):
        link = os.link

        def link_receipt(source, target, *, dst_dir_fd=None, follow_symlinks=True):
            nonlocal now, tick
            link(source, target, dst_dir_fd=dst_dir_fd, follow_symlinks=follow_symlinks)
            target = Path(f"/proc/self/fd/{dst_dir_fd}", target) if dst_dir_fd is not None else Path(target)
            if target.parent.resolve() == output and target.name == slot.replace(":", "") + ".json":
                if case in ("ledger-at-link", "interrupted"):
                    job.ledger.write_bytes(b"{}")
                if case == "interrupted":
                    raise KeyboardInterrupt
                if case == "deadline-at-completion":
                    now = deadline + timedelta(microseconds=1)
                if case == "commit-time":
                    committed_at = deadline - timedelta(microseconds=1)
                    tick += (committed_at - now) // timedelta(microseconds=1) * 1000
                    now = committed_at

        monkeypatch.setattr(slot_sequencer.os, "link", link_receipt)
    flags = {
        "pick": job.handoff, "ledger": ledger_arg, "reference": job.reference,
        "reference-sha": job.reference_sha, "caption-pool": job.caption_pool,
        "gate": script, "policy": policy,
        "locations": locations, "locations-sha": pins["locationsSha256"],
        "output": output, "prepare-slot": slot, "slot-authority": authority,
        "shadow-day": shadow_dir, "shadow-seal-sha": nightly.file_receipt(shadow_dir / picker.SEAL)["sha256"],
    }
    monkeypatch.setattr(sys, "argv", ["shadow", *(str(arg) for key, value in flags.items() for arg in (f"--{key}", value))])
    if case == "interrupted":
        with pytest.raises(KeyboardInterrupt):
            shadow.main()
        (uncommitted,) = output.iterdir()
        assert json.loads(uncommitted.read_bytes())["outcome"] == "PREPARED"
        assert not uncommitted.with_suffix(".commit").exists()
    if case == "primary":
        locked = os.open(output, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(locked, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert shadow.main() == 1
            assert json.loads(capsys.readouterr().out)["reason"] == "SLOT_PREPARATION_IN_PROGRESS"
            assert not list(output.iterdir()) and not seen_history
        finally:
            os.close(locked)
    assert shadow.main() == int(outcome == "UNKNOWN")
    if case == "primary":
        assert static_checks == {"reference", "shadow", "pick and pool"}
    first_log = json.loads(capsys.readouterr().out)
    path = output / (slot.replace(":", "") + (".unknown.json" if outcome == "UNKNOWN" else ".json"))
    raw = path.read_bytes()
    record = json.loads(raw)
    assert record["status"] == first_log["status"] == "NEVER_POST"
    assert record["submissionAttempts"] == first_log["submissionAttempts"] == 0
    assert record["postingAuthorized"] is False
    assert record["gateStatus"] == "STANDING_ADMISSION_AT_HANDOFF"
    assert record["scheduleTimeZone"] == "UTC"
    assert record["slotUtc"] == record["deduplicationKey"] == slot
    assert record["runId"] == first_log["runId"]
    if outcome == "PREPARED":
        assert {key: first_log[key] for key in record} == record
    else:
        assert not first_log["reused"]
    assert (record["outcome"], record.get("branch"), record.get("reason")) == (outcome, branch, reason)
    if case == "commit-time":
        assert datetime.fromisoformat(record["recordedAtUtc"]) < now
        frame = json.loads(path.with_suffix(".commit").read_bytes().splitlines()[1])
        assert frame["commitSample"]["utc"] == shadow.utc_text(now)
    if outcome == "PREPARED":
        clip = record["clipId"]
        assert (clip == primary["id"]) == (branch == "PRIMARY")
        if branch == "RESERVE":
            assert clip in {row["id"] for row in day["reserves"]}
        assert record["clipSha256"] == day["qa"][clip]["videoSha256"]
        assert record["evidence"]["ledgerSha256"] == sha256(job.ledger.read_bytes()).hexdigest()
        assert record["evidence"]["ledgerSha256"] != day["ledgerSha256"]
        assert record["evidence"]["pickSha256"] == day["pickSha256"]
    else:
        assert "clipId" not in record and "clipSha256" not in record
    saved = {item: item.read_bytes() for item in output.iterdir()}
    job.handoff.unlink()
    monkeypatch.setattr(shadow, "slot_decision", lambda *_args, **_kwargs: pytest.fail("slot was prepared twice"))
    sys.argv[sys.argv.index("--prepare-slot") + 1] = stamp.isoformat()
    assert shadow.main() == int(outcome == "UNKNOWN")
    repeated_log = json.loads(capsys.readouterr().out)
    if outcome == "PREPARED":
        assert repeated_log == first_log
    else:
        assert repeated_log["reused"] is True
    assert {item: item.read_bytes() for item in output.iterdir()} == saved
    assert len(seen_history) == int(case not in {"late", "tampered"})

    malformed_records = []
    if case == "primary":
        malformed_records = [
            json.dumps({key: value for key, value in record.items() if key != "clipSha256"}).encode(),
            json.dumps({**record, "outcome": ["PREPARED"]}).encode(),
            b'{"outcome": "UNKNOWN", "submissionAttempts": 1, ' + raw[1:],
            raw.replace(b'"evidence": {', b'"evidence": {"ledgerSha256": "discarded", ', 1),
        ]
    elif case == "skip":
        malformed_records = [json.dumps({key: value for key, value in record.items() if key != "reason"}).encode()]
    for invalid_bytes in malformed_records:
        assert invalid_bytes != raw
        path.with_suffix(".unknown.json").unlink(missing_ok=True)
        path.write_bytes(invalid_bytes)
        assert shadow.main() == 1
        log = json.loads(capsys.readouterr().out)
        assert (log["outcome"], log["reason"]) == ("UNKNOWN", "INVALID_EXISTING_SLOT_RECORD")
        assert path.read_bytes() == invalid_bytes


@pytest.mark.parametrize(("change", "reason"), [
    ("missing", "MISSING_OR_INVALID_SLOT_EVIDENCE_ARGUMENTS"),
    ("bare", "MISSING_OR_INVALID_SLOT_EVIDENCE_ARGUMENTS"),
    ("bad-pin", "MISSING_OR_INVALID_SLOT_EVIDENCE_ARGUMENTS"),
    ("bad-index", "INVALID_SHADOW_DAY_INDEX"),
])
def test_scheduled_slot_records_argument_failure(tmp_path, monkeypatch, capsys, change, reason):
    pytest.importorskip("fcntl")
    stamp = datetime(2026, 1, 1, 9, tzinfo=UTC)
    monkeypatch.setattr(shadow, "datetime", SimpleNamespace(now=lambda _: stamp, fromisoformat=datetime.fromisoformat))
    monkeypatch.setattr(shadow, "boottime_ns", lambda: 0)
    output = tmp_path / "records"
    output.mkdir(mode=0o700)
    argv = ["shadow", "--prepare-slot", stamp.isoformat(), "--output", str(output),
            "--slot-authority", str(private_slot_authority(tmp_path))]
    for key in ("pick", "ledger", "reference", "gate", "policy", "caption-pool", "locations", "shadow-day"):
        argv.extend((f"--{key}", str(tmp_path / key)))
    argv += ["--reference-sha", "a" * 64, "--locations-sha", "b" * 64]
    if change != "missing":
        argv.append("--shadow-seal-sha")
    if change == "bad-pin":
        argv.append("not-a-digest")
    if change == "bad-index":
        argv += ["c" * 64, "--day-index", "bad"]
    monkeypatch.setattr(sys, "argv", argv)
    assert shadow.main() == 1
    log = json.loads(capsys.readouterr().out)
    (path,) = output.iterdir()
    record = json.loads(path.read_bytes())
    assert record["runId"] == log["runId"]
    assert record["outcome"] == log["outcome"] == "UNKNOWN"
    assert record["reason"] == log["reason"] == reason


def test_scheduled_slot_rejects_caller_deadlines(tmp_path, monkeypatch, capsys):
    pytest.importorskip("fcntl")
    stamp = datetime(2026, 1, 1, 9, tzinfo=UTC)
    clock = SimpleNamespace(now=stamp + timedelta(minutes=10))
    monkeypatch.setattr(shadow, "datetime", SimpleNamespace(now=lambda _: clock.now, fromisoformat=datetime.fromisoformat))
    for offset, minute in ((10, 5), (40, 60)):
        clock.now = stamp + timedelta(minutes=offset)
        monkeypatch.setattr(sys, "argv", [
            "shadow", "--prepare-slot", stamp.isoformat(), "--output", str(tmp_path),
            "--deadline-utc", (stamp + timedelta(minutes=minute)).isoformat(),
        ])
        assert shadow.main() == 1
        assert json.loads(capsys.readouterr().out)["reason"] == "CALLER_SLOT_DEADLINE_UNSUPPORTED"
        assert not list(tmp_path.iterdir())


@pytest.fixture
def slot_commit_job(tmp_path, monkeypatch, capsys):
    pytest.importorskip("fcntl")
    start = datetime(2026, 1, 1, 9, tzinfo=UTC)
    slot = shadow.utc_text(start)
    output = tmp_path / "records"
    output.mkdir(mode=0o700)
    receipt = output / (slot.replace(":", "") + ".json")
    authority = private_slot_authority(tmp_path)
    clock = SimpleNamespace(now=start + timedelta(minutes=1), tick=0, outcome="PREPARED")
    deadline = start + timedelta(minutes=30)
    monkeypatch.setattr(shadow, "datetime", SimpleNamespace(now=lambda _: clock.now, fromisoformat=datetime.fromisoformat))
    monkeypatch.setattr(shadow, "boottime_ns", lambda: clock.tick)
    monkeypatch.setattr(shadow, "boot_clock_identity", lambda: "c" * 64)

    inputs = {}
    for key in ("pick", "ledger", "reference", "gate", "policy", "caption-pool", "locations", "shadow-day"):
        inputs[key] = tmp_path / key
        inputs[key].write_bytes(b"synthetic evidence")
    ledger = inputs["ledger"]
    ledger.write_text(json.dumps({"records": []}), encoding="utf-8")
    inputs["locations"].write_text(json.dumps({"ledger": ledger.name}), encoding="utf-8")
    ledger_digest = sha256(ledger.read_bytes()).hexdigest()
    location_digest = sha256(inputs["locations"].read_bytes()).hexdigest()

    def load_gate(args, *, input_files):
        def read(path):
            raw = path.read_bytes()
            input_files.pin(path, sha256(raw).hexdigest())
            return raw

        locations_raw = read(args.locations)
        manifest_digest = sha256(locations_raw).hexdigest()
        assert args.locations_sha == manifest_digest
        canonical = args.locations.parent / json.loads(locations_raw)["ledger"]
        input_files.bind(args.ledger, canonical)
        input_files.pin(canonical, sha256(canonical.read_bytes()).hexdigest())
        gate = SimpleNamespace(
            Inputs=object, Reject=ValueError,
            load_locations=lambda *_: {}, ledger_location=lambda *_: canonical,
        )
        tracked = SimpleNamespace(ledger_path=canonical, locations={}, read=read)
        binding = {"locationsSha256": manifest_digest,
                   "gateSha256": sha256(read(args.gate)).hexdigest(),
                   "policySha256": sha256(read(args.policy)).hexdigest()}
        return gate, (tracked, None, binding)

    def decide(args, _slot, _deadline, _gate, bound_inputs, observe_history, _static=None):
        tracked, _, binding = bound_inputs
        choice = (
            {"outcome": "PREPARED", "branch": "PRIMARY", "clipId": "candidate-0123456789abcdef-1",
             "clipSha256": "a" * 64, "captionSha256": "b" * 64}
            if clock.outcome == "PREPARED"
            else {"outcome": "SKIP", "branch": "NO_POST", "reason": "SLOT_ALREADY_POSTED"}
        )
        return {
            **choice,
            "evidence": {**dict.fromkeys(shadow.SLOT_EVIDENCE_DIGESTS, ledger_digest),
                         **binding,
                         "captionPoolSha256": sha256(tracked.read(args.caption_pool)).hexdigest(),
                         "ledgerLocatorSha256": shadow.ledger_locator_sha(SimpleNamespace(ledger_path=ledger))},
            "historyObservedAtUtc": shadow.utc_text(observe_history()),
        }

    monkeypatch.setattr(shadow, "load_nightly_gate", load_gate)
    monkeypatch.setattr(shadow, "verify_static_slot", lambda *_: None, raising=False)
    monkeypatch.setattr(shadow, "slot_decision", decide)

    def execute(mode="prepare", *, received=None, **overrides):
        argv = ["shadow", "--output", str(output), "--slot-authority", str(authority)]
        if mode == "accept":
            argv.append("--accept-prepared")
            monkeypatch.setattr(sys, "stdin", StringIO(json.dumps(received)))
            flags = {key: inputs[key] for key in ("ledger", "caption-pool", "gate", "policy", "locations")}
            flags["locations-sha"] = location_digest
        else:
            argv.extend(("--prepare-slot", slot))
            flags = {**inputs, **dict.fromkeys(("reference-sha", "shadow-seal-sha", "locations-sha"), location_digest)}
        flags.update({key.replace("_", "-"): value for key, value in overrides.items()})
        for key, path in flags.items():
            argv.extend((f"--{key}", str(path)))
        monkeypatch.setattr(sys, "argv", argv)
        code = shadow.main()
        return code, json.loads(capsys.readouterr().out)

    def expire():
        clock.now = deadline + timedelta(minutes=1)
        clock.tick = 30 * 60 * 1_000_000_000

    return SimpleNamespace(execute=execute, expire=expire, clock=clock, start=start, deadline=deadline, receipt=receipt,
                           authority=authority, admission=authority / receipt.with_suffix(".admission.json").name,
                           ledger=ledger, locations=inputs["locations"], gate=inputs["gate"], policy=inputs["policy"],
                           caption_pool=inputs["caption-pool"], commit=receipt.with_suffix(".commit"),
                           verification=authority / receipt.with_suffix(".verified.json").name,
                           recovery=receipt.with_suffix(".unknown.json"))


SLOT_FAULTS = ("ledger", "late", "backward", "forward", "monotonic-cutoff")
SLOT_OPERATIONS = [
    *((artifact, operation) for artifact in ("receipt", "commit", "verification", "recovery")
      for operation in ("write", "file-fsync", "link", "directory-fsync")),
    ("completion", "write"), ("completion", "file-fsync"),
]


@pytest.mark.parametrize(("artifact", "operation", "fault", "restart_after_fault"), [
    *((artifact, operation, fault, False) for artifact, operation in SLOT_OPERATIONS
      for fault in ("interrupt", *SLOT_FAULTS)),
    *(("completion", operation, fault, True) for operation in ("write", "file-fsync") for fault in SLOT_FAULTS),
])
@pytest.mark.parametrize("when", ["before", "after"])
def test_scheduled_slot_commit_boundary(slot_commit_job, monkeypatch, artifact, operation, when, fault, restart_after_fault):
    job = slot_commit_job
    active = None
    injected = False

    def inject(step, timing):
        nonlocal injected
        if injected or (active, step, timing) != (artifact, operation, when):
            return
        injected = True
        if fault == "interrupt":
            raise KeyboardInterrupt
        if fault == "ledger":
            job.ledger.write_bytes(b"new canonical history")
        elif fault == "late":
            job.clock.now = job.deadline + timedelta(microseconds=1)
        elif fault == "monotonic-cutoff":
            job.clock.tick += (job.deadline - job.clock.now) // timedelta(microseconds=1) * 1000 + 1
        else:
            job.clock.now += timedelta(seconds=1 if fault == "forward" else -1)
        if restart_after_fault:
            raise KeyboardInterrupt

    write_handoff = shadow.write_handoff

    def track(path, *args, **kwargs):
        nonlocal active
        active = {job.receipt.name: "receipt", job.commit.name: "commit", job.verification.name: "verification",
                  job.recovery.name: "recovery"}.get(path.name)
        try:
            return write_handoff(path, *args, **kwargs)
        finally:
            active = None

    temporary_file = slot_sequencer.NamedTemporaryFile

    def instrument_write(stream):
        write = stream.write

        def tracked_write(payload):
            inject("write", "before")
            count = write(payload)
            inject("write", "after")
            return count

        return SimpleNamespace(write=tracked_write, name=stream.name,
                               fileno=stream.fileno, flush=stream.flush,
                               seek=stream.seek, read=stream.read)

    @contextmanager
    def tracked_file(*args, **kwargs):
        with temporary_file(*args, **kwargs) as staged:
            yield instrument_write(staged)

    open_slot_file = shadow.open_slot_file

    @contextmanager
    def tracked_slot_file(*args, append=False):
        nonlocal active
        with open_slot_file(*args, append=append) as target:
            if not append:
                yield target
                return
            active = "completion"
            try:
                yield instrument_write(target)
            finally:
                active = None

    fsync = os.fsync
    link = os.link

    def tracked_sync(descriptor):
        step = "directory-fsync" if S_ISDIR(os.fstat(descriptor).st_mode) else "file-fsync"
        inject(step, "before")
        fsync(descriptor)
        inject(step, "after")

    def tracked_link(source, destination, **kwargs):
        inject("link", "before")
        link(source, destination, **kwargs)
        inject("link", "after")

    monkeypatch.setattr(shadow, "write_handoff", track)
    monkeypatch.setattr(slot_sequencer, "NamedTemporaryFile", tracked_file)
    monkeypatch.setattr(shadow, "open_slot_file", tracked_slot_file)
    monkeypatch.setattr(os, "fsync", tracked_sync)
    monkeypatch.setattr(os, "link", tracked_link)

    if artifact == "recovery":
        job.expire()
    if fault == "interrupt" or restart_after_fault:
        with pytest.raises(KeyboardInterrupt):
            job.execute()
        assert injected
        if fault == "interrupt":
            job.expire()
            code, outcome = job.execute()
        else:
            code, outcome = job.execute()
    else:
        code, outcome = job.execute()
        assert injected
        retried_code, retried = job.execute()
        assert (retried_code, retried["outcome"], retried["submissionAttempts"]) == (1, "UNKNOWN", 0)
    assert (code, outcome["outcome"], outcome["status"], outcome["submissionAttempts"]) == (
        1, "UNKNOWN", "NEVER_POST", 0,
    )
    if job.recovery.exists():
        assert json.loads(job.recovery.read_bytes())["outcome"] == "UNKNOWN"
    else:
        assert job.verification.exists()
        assert outcome["reason"] == "SLOT_PREPARATION_DEADLINE_EXCEEDED"


def rewrite_synthetic_commit(path, field, value):
    header, completion = (json.loads(raw) for raw in path.read_bytes().splitlines())
    if field == "committedAtUtc":
        completion["commitSample"]["utc"] = value
    else:
        header[field] = value
    raw = json.dumps(header, sort_keys=True).encode() + b"\n"
    completion["bindingSha256"] = sha256(raw).hexdigest()
    path.write_bytes(raw + json.dumps(completion, sort_keys=True).encode() + b"\n")


@pytest.mark.parametrize("damage", ["missing", "receiptSha256", "ledgerSha256", "committedAtUtc"])
def test_scheduled_slot_reuse_requires_matching_commit(slot_commit_job, damage):
    job = slot_commit_job
    assert job.execute()[0] == 0
    original = job.receipt.read_bytes()
    if damage == "missing":
        job.commit.unlink()
    else:
        value = (job.deadline + timedelta(seconds=1)).isoformat() if damage == "committedAtUtc" else "0" * 64
        rewrite_synthetic_commit(job.commit, damage, value)
    status, log = job.execute()
    assert (status, log["outcome"], log["reason"]) == (1, "UNKNOWN", "SLOT_COMMIT_UNVERIFIED")
    assert job.receipt.read_bytes() == original
    recovered = job.recovery.read_bytes()
    assert job.execute()[1]["reused"] is True
    assert job.recovery.read_bytes() == recovered


def test_scheduled_slot_power_loss_before_commit_directory_sync(slot_commit_job, monkeypatch):
    job = slot_commit_job
    fsync = os.fsync

    def lose_commit_before_sync(descriptor):
        if S_ISDIR(os.fstat(descriptor).st_mode) and job.commit.exists():
            job.commit.unlink()
            raise KeyboardInterrupt
        fsync(descriptor)

    monkeypatch.setattr(os, "fsync", lose_commit_before_sync)
    with pytest.raises(KeyboardInterrupt):
        job.execute()
    assert job.receipt.exists() and not job.commit.exists()
    job.expire()
    assert job.execute()[1]["reason"] == "SLOT_COMMIT_UNVERIFIED"
    assert json.loads(job.recovery.read_bytes())["outcome"] == "UNKNOWN"


@pytest.mark.parametrize("fault", ["ledger", "backward", "monotonic-cutoff"])
def test_scheduled_slot_restart_after_commit_link_fault(slot_commit_job, monkeypatch, fault):
    job = slot_commit_job
    link = os.link

    def link_then_interrupt(source, target, *, dst_dir_fd=None, follow_symlinks=True):
        destination = Path(f"/proc/self/fd/{dst_dir_fd}", target) if dst_dir_fd is not None else Path(target)
        if destination.resolve() != job.commit:
            return link(source, target, dst_dir_fd=dst_dir_fd, follow_symlinks=follow_symlinks)
        if fault == "ledger":
            job.ledger.write_bytes(b"new canonical history")
        elif fault == "backward":
            job.clock.now -= timedelta(seconds=1)
        else:
            job.clock.tick += 30 * 60 * 1_000_000_000
        link(source, target, dst_dir_fd=dst_dir_fd, follow_symlinks=follow_symlinks)
        raise KeyboardInterrupt

    monkeypatch.setattr(os, "link", link_then_interrupt)
    with pytest.raises(KeyboardInterrupt):
        job.execute()
    assert len(job.commit.read_bytes().splitlines()) == 1
    job.expire()
    code, outcome = job.execute()
    assert (code, outcome["outcome"], outcome["submissionAttempts"]) == (1, "UNKNOWN", 0)
    assert json.loads(job.recovery.read_bytes())["reason"] == "SLOT_COMMIT_UNVERIFIED"


def test_scheduled_slot_reuse_rejects_a_changed_deadline(slot_commit_job):
    job = slot_commit_job
    assert job.execute()[0] == 0
    receipt = json.loads(job.receipt.read_bytes())
    receipt["deadlineUtc"] = (job.deadline + timedelta(minutes=30)).isoformat()
    signed_bytes = json.dumps(receipt).encode()
    job.receipt.write_bytes(signed_bytes)
    rewrite_synthetic_commit(job.commit, "receiptSha256", sha256(signed_bytes).hexdigest())
    job.expire()
    assert job.execute()[1]["reason"] == "INVALID_EXISTING_SLOT_RECORD"
    assert job.receipt.read_bytes() == signed_bytes
    assert json.loads(job.recovery.read_bytes())["deadlineUtc"] == shadow.utc_text(job.deadline)


def test_scheduled_slot_retry_rechecks_canonical_history(slot_commit_job, monkeypatch):
    job = slot_commit_job
    initial = job.execute()
    assert initial[0] == 0
    receipt = job.receipt.read_bytes()
    journal = job.commit.read_bytes()
    monkeypatch.setattr(shadow, "slot_decision", lambda *_: pytest.fail("re-prepared the slot"))
    assert job.execute() == initial
    job.ledger.write_text(json.dumps({"records": [{
        "status": "CONFIRMED", "platform": "TikTok", "slotUtc": json.loads(receipt)["slotUtc"],
    }]}), encoding="utf-8")
    code, outcome = job.execute()
    assert (code, outcome["outcome"], outcome["reason"], outcome["submissionAttempts"]) == (
        1, "UNKNOWN", "CANONICAL_LEDGER_CHANGED_SINCE_PREPARATION", 0,
    )
    assert job.receipt.read_bytes() == receipt and job.commit.read_bytes() == journal
    assert job.execute()[1]["reused"] is True


@pytest.mark.parametrize("mode", ["prepare", "accept"])
@pytest.mark.parametrize("same_manifest_bytes", [False, True])
def test_scheduled_slot_rejects_alternate_locations_with_old_ledger(slot_commit_job, tmp_path, same_manifest_bytes, mode):
    job = slot_commit_job
    code, received = job.execute()
    assert code == 0
    receipt = job.receipt.read_bytes()
    commit = job.commit.read_bytes()
    alternate = tmp_path / "alternate-custody"
    alternate.mkdir()
    snapshot = alternate / (job.ledger.name if same_manifest_bytes else "older-ledger.json")
    snapshot.write_bytes(job.ledger.read_bytes())
    locations = alternate / job.locations.name
    manifest = job.locations.read_bytes() if same_manifest_bytes else json.dumps({"ledger": snapshot.name}).encode()
    locations.write_bytes(manifest)
    job.ledger.write_text(json.dumps({"records": [{
        "status": "CONFIRMED", "platform": "TikTok", "slotUtc": json.loads(receipt)["slotUtc"],
    }]}), encoding="utf-8")
    code, outcome = job.execute(mode, received=received, ledger=snapshot, locations=locations,
                                locations_sha=sha256(manifest).hexdigest())
    assert (code, outcome["outcome"], outcome["reason"], outcome["submissionAttempts"]) == (
        1, "UNKNOWN", "SLOT_LOCATIONS_BINDING_MISMATCH", 0,
    )
    assert job.receipt.read_bytes() == receipt and job.commit.read_bytes() == commit


def test_scheduled_slot_retry_uses_the_durable_commit_clock_floor(slot_commit_job, monkeypatch):
    job = slot_commit_job
    append = shadow.append_commit_completion

    def advance_then_append(*args):
        job.clock.now += timedelta(seconds=2)
        job.clock.tick += 2_000_000_000
        return append(*args)

    monkeypatch.setattr(shadow, "append_commit_completion", advance_then_append)
    assert job.execute()[0] == 0
    recorded_at = datetime.fromisoformat(json.loads(job.receipt.read_bytes())["recordedAtUtc"])
    frame = json.loads(job.commit.read_bytes().splitlines()[1])
    committed_at = datetime.fromisoformat(frame["commitSample"]["utc"])
    job.clock.now -= timedelta(seconds=1)
    assert recorded_at < job.clock.now < committed_at
    code, outcome = job.execute()
    assert (code, outcome["outcome"], outcome["reason"], outcome["submissionAttempts"]) == (
        1, "UNKNOWN", "SLOT_CLOCK_ORDER_INVALID", 0,
    )


def test_scheduled_slot_retry_holds_after_boot_clock_changes(slot_commit_job, monkeypatch):
    job = slot_commit_job
    assert job.execute()[0] == 0
    monkeypatch.setattr(shadow, "boot_clock_identity", lambda: "b" * 64)
    code, outcome = job.execute()
    assert (code, outcome["outcome"], outcome["reason"], outcome["submissionAttempts"]) == (
        1, "UNKNOWN", "SLOT_CLOCK_BOOT_CHANGED", 0,
    )


@pytest.mark.parametrize("step_us", [1_000, 10_000, 11_000, 12_000])
@given(widths=st.tuples(st.integers(0, 10_000), st.integers(0, 10_000)),
       read_positions=st.tuples(st.integers(0, 10_000), st.integers(0, 10_000)))
@example(widths=(10_000, 10_000), read_positions=(0, 10_000))
@example(widths=(10_000, 10_000), read_positions=(10_000, 0))
@example(widths=(10_000, 10_000), read_positions=(5_000, 9_000))
@example(widths=(0, 0), read_positions=(0, 0))
def test_scheduled_slot_clock_brackets_bound_every_possible_read(step_us, widths, read_positions):
    first_width, second_width = widths
    first_read, second_read = (width * position // 10_000 for width, position in zip(widths, read_positions, strict=True))
    slot = datetime(2026, 1, 1, 9, tzinfo=UTC)
    utc = slot + timedelta(minutes=1)
    first = shadow.ClockSample(0, utc + timedelta(microseconds=first_read), first_width * 1000)
    second = shadow.ClockSample(20_000_000, utc + timedelta(microseconds=20_000 + second_read - step_us),
                                (20_000 + second_width) * 1000)
    admission = shadow.SlotAdmission(slot, slot + timedelta(minutes=30), "a" * 64, 10_000_000, "b" * 64, first)
    elapsed_us = 20_000 + second_read - first_read - step_us
    max_possible_skew = max(abs(elapsed_us - boot_elapsed_us)
                            for boot_elapsed_us in (20_000 - first_width, 20_000 + second_width))
    if max_possible_skew <= 10_000:
        assert step_us <= 10_000
        assert admission.verify_sample(second, slot) == second
    else:
        with pytest.raises(shadow.PlanError, match="SLOT_CLOCK_ORDER_INVALID"):
            admission.verify_sample(second, slot)


@pytest.mark.parametrize("width_us,eligible", [(200, True), (11_000, False)])
def test_scheduled_slot_admits_normal_clock_brackets_and_holds_wide_ones(width_us, eligible):
    slot = datetime(2026, 1, 1, 9, tzinfo=UTC)
    utc = slot + timedelta(minutes=1)
    first = shadow.ClockSample(0, utc, width_us * 1000)
    second = shadow.ClockSample(20_000_000, utc + timedelta(milliseconds=20), (20_000 + width_us) * 1000)
    admission = shadow.SlotAdmission(slot, slot + timedelta(minutes=30), "a" * 64, 10_000_000, "b" * 64, first)
    if eligible:
        assert admission.verify_sample(second, slot) == second
    else:
        with pytest.raises(shadow.PlanError, match="SLOT_CLOCK_ORDER_INVALID"):
            admission.verify_sample(second, slot)


@pytest.mark.parametrize("mode", ["new", "reuse", "accept"])
def test_scheduled_slot_rejects_response_after_custody_close_crosses_deadlines(slot_commit_job, monkeypatch, mode):
    job = slot_commit_job
    prepared = None
    if mode != "new":
        code, prepared = job.execute()
        assert code == 0
    close = os.close
    directory = job.authority.stat()
    paused = False

    def close_with_pause(fd):
        nonlocal paused
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) == (directory.st_dev, directory.st_ino):
            assert job.verification.exists()
            job.expire()
            paused = True
        close(fd)

    monkeypatch.setattr(os, "close", close_with_pause)
    code, result = job.execute("accept" if mode == "accept" else "prepare", received=prepared)
    assert paused
    assert (code, result["outcome"], result["reason"], result["submissionAttempts"]) == (
        1, "UNKNOWN", "SLOT_PREPARATION_DEADLINE_EXCEEDED", 0,
    )
    assert "expiry" not in result


def test_scheduled_slot_receiver_checks_cutoffs_after_history_teardown(slot_commit_job, monkeypatch):
    job = slot_commit_job
    code, prepared = job.execute()
    assert (code, prepared["outcome"]) == (0, "PREPARED")
    open_canonical = slot_sequencer.open_canonical
    expired = False

    @contextmanager
    def expire_on_ledger_close(path, **kwargs):
        nonlocal expired
        with open_canonical(path, **kwargs) as stream:
            yield stream
        if path == job.ledger:
            job.expire()
            expired = True

    monkeypatch.setattr(slot_sequencer, "open_canonical", expire_on_ledger_close)
    code, rejected = job.execute("accept", received=prepared)
    assert expired
    assert (code, rejected["outcome"], rejected.get("reason"), rejected["submissionAttempts"]) == (
        1, "UNKNOWN", "SLOT_PREPARATION_DEADLINE_EXCEEDED", 0,
    )
    assert "expiry" not in rejected


@pytest.mark.parametrize("cutoff", ["boot", "utc", "both"])
def test_scheduled_slot_receiver_refuses_delayed_prepared_response(slot_commit_job, cutoff):
    job = slot_commit_job
    code, prepared = job.execute()
    assert (code, prepared["outcome"]) == (0, "PREPARED")
    assert prepared["expiry"]["deadlineUtc"] == shadow.utc_text(job.deadline)
    assert job.execute("accept", received=prepared)[0] == 0
    changed = {**prepared, "expiry": {**prepared["expiry"], "bootDeadlineNs": 9_999_999_999_999_999}}
    assert job.execute("accept", received=changed)[1]["reason"] == "INVALID_PREPARED_EXPIRY"
    if cutoff in ("boot", "both"):
        job.clock.tick = prepared["expiry"]["bootDeadlineNs"]
    if cutoff in ("utc", "both"):
        job.clock.now = job.deadline
    code, stale = job.execute("accept", received=prepared)
    assert (code, stale["outcome"], stale["reason"], stale["submissionAttempts"]) == (
        1, "UNKNOWN", "SLOT_PREPARATION_DEADLINE_EXCEEDED", 0,
    )


def test_scheduled_slot_receiver_rechecks_canonical_history(slot_commit_job):
    job = slot_commit_job
    code, prepared = job.execute()
    assert (code, prepared["outcome"]) == (0, "PREPARED")
    assert job.execute("accept", received=prepared) == (0, prepared)
    directories = (job.receipt.parent, job.authority)
    original = {path: path.read_bytes() for directory in directories for path in directory.iterdir()}
    job.ledger.write_text(json.dumps({"records": [{
        "status": "CONFIRMED", "platform": "TikTok", "slotUtc": prepared["slotUtc"],
    }]}), encoding="utf-8")

    code, rejected = job.execute("accept", received=prepared)
    assert (code, rejected["outcome"], rejected["reason"], rejected["submissionAttempts"]) == (
        1, "UNKNOWN", "CANONICAL_LEDGER_CHANGED_SINCE_PREPARATION", 0,
    )
    assert {path: path.read_bytes() for directory in directories for path in directory.iterdir()} == original


@pytest.mark.parametrize(("member", "reason"), [
    ("gate", "SLOT_GATE_BINDING_MISMATCH"),
    ("policy", "SLOT_POLICY_BINDING_MISMATCH"),
    ("caption_pool", "GATE_CAPTION_POOL_DIGEST_MISMATCH"),
])
def test_scheduled_slot_receiver_checks_pinned_inputs_with_unchanged_ledger(slot_commit_job, member, reason):
    job = slot_commit_job
    code, prepared = job.execute()
    assert (code, prepared["outcome"]) == (0, "PREPARED")
    ledger = job.ledger.read_bytes()
    getattr(job, member).write_bytes(b"different synthetic input")

    code, rejected = job.execute("accept", received=prepared)
    assert (code, rejected["outcome"], rejected["reason"], rejected["submissionAttempts"]) == (
        1, "UNKNOWN", reason, 0,
    )
    assert job.ledger.read_bytes() == ledger
    assert not job.recovery.exists()


@pytest.mark.parametrize(("mode", "boundary"), [
    ("new", "custody-close"), ("reuse", "custody-close"),
    ("accept", "custody-close"), ("accept", "final-clock"), ("accept", "snapshot-close"),
])
def test_scheduled_slot_rejects_ledger_change_at_return(slot_commit_job, monkeypatch, mode, boundary):
    job = slot_commit_job
    prepared = None
    if mode != "new":
        code, prepared = job.execute()
        assert (code, prepared["outcome"]) == (0, "PREPARED")
    advanced = False

    def advance_history():
        nonlocal advanced
        advanced = True
        job.ledger.write_text(json.dumps({"records": [{"slotUtc": shadow.utc_text(job.start)}]}), encoding="utf-8")

    if boundary == "custody-close":
        authority = job.authority.stat()
        close = os.close

        def advance_on_close(fd):
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino) == (authority.st_dev, authority.st_ino):
                advance_history()
            close(fd)

        monkeypatch.setattr(os, "close", advance_on_close)
    elif boundary == "snapshot-close":
        open_canonical = slot_sequencer.open_canonical

        @contextmanager
        def advance_on_ledger_close(path, **kwargs):
            with open_canonical(path, **kwargs) as source:
                yield source
            if path == job.ledger:
                advance_history()

        monkeypatch.setattr(slot_sequencer, "open_canonical", advance_on_ledger_close)
    else:
        clock_sample = shadow.clock_sample
        samples = 0

        def advance_after_final_sample(bound_ns):
            nonlocal samples
            sample = clock_sample(bound_ns)
            samples += 1
            if samples == 2:
                advance_history()
            return sample

        monkeypatch.setattr(shadow, "clock_sample", advance_after_final_sample)

    code, rejected = job.execute("accept" if mode == "accept" else "prepare", received=prepared)
    assert advanced
    assert (code, rejected["outcome"], rejected.get("reason"), rejected["submissionAttempts"]) == (
        1, "UNKNOWN", "CANONICAL_LEDGER_CHANGED_DURING_PLANNING", 0,
    )
    assert not job.recovery.exists()


def test_scheduled_slot_receiver_requires_ledger_inputs(slot_commit_job):
    job = slot_commit_job
    code, prepared = job.execute()
    assert code == 0
    code, rejected = job.execute("accept", received=prepared, ledger="")
    assert (code, rejected["outcome"], rejected["reason"], rejected["submissionAttempts"]) == (
        1, "UNKNOWN", "MISSING_OR_INVALID_SLOT_EVIDENCE_ARGUMENTS", 0,
    )


def test_scheduled_slot_receiver_binds_every_prepared_field_to_the_receipt(slot_commit_job):
    job = slot_commit_job
    code, prepared = job.execute()
    assert code == 0
    receipt = json.loads(job.receipt.read_bytes())
    assert prepared == {"event": "nightly_slot_preparation", **receipt, "expiry": prepared["expiry"]}
    assert job.execute("accept", received=prepared) == (0, prepared)
    directories = (job.receipt.parent, job.authority)
    original = {path: path.read_bytes() for directory in directories for path in directory.iterdir()}

    replacements = {
        "event": "other", "schemaVersion": float(receipt["schemaVersion"]),
        "status": "OTHER", "postingAuthorized": 0, "submissionAttempts": False,
        "gateStatus": "OTHER", "scheduleTimeZone": "OTHER", "deduplicationKey": "other",
        "slotUtc": shadow.utc_text(job.start + timedelta(hours=3)), "deadlineUtc": shadow.utc_text(job.start),
        "scheduleSha256": "f" * 64, "outcome": "SKIP", "runId": "f" * 32,
        "recordedAtUtc": shadow.utc_text(job.start), "historyObservedAtUtc": shadow.utc_text(job.start),
        "branch": "RESERVE", "clipId": "candidate-fedcba9876543210-1", "clipSha256": "f" * 64,
        "captionSha256": "f" * 64, "evidence": {**receipt["evidence"], "ledgerSha256": "f" * 64},
        "expiry": {**prepared["expiry"], "bootDeadlineNs": prepared["expiry"]["bootDeadlineNs"] + 1},
    }
    assert replacements.keys() == prepared.keys()
    changes = [{**prepared, key: value} for key, value in replacements.items()]
    changes += [{name: value for name, value in prepared.items() if name != key} for key in prepared]
    for section in ("evidence", "expiry"):
        changes.extend({**prepared, section: {**prepared[section], key: None}} for key in prepared[section])
    changes.append({**prepared, "unverifiedField": "synthetic"})
    for changed in changes:
        code, rejected = job.execute("accept", received=changed)
        assert (code, rejected["outcome"], rejected["submissionAttempts"]) == (1, "UNKNOWN", 0), changed
        assert {path: path.read_bytes() for directory in directories for path in directory.iterdir()} == original


@pytest.mark.parametrize("mode", ["prepare", "accept"])
@pytest.mark.parametrize("violation", ["0777", "foreign-owner"])
def test_scheduled_slot_holds_unsafe_record_directory(slot_commit_job, monkeypatch, mode, violation):
    job = slot_commit_job
    received = None
    if mode == "accept":
        code, received = job.execute()
        assert code == 0
    output = job.receipt.parent
    if violation == "0777":
        output.chmod(0o777)
    else:
        directory = output.stat()
        stat_fd = os.fstat

        def foreign_owner_on_record_fd(fd):
            status = stat_fd(fd)
            if (status.st_dev, status.st_ino) == (directory.st_dev, directory.st_ino):
                return SimpleNamespace(st_dev=status.st_dev, st_ino=status.st_ino,
                                       st_mode=status.st_mode, st_uid=os.geteuid() + 1)
            return status

        monkeypatch.setattr(os, "fstat", foreign_owner_on_record_fd)
    directories = (output, job.authority)
    original = {path: path.read_bytes() for directory in directories for path in directory.iterdir()}
    code, rejected = job.execute(mode, received=received)
    assert (code, rejected["outcome"], rejected["reason"], rejected["submissionAttempts"]) == (
        1, "UNKNOWN", "PRIVATE_SLOT_RECORD_DIRECTORY_REQUIRED", 0,
    )
    assert {path: path.read_bytes() for directory in directories for path in directory.iterdir()} == original


@pytest.mark.parametrize(("option", "reason"), [
    ("output", "PRIVATE_SLOT_RECORD_DIRECTORY_REQUIRED"),
    ("slot-authority", "PRIVATE_SLOT_AUTHORITY_DIRECTORY_REQUIRED"),
])
@pytest.mark.parametrize("mode", ["prepare", "accept"])
@pytest.mark.parametrize("component", ["parent", "leaf"])
def test_scheduled_slot_holds_when_directory_component_becomes_symlink(
    slot_commit_job, tmp_path, monkeypatch, option, reason, component, mode,
):
    job = slot_commit_job
    parent = tmp_path / "slot-boundary"
    path = parent / "private-directory"
    parent.mkdir()
    path.mkdir(mode=0o700)
    received = None
    if mode == "accept":
        code, received = job.execute(**{option: path})
        assert code == 0
    directories = (path, job.receipt.parent, job.authority)
    original = [{entry.name: entry.read_bytes() for entry in directory.iterdir()} for directory in directories]
    replaced = parent if component == "parent" else path
    moved = replaced.with_name("moved-directory")
    real_open = os.open
    swapped = False

    def open_after_directory_swap(name, flags, permissions=0o777, *, dir_fd=None):
        nonlocal swapped
        if not swapped and dir_fd is not None and name == replaced.name:
            replaced.rename(moved)
            replaced.symlink_to(moved, target_is_directory=True)
            swapped = True
        return real_open(name, flags, permissions, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", open_after_directory_swap)
    code, result = job.execute(mode, received=received, **{option: path})
    assert swapped
    assert (code, result["outcome"], result["reason"], result["submissionAttempts"]) == (
        1, "UNKNOWN", reason, 0,
    )
    preserved = moved / path.name if component == "parent" else moved
    assert [{entry.name: entry.read_bytes() for entry in directory.iterdir()}
            for directory in (preserved, *directories[1:])] == original


@pytest.mark.parametrize(("mode", "artifact", "reason"), [
    *((mode, artifact, reason) for mode in ("prepare", "accept") for artifact, reason in (
        ("admission", "SLOT_ADMISSION_UNVERIFIED"),
        ("receipt", "INVALID_EXISTING_SLOT_RECORD"),
        ("commit", "SLOT_COMMIT_UNVERIFIED"),
        ("verification", "SLOT_VERIFICATION_EVIDENCE_UNVERIFIED"),
    )),
    ("append", "commit", "SLOT_COMMIT_UNVERIFIED"),
])
def test_scheduled_slot_holds_when_custody_file_becomes_symlink(slot_commit_job, monkeypatch, mode, artifact, reason):
    job = slot_commit_job
    received = None
    if mode != "append":
        code, received = job.execute()
        assert code == 0
    target = getattr(job, artifact)
    moved = target.with_name("moved-record")
    real_open = os.open
    original = None

    def open_after_file_swap(name, flags, permissions=0o777, *, dir_fd=None):
        nonlocal original
        if original is None and dir_fd is not None and name == target.name:
            assert flags & os.O_CLOEXEC
            if mode == "append":
                assert flags & os.O_APPEND
            original = target.read_bytes()
            target.rename(moved)
            target.symlink_to(moved)
        return real_open(name, flags, permissions, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", open_after_file_swap)
    code, rejected = job.execute("accept" if mode == "accept" else "prepare", received=received)
    assert original is not None
    assert (code, rejected["outcome"], rejected["reason"], rejected["submissionAttempts"]) == (
        1, "UNKNOWN", reason, 0,
    )
    assert moved.read_bytes() == original


@pytest.mark.parametrize("mode", ["prepare", "accept"])
@pytest.mark.parametrize("violation", ["mode", "owner", "fifo"])
def test_scheduled_slot_refuses_unsafe_custody_file(slot_commit_job, monkeypatch, mode, violation):
    job = slot_commit_job
    code, received = job.execute()
    assert code == 0
    target = job.receipt
    if violation == "mode":
        target.chmod(0o640)
    elif violation == "owner":
        checked = target.stat()
        real_fstat = os.fstat

        def foreign_owner(fd):
            info = real_fstat(fd)
            if (info.st_dev, info.st_ino) == (checked.st_dev, checked.st_ino):
                return SimpleNamespace(st_mode=info.st_mode, st_uid=os.geteuid() + 1)
            return info

        monkeypatch.setattr(os, "fstat", foreign_owner)
    else:
        target.unlink()
        os.mkfifo(target, mode=0o600)

    code, rejected = job.execute(mode, received=received)
    assert (code, rejected["outcome"], rejected["reason"], rejected["submissionAttempts"]) == (
        1, "UNKNOWN", "INVALID_EXISTING_SLOT_RECORD", 0,
    )


@pytest.mark.skipif(sys.platform != "linux", reason="slot custody uses Linux descriptor links")
def test_private_handoff_links_validated_inode_after_staging_name_changes(tmp_path, monkeypatch):
    target = tmp_path / "handoff.json"
    handoff = {"status": "NEVER_POST", "submissionAttempts": 0}
    link = os.link
    linked_inode = None
    directory = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)

    def replace_staged_name(source, destination, *, dst_dir_fd=None, follow_symlinks=True):
        nonlocal linked_inode
        assert dst_dir_fd == directory and destination == target.name
        descriptor_path = Path(source)
        assert descriptor_path.parent == Path("/proc/self/fd") and follow_symlinks
        validated = descriptor_path.stat()
        linked_inode = (validated.st_dev, validated.st_ino)
        staged = descriptor_path.resolve(strict=True)
        staged.rename(staged.with_name("validated.json"))
        staged.write_bytes(b"other synthetic handoff")
        link(source, destination, dst_dir_fd=dst_dir_fd, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(os, "link", replace_staged_name)

    @contextmanager
    def validate():
        yield

    try:
        digest = slot_sequencer.write_handoff(target, handoff, validation=validate, directory_fd=directory)
    finally:
        os.close(directory)
    published = target.stat()
    assert (published.st_dev, published.st_ino) == linked_inode
    assert sha256(target.read_bytes()).hexdigest() == digest
    assert json.loads(target.read_bytes()) == handoff


@pytest.mark.skipif(sys.platform != "linux", reason="seal members are opened through Linux directory descriptors")
@pytest.mark.parametrize("member_kind", ["fifo", "oversized"])
def test_nightly_seal_rejects_unsafe_members_before_read(tmp_path, monkeypatch, member_kind):
    member = tmp_path / "synthetic.bin"
    if member_kind == "fifo":
        os.mkfifo(member)
    else:
        monkeypatch.setattr(picker, "MAX_SEALED_MEMBER_BYTES", 16, raising=False)
        member.write_bytes(b"x" * 17)
    seal = f"{'a' * 64}  {member.name}\n".encode("ascii")

    def reject_unchecked_hash(_path):
        pytest.fail("seal attempted an unchecked member read")

    monkeypatch.setattr(picker.notice, "_sha256", reject_unchecked_hash)
    with pytest.raises(picker.PlanError, match="POOL_HASH_MISMATCH"):
        picker.verified_seal(tmp_path, seal)


@pytest.mark.skipif(sys.platform != "linux", reason="O_PATH is a Linux inode inspection flag")
def test_nightly_seal_inspects_special_inode_without_io_open(tmp_path, monkeypatch):
    member = tmp_path / "synthetic.bin"
    os.mkfifo(member)
    seal = f"{'a' * 64}  {member.name}\n".encode("ascii")
    open_file = os.open
    inspected = False

    def checked_open(path, flags, *args, **kwargs):
        nonlocal inspected
        if path == member.name:
            assert flags & os.O_PATH, "special inode reached an ordinary I/O open"
            inspected = True
        return open_file(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", checked_open)
    monkeypatch.setattr(os, "supports_dir_fd", os.supports_dir_fd | {checked_open})
    with pytest.raises(picker.PlanError, match="POOL_HASH_MISMATCH"):
        picker.verified_seal(tmp_path, seal)
    assert inspected


@pytest.mark.parametrize("relationship", ["same", "nested-records", "nested-authority"])
def test_scheduled_slot_holds_overlapping_private_directories(slot_commit_job, relationship):
    job = slot_commit_job
    output = job.receipt.parent
    authority = job.authority
    if relationship == "same":
        authority = output
    elif relationship == "nested-records":
        output = authority / "nested"
        output.mkdir(mode=0o700)
    else:
        authority = output / "nested"
        authority.mkdir(mode=0o700)

    code, result = job.execute(output=output, **{"slot-authority": authority})
    assert (code, result["outcome"], result["reason"], result["submissionAttempts"]) == (
        1, "UNKNOWN", "PRIVATE_SLOT_AUTHORITY_DIRECTORY_REQUIRED", 0,
    )
    assert not any(path.is_file() for directory in (output, authority) for path in directory.iterdir())


def test_scheduled_slot_reuse_rejects_twelve_millisecond_step_across_fsync(slot_commit_job, monkeypatch):
    job = slot_commit_job
    rolled_back = False

    def full_width_sample(bound_ns):
        before = job.clock.tick
        job.clock.tick += bound_ns
        read_ns = bound_ns * 9 // 10 if rolled_back else bound_ns // 2
        utc = job.clock.now + timedelta(microseconds=(before + read_ns) // 1000,
                                        milliseconds=-12 if rolled_back else 0)
        return shadow.require_clock_sample(shadow.ClockSample(before, utc, job.clock.tick), bound_ns)

    monkeypatch.setattr(shadow, "clock_sample", full_width_sample)
    assert job.execute()[0] == 0
    verified_reuse = shadow.verify_prepared
    checked = []

    def track_verification(*args, **kwargs):
        sample = verified_reuse(*args, **kwargs)
        checked.append(sample)
        return sample

    fsync = os.fsync
    frame = job.commit.stat()

    def step_during_frame_sync(fd):
        nonlocal rolled_back
        fsync(fd)
        opened = os.fstat(fd)
        if checked and (opened.st_dev, opened.st_ino) == (frame.st_dev, frame.st_ino):
            rolled_back = True

    monkeypatch.setattr(shadow, "verify_prepared", track_verification)
    monkeypatch.setattr(os, "fsync", step_during_frame_sync)
    code, outcome = job.execute()
    assert rolled_back and len(checked) == 1
    assert (code, outcome["outcome"], outcome["reason"], outcome["submissionAttempts"]) == (
        1, "UNKNOWN", "SLOT_CLOCK_ORDER_INVALID", 0,
    )


@pytest.mark.parametrize("prepared", [False, True])
def test_scheduled_slot_forward_utc_cannot_grant_live_preparation(slot_commit_job, prepared):
    job = slot_commit_job
    if prepared:
        assert job.execute()[0] == 0
    job.clock.now = job.deadline + timedelta(minutes=1)
    code, outcome = job.execute()
    assert (code, outcome["outcome"], outcome["reason"], outcome["submissionAttempts"]) == (
        1, "UNKNOWN", "SLOT_PREPARATION_DEADLINE_EXCEEDED", 0,
    )


@pytest.mark.parametrize("wide_anchor", [True, False], ids=["descheduled-sample", "backward-step-during-fsync"])
def test_scheduled_slot_rejects_deschedule_and_backward_fsync_step(slot_commit_job, monkeypatch, wide_anchor):
    job = slot_commit_job
    reads = 0
    in_completion = sync_fault = False
    append = shadow.append_commit_completion
    fsync = os.fsync

    def monotonic():
        nonlocal reads
        reads += 1
        if wide_anchor and reads == 2:
            job.clock.tick += 10_000_000_000
        return job.clock.tick

    def append_with_fault(*args):
        nonlocal in_completion
        if wide_anchor:
            job.clock.now += timedelta(seconds=10)
        in_completion = True
        try:
            return append(*args)
        finally:
            in_completion = False

    def sync(descriptor):
        nonlocal sync_fault
        fsync(descriptor)
        if in_completion:
            sync_fault = True
            job.clock.tick += 3_000_000_000
            job.clock.now += timedelta(seconds=3) - timedelta(seconds=2)

    monkeypatch.setattr(shadow, "boottime_ns", monotonic)
    monkeypatch.setattr(shadow, "append_commit_completion", append_with_fault)
    monkeypatch.setattr(os, "fsync", sync)
    code, outcome = job.execute()
    reason = "SLOT_CLOCK_SAMPLE_TOO_WIDE" if wide_anchor else "SLOT_CLOCK_ORDER_INVALID"
    assert (code, outcome["outcome"], outcome["reason"], outcome["submissionAttempts"]) == (1, "UNKNOWN", reason, 0)
    assert sync_fault == (not wide_anchor)
    assert not job.verification.exists()
    if not wide_anchor:
        assert job.execute()[1]["outcome"] == "UNKNOWN"


@pytest.mark.parametrize("position", [2, 3, 4], ids=["live-entry", "history-observation", "receipt-time"])
@pytest.mark.parametrize("step", [-2, 2], ids=["backward", "forward"])
def test_scheduled_slot_rejects_clock_steps_before_receipt(slot_commit_job, monkeypatch, position, step):
    job = slot_commit_job
    sample = shadow.clock_sample
    count = 0

    def step_sample(bound_ns):
        nonlocal count
        count += 1
        if count == position:
            job.clock.now += timedelta(seconds=step)
        return sample(bound_ns)

    monkeypatch.setattr(shadow, "clock_sample", step_sample)
    code, outcome = job.execute()
    assert count == position
    assert (code, outcome["outcome"], outcome["reason"], outcome["submissionAttempts"]) == (
        1, "UNKNOWN", "SLOT_CLOCK_ORDER_INVALID", 0,
    )
    assert not job.receipt.exists()


@pytest.mark.parametrize(("phase", "boundary"), [
    ("before-link", 0), ("before-frame", 1), ("after-frame-sync", 2), ("after-evidence-sync", 3),
    ("reuse-before-sync", 0), ("reuse-after-sync", 1),
])
@pytest.mark.parametrize("sample_index", [0, 1], ids=["before-ledger-read", "after-ledger-read"])
@pytest.mark.parametrize("step", [-2, 2], ids=["backward", "forward"])
def test_scheduled_slot_rejects_clock_steps_at_each_verification_sample(
    slot_commit_job, monkeypatch, phase, boundary, sample_index, step,
):
    job = slot_commit_job
    if phase.startswith("reuse-"):
        assert job.execute()[0] == 0
    verify = shadow.verify_prepared
    sample = shadow.clock_sample
    calls = 0
    sample_position = None
    injected = False

    def verify_with_step(*args, **kwargs):
        nonlocal calls, sample_position
        sample_position = 0 if calls == boundary else None
        calls += 1
        try:
            return verify(*args, **kwargs)
        finally:
            sample_position = None

    def step_sample(bound_ns):
        nonlocal sample_position, injected
        if sample_position == sample_index:
            job.clock.now += timedelta(seconds=step)
            injected = True
        if sample_position is not None:
            sample_position += 1
        return sample(bound_ns)

    monkeypatch.setattr(shadow, "verify_prepared", verify_with_step)
    monkeypatch.setattr(shadow, "clock_sample", step_sample)
    code, outcome = job.execute()
    assert injected
    assert (code, outcome["outcome"], outcome["reason"], outcome["submissionAttempts"]) == (
        1, "UNKNOWN", "SLOT_CLOCK_ORDER_INVALID", 0,
    )


def test_scheduled_slot_rejects_writable_evidence_custody(slot_commit_job):
    job = slot_commit_job
    job.authority.chmod(0o770)
    assert job.execute()[1]["reason"] == "PRIVATE_SLOT_AUTHORITY_DIRECTORY_REQUIRED"
    assert not job.receipt.exists()


def test_scheduled_slot_has_no_submission_entry_point():
    blocked = ("publisher", "publication_service", "publish", "submit")
    for module in (shadow, picker):
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [alias.name for alias in node.names]
                if isinstance(node, ast.ImportFrom) and node.module:
                    names.append(node.module)
                assert not any(word in name.lower() for word in blocked for name in names)
            if isinstance(node, ast.Call) and isinstance(node.func, (ast.Name, ast.Attribute)):
                name = node.func.id if isinstance(node.func, ast.Name) else node.func.attr
                assert not name.lower().startswith(blocked)
                assert ast.unparse(node.func) not in {"gate.evaluate", "gate.main", "gate.inspect_route"}


@pytest.mark.parametrize("change", [None, "invalid", "different-selection"])
def test_picker_reuses_only_the_current_selection(nightly_pick, change):
    assert nightly_pick.pick() == (0, "NIGHTLY_PICK_READY")
    handoff = nightly_pick.handoff
    if change == "invalid":
        handoff.write_bytes(b"{}")
    elif change == "different-selection":
        pick = json.loads(handoff.read_bytes())
        pick["days"].reverse()
        nightly.write_json(handoff, pick)
    original = handoff.read_bytes()
    code, status = nightly_pick.pick()
    assert code == (1 if change else 0)
    assert status.startswith("NIGHTLY_PICK_HELD" if change else "NIGHTLY_PICK_READY")
    assert handoff.read_bytes() == original


@pytest.mark.parametrize("matches", [True, False])
def test_picker_checks_the_concurrent_winner(nightly_pick, monkeypatch, matches):
    def download(repo, output, now):
        shutil.copytree(nightly_pick.artifact, output)
        return nightly_pick.run

    rename = Path.rename
    winner = None

    def race(path, target):
        nonlocal winner
        if target == nightly_pick.handoff.parent:
            shutil.copytree(path, target)
            if not matches:
                nightly_pick.handoff.write_bytes(b"{}")
            winner = nightly_pick.handoff.read_bytes()
        return rename(path, target)

    monkeypatch.setattr(picker, "download_pool", download)
    monkeypatch.setattr(Path, "rename", race)
    code, status = nightly_pick.pick(download=True)
    assert code == (0 if matches else 1)
    assert status.startswith("NIGHTLY_PICK_READY" if matches else "NIGHTLY_PICK_HELD")
    assert winner is not None and nightly_pick.handoff.read_bytes() == winner


def test_shadow_checks_approved_names_and_notice(monkeypatch):
    seed = "shadow-test"
    names = nightly.notice.seeded_player_names(nightly.synthetic_identity(), seed)
    monkeypatch.setattr(shadow.RenderBundleV1, "verify", lambda self: True)
    bundle = {
        "identity": {"gameSerial": seed, "players": names},
        "localizations": {
            "video.notice.sentence": nightly.notice.notice_profile()[
                "localizations"
            ]["video.notice.sentence"]
        },
        "presentation": {
            "majlis": {"research_notice": True, "theme": "red"},
            "presentation": {
                "show_justification": False,
                "show_justification_text": False,
            },
        },
        "audioCues": [],
    }
    shadow.check_presentation(bundle)
    with pytest.raises(nightly.Rejected, match="generic_or_unapproved_player_names"):
        shadow.check_presentation(
            {
                **bundle,
                "identity": {
                    "gameSerial": seed,
                    "players": {**names, "north": "Player 01"},
                },
            }
        )
    bundle["presentation"]["majlis"]["research_notice"] = False
    with pytest.raises(picker.PlanError, match="INVALID_SHADOW_NOTICE"):
        shadow.check_presentation(bundle)


@pytest.mark.parametrize(("file", "key", "value", "error"), [
    ("loudness", "truePeakDbtp", -0.5, "governed audio loudness"),
    ("loudness", "method", None, "stale method"),
    ("mediaProbe", "audio", None, "MP4's first audio stream"),
    ("both", "index", 2, "MP4's first audio stream"),
    ("document", "audioFinishing", None, "audio finishing must pass"),
    ("audioFinishing", "status", "failed", "audio finishing must pass"),
    ("loudness", "truePeakDbtp", -2.1, "disagrees with the audio finishing receipt"),
])
@pytest.mark.usefixtures("first_audio_probe_standin")
def test_shadow_rejects_stale_missing_or_out_of_range_sound(
    tmp_path, file, key, value, error, audio_finishing_receipt, pool_binding,
):
    index = write_pool_shard(tmp_path, [1], audio_finishing_receipt, **pool_binding)
    row = index["candidates"][0]
    directory = tmp_path / row["id"]
    row["bundle"] = nightly.write_json(directory / "bundle.json", {})
    path = directory / "media.json"
    media = json.loads(path.read_bytes())
    if file == "both":
        media["mediaProbe"]["audio"][key] = value
        media["loudness"]["audioStream"][key] = value
    elif file == "document":
        media.pop(key)
    else:
        media[file][key] = value
    row["mediaPreflight"] = nightly.write_json(path, media)
    with pytest.raises(ValueError, match=error):
        shadow.verify_clip(directory, row, pool_binding["source"])


@pytest.mark.usefixtures("first_audio_probe_standin")
@pytest.mark.parametrize("changes", [{}, {"status": "failed"}, {"videoStreamPreserved": False}])
def test_nightly_renderer_binds_the_finisher_receipt(
    tmp_path, monkeypatch, audio_finishing_receipt, changes,
):
    video = tmp_path / "candidate.mp4"
    video.write_bytes(b"synthetic mp4 stand-in")
    digest = nightly.file_receipt(video)["sha256"]
    audio = audio_finishing_receipt(digest, video_size=video.stat().st_size, receipt_changes=changes)
    manifest = tmp_path / "manifest.json"
    nightly.write_json(manifest, {
        "audioFinishing": audio, "mediaProbe": {"audio": audio["loudness"]["audioStream"]},
        "qrValidation": {"passed": True}, "playbackEvidence": [],
    })
    bundle = SimpleNamespace(bundle_sha256="synthetic")
    renderer = SimpleNamespace(execute=lambda *_args, **_kwargs: SimpleNamespace(video=video, manifest=manifest))
    monkeypatch.setattr(nightly.notice, "_release_layout", lambda *_args: ({"videoSha256": digest}, []))
    def decode(command, **_kwargs):
        assert not changes
        input_path = Path(command[command.index("-i") + 1])
        assert input_path != video and input_path.read_bytes() == video.read_bytes()

    monkeypatch.setattr(nightly, "run_media_command", decode)
    if changes:
        with pytest.raises(nightly.EncodedLoudnessError, match="audio finishing must pass"):
            nightly.render_candidate(bundle, renderer, tmp_path, Path("ffmpeg"))
    else:
        _, _, media = nightly.render_candidate(bundle, renderer, tmp_path, Path("ffmpeg"))
        assert media["audioFinishing"] == audio


def test_shadow_slots_require_one_ordered_utc_day():
    slots = [{"slotUtc": f"2026-01-01T{hour:02}:00:00Z"} for hour in (9, 12, 15, 18)]
    assert shadow.checked_slots({"slots": slots}) == [
        entry["slotUtc"] for entry in slots
    ]
    with pytest.raises(picker.PlanError, match="INVALID_REFERENCE_SLOTS"):
        shadow.checked_slots({"slots": [slots[0], slots[0], *slots[2:]]})


def test_shadow_combination_proof_checks_prior_fallback_and_never_post(monkeypatch):
    from datetime import UTC, datetime

    def record(gate, route, post_id):
        return {
            "deal": route.binding["deal"],
            "mechanism": route.mechanism,
            "captionSha256": route.binding["captionSha256"],
            "postedAtUtc": route.binding["slotUtc"],
        }

    def check_history(known, used, latest, forbidden, binding, chronology):
        reasons = []
        if binding["opener"]["mechanism"] == latest[-1]["mechanism"]:
            reasons.append("CONSECUTIVE_MECHANISM")
        if any(row["deal"] == binding["deal"] for row in known):
            reasons.append("LIFETIME_DEAL_REPEAT")
        return reasons, 15

    monkeypatch.setattr(shadow, "simulated_post", record)
    gate = SimpleNamespace(
        variety_windows=lambda chronology: ([x[2] for x in chronology], []),
        check_history=check_history,
        check_score=lambda *args: [],
    )
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    past = {"deal": "past", "mechanism": "A"}
    live = ([past], set(), [past], [], [(stamp, stamp, past)], [])
    picks = [
        {"id": "first", "mechanism": "B", "captionSha256": "one"},
        {"id": "second", "mechanism": "C", "captionSha256": "two"},
    ]
    reserves = [{"id": "reserve", "mechanism": "C"}]
    candidates = {
        item["id"]: {
            "id": item["id"],
            "scoreInputs": {
                "mechanism": item["mechanism"],
                "scenarioFamily": item["id"],
                "visibleOpenerSha256": "opener",
                "dealHash": "deal",
                "exactStateId": "state",
            },
            "video": {"sha256": "media"},
            "scorecard": {"parts": {"S": 10, "D": 20}},
        }
        for item in picks + reserves
    }
    slots = ["2026-01-01T09:00:00Z", "2026-01-01T12:00:00Z"]
    combo, clips = shadow.combination_checks(
        gate, live, [], candidates, {"one", "two"}, slots, picks, reserves
    )
    branches = combo["allCandidateChecksByReachablePriorPostingCombination"]
    fallback = next(
        row
        for row in branches
        if row["priorSlotPostings"] == [{"slotUtc": slots[0], "clipId": "reserve"}]
    )
    assert fallback["candidates"]["second"]["captionCheck"] == "PASS"
    assert fallback["candidates"]["second"]["policyCCheck"] == "HOLD"
    assert clips["reserve"]["eligibleInSlotCombination"] == "PASS"
    with pytest.raises(picker.PlanError, match="SHADOW_CLIP_IN_CANONICAL_LEDGER"):
        shadow.combination_checks(
            gate,
            live,
            [{"artifactSha256": "media"}],
            candidates,
            {"one", "two"},
            slots,
            picks,
            reserves,
        )


def test_shadow_viewer_requires_complete_exact_receipt_at_ninety_percent():
    proof = {
        "status": "exact_complete",
        "coverageComplete": True,
        "scenarioSha256": "fixture",
        "sourceCommit": "source",
        "rulesSha256": "rules",
        "R": 0.90,
    }
    binding = dict(fixture_sha="fixture", source="source", rules_sha="rules")
    shadow.check_viewer(proof, **binding)
    with pytest.raises(picker.PlanError, match="SHADOW_VIEWER_PROOF_MISMATCH"):
        shadow.check_viewer({**proof, "R": 0.8999}, **binding)
    with pytest.raises(picker.PlanError, match="SHADOW_VIEWER_PROOF_MISMATCH"):
        shadow.check_viewer({**proof, "scenarioSha256": "another fixture"}, **binding)


def test_shadow_day_holds_with_unresolved_canonical_history():
    policy = {"clip": {"eligibleInSlotCombination": "PASS"}}
    assert shadow.day_qa_blockers({"unresolvedCanonicalRows": 0}, policy) == []
    assert shadow.day_qa_blockers({"unresolvedCanonicalRows": 1}, policy) == [
        "LEDGER_HISTORY_UNRESOLVED"
    ]


@pytest.mark.parametrize("interruption", [None, "subprocess", "entry"])
def test_failed_shard_retains_only_a_sealed_finisher_rejection(tmp_path, monkeypatch, sample, interruption):
    from baloot_platform.audit.models import content_hash
    from baloot_platform.video import encoded_audio_diagnostics, remotion_renderer

    tree = "b" * 40
    marker = "synthetic diagnostic detail"
    media_bytes = b"synthetic MP4 stand-in"
    renders = []
    diagnostic_timeouts = []

    def render_stub(_renderer, *, script, environment, cancel_event):
        work = Path(environment["BALOOTX_RENDER_OUTPUT"])
        work.mkdir()
        video = work / "render.mp4"
        video.write_bytes(media_bytes)
        renders.append(video)

    def unavailable_command(arguments, **options):
        diagnostic_timeouts.append(options["timeout"])
        if interruption == "subprocess":
            raise nightly.SearchBudgetExhausted
        raise subprocess.TimeoutExpired(arguments, options["timeout"], stderr=marker)

    def reject_finishing(video, bundle, *, repository_root, diagnose_encoded_audio):
        assert diagnose_encoded_audio is True and video == renders[-1] and video.is_file()

        def collect(snapshot, error):
            if interruption == "entry":
                raise nightly.SearchBudgetExhausted
            encoded_audio_diagnostics.record_encoded_audio_rejection(
                snapshot, error, ffmpeg=Path("ffmpeg"), ffprobe=Path("ffprobe"),
                bundle_sha256=bundle.bundle_sha256, total_frames=bundle.value["timeline"]["totalFrames"],
                fps=bundle.value["render"]["fps"], stage="initial_encode",
            )

        return media_validation.probe_encoded_loudness(
            video, ffmpeg=Path("ffmpeg"), ffprobe=Path("ffprobe"), on_rejection=collect,
        )

    def reject_measurement(_snapshot, **_options):
        error = media_validation.EncodedLoudnessError(
            "encoded_meter_decode_short", marker, meter_samples_192k=191_996,
        )
        error.meter_packets = 48, 48_000
        raise error

    monkeypatch.setattr(remotion_renderer.RemotionProfessionalRenderer, "_run_renderer", render_stub)
    monkeypatch.setattr(media_validation, "measure_encoded_loudness", reject_measurement)
    monkeypatch.setattr(remotion_renderer, "_qualified_layout_evidence", lambda *_a, **_k: None)
    monkeypatch.setattr(remotion_renderer, "finish_remotion_audio", reject_finishing)
    monkeypatch.setattr(encoded_audio_diagnostics, "run_media_command", unavailable_command)
    monkeypatch.setattr(nightly, "check_renderer_runtime", lambda _path: None)
    monkeypatch.setattr(nightly, "check_hook", lambda *_args: None)
    monkeypatch.setattr(nightly, "media_tool", lambda _root, name: Path(name))
    monkeypatch.setattr(nightly, "synthetic_prefixes", lambda *_args: [(sample.prefix, ())])
    monkeypatch.setattr(nightly.viewer, "prove_fixture", lambda *_args, **_kwargs: sample.receipt)
    monkeypatch.setattr(
        nightly.viewer, "DoubleDummySolver", lambda *_args: SimpleNamespace(
            solve=lambda *_args, **_kwargs: {
                "status": "exact",
                "rootActions": [{"action": key, "value": value} for key, value in sample.margins.items()],
            },
            close=lambda: None,
        ),
    )

    output = tmp_path / "shard"
    assert nightly.generate(
        output, run_id=1, source=sample.source, tree=tree, library=None, rounds=1, target=1,
    ) == 1
    raw = (output / "candidate-index.json").read_text(encoding="utf-8")
    index = json.loads(raw)
    assert index["reason"] == "no_qualified_candidates"
    assert index.get("stopReason") == ("time_budget" if interruption else None)
    assert index["sourceCommit"] == sample.source and index["sourceTree"] == tree
    assert index["qualified"] == [] and index["postingAuthorized"] is False
    assert len(renders) == 1 and not renders[0].exists()
    assert not list(output.rglob("*.mp4"))
    row, = index["candidates"]
    assert row["status"] == "rejected" and row["stage"] == "media_preflight"
    assert row["reasons"] == ["encoded_meter_decode_short"]
    assert "video" not in row and "mediaPreflight" not in row
    receipt = row["encodedAudioRejection"]
    bundle = json.loads((output / row["id"] / "bundle.json").read_bytes())
    assert receipt["bundleSha256"] == bundle["bundleSha256"]
    assert receipt["videoSha256"] == sha256(media_bytes).hexdigest()
    assert receipt["videoBytes"] == len(media_bytes)
    assert receipt["meterSamples192k"] == 191_996
    assert receipt["meterSamples48k"] == 47_999
    assert receipt["meterDeltaFromPacketDuration48k"] == -1
    assert receipt["evidenceSha256"] == content_hash({
        key: value for key, value in receipt.items() if key != "evidenceSha256"
    })
    for field in ("ffmpegVersion", "ffprobeVersion", "audioStream", "firstPackets",
                  "nativePcmSamples48k", "withoutEditList"):
        assert receipt[field] is None
    assert marker not in raw and str(renders[0]) not in raw
    assert bool(diagnostic_timeouts) is (interruption != "entry")
    assert all(0 < timeout <= 3 for timeout in diagnostic_timeouts)
    assert diagnostic_timeouts == sorted(diagnostic_timeouts, reverse=True)


def run_scored_search(
    monkeypatch,
    output,
    deals,
    binding,
    audio_finishing_receipt,
    *,
    target,
    shard=0,
    deadline=60,
    bundle_seconds=None,
    hook_seconds=None,
    render_seconds=None,
    alarm=False,
    audio_refusal=None,
    cutoff_crossing_candidate=None,
):
    output.mkdir(parents=True)
    clock = 0
    events = []
    planned = iter(enumerate(deals))
    pending = ["V_history_unavailable", "publication_qa_unverified"]
    alarm_at = None
    timer_calls = []
    handler = None
    scratch_files = []
    cross_cutoff_after_read = False

    def set_handler(_signal, new):
        nonlocal handler
        previous, handler = handler, new
        return previous

    def set_timer(_timer, seconds):
        nonlocal alarm_at
        timer_calls.append(seconds)
        alarm_at = clock + seconds if seconds else None

    def advance(seconds):
        nonlocal clock, alarm_at
        end = clock + seconds
        if alarm_at is not None and alarm_at <= end:
            clock, alarm_at = alarm_at, None
            handler(None, None)
        clock = end

    def monotonic():
        nonlocal cross_cutoff_after_read
        now = clock
        if cross_cutoff_after_read:
            cross_cutoff_after_read = False
            advance(
                deadline - deadline * nightly.PROVISIONAL_FILL_RESERVE_SHARE - now
            )
        return now

    def prefixes(*_):
        nonlocal cross_cutoff_after_read
        deal, positions = next(planned)
        for play, (mechanism, base, *options) in enumerate(positions):
            name = f"{deal}.{play}"
            if name == cutoff_crossing_candidate:
                # fill_order() reads prioritizing_score_supply() before iterating
                # prefixes, so the next monotonic() call is the dispatch-site read.
                cross_cutoff_after_read = True
            hints, seconds, refuses = options or ({mechanism}, 1, False)
            yield (
                {
                    "playActions": [{}] * play,
                    "name": name,
                    "mechanism": mechanism,
                    "base": base,
                    "seconds": seconds,
                    "refuses": refuses,
                },
                hints,
            )

    def winning_fixture(exact, prefix, *_):
        assert exact.round_state is prefix
        events.append(("round_proof", prefix["name"]))
        return {**prefix, "expected": {"selectedAction": "HA"}}, {}

    def viewer_proof(raw, **_):
        prefix = json.loads(raw)
        events.append(("viewer_proof", prefix["name"]))
        return {
            "status": "exact_complete",
            "rulesSha256": "synthetic",
            "scorerInputs": {},
        }

    def round_result(_, fixture):
        events.append(("replay", json.loads(fixture.read_bytes())["name"]))
        return {"roundScore": {"awardedPoints": [1, 0]}}

    def score(exact, *_):
        prefix = exact.round_state
        events.append(("score", prefix["name"]))
        advance(prefix["seconds"])
        return {
            "gateReasons": pending + (["G1_clarity"] if prefix["refuses"] else []),
            "parts": {"D": 25, "S": 20, "R": 10, "C": prefix["base"] - 55, "V": 15},
            "difficultyPrior": 50,
            "mechanismFrequency": 0,
            "exactStateId": prefix["name"],
            "postAllowed": False,
        }, {
            field: f"{shard}-{prefix['name']}"
            for field in (
                "exactStateId",
                "dealHash",
                "scenarioFamily",
                "visibleOpenerSha256",
            )
        }

    def bundle(*_, fixture, **_kwargs):
        name = json.loads(fixture.read_bytes())["name"]
        events.append(("bundle", name))
        advance((bundle_seconds or {}).get(name, 0))
        bundle_sha = sha256(name.encode()).hexdigest()
        return SimpleNamespace(
            value={"identity": {}, "case": name},
            to_dict=lambda: {"case": name, "bundleSha256": bundle_sha},
            bundle_sha256=bundle_sha,
        )

    def hook(bundle_file, bundle_sha, output):
        data = json.loads(bundle_file.read_bytes())
        assert data["bundleSha256"] == bundle_sha
        name = data["case"]
        events.append(("hook", name))
        advance((hook_seconds or {}).get(name, 0))
        nightly.write_json(
            output / "hook-layout-evidence.json", {"bundleSha256": bundle_sha}
        )

    def render(bundle, _renderer, scratch, _ffmpeg):
        name = bundle.value["case"]
        events.append(("render", name))
        video = scratch / "candidate.mp4"
        video.write_text(name)
        scratch_files.append(video)
        duration = (render_seconds or {}).get(name, 1)
        if name == audio_refusal:
            try:
                raise nightly.EncodedLoudnessError(
                    "encoded_meter_decode_short",
                    "synthetic meter refusal",
                    meter_samples_192k=191_996,
                )
            except nightly.EncodedLoudnessError:
                advance(duration)
                raise
        advance(duration)
        if clock >= deadline:
            nightly.stop_search()
        digest = nightly.notice._sha256(video)
        finishing = audio_finishing_receipt(
            digest,
            video_size=video.stat().st_size,
            bundle_sha256=bundle.bundle_sha256,
        )
        loudness = finishing["loudness"]
        return (
            video,
            [],
            {
                "status": "passed",
                "fullDecode": "passed",
                "videoSha256": digest,
                "bundleSha256": bundle.bundle_sha256,
                "audioFinishing": finishing,
                "mediaProbe": {"audio": loudness["audioStream"]},
                "loudness": loudness,
            },
        )

    engine = SimpleNamespace(
        rules=SimpleNamespace(sha256="synthetic"),
        legal_actions=lambda _: ("HA", "HK"),
    )
    monkeypatch.setattr(nightly, "synthetic_prefixes", prefixes)
    monkeypatch.setattr(nightly, "time", SimpleNamespace(monotonic=monotonic))
    monkeypatch.setattr(
        nightly,
        "signal",
        SimpleNamespace(
            setitimer=set_timer,
            signal=set_handler,
            SIGALRM=1,
            ITIMER_REAL=0,
        )
        if alarm
        else SimpleNamespace(),
    )
    monkeypatch.setattr(
        nightly,
        "ExactStateNormalizerV1",
        lambda _: SimpleNamespace(
            normalize=lambda prefix: SimpleNamespace(
                exact_state_id=prefix["name"],
                round_state=prefix,
            )
        ),
    )
    monkeypatch.setattr(nightly, "winning_fixture", winning_fixture)
    monkeypatch.setattr(
        nightly,
        "variety_inputs",
        lambda exact, *_: {"mechanism": exact.round_state["mechanism"]},
    )
    monkeypatch.setattr(nightly.viewer, "prove_fixture", viewer_proof)
    monkeypatch.setattr(nightly, "candidate_score", score)
    monkeypatch.setattr(nightly.notice, "engine_round_result", round_result)
    monkeypatch.setattr(nightly.notice, "build_notice_bundle", bundle)
    monkeypatch.setattr(nightly.notice, "validate_notice_bundle", lambda *_, **__: None)
    monkeypatch.setattr(nightly, "check_names", lambda *_: None)
    monkeypatch.setattr(nightly, "check_hook", hook)
    monkeypatch.setattr(nightly, "render_candidate", render)
    index = {
        "runId": binding["run_id"],
        "shard": shard,
        "roundBudget": len(deals),
        "sourceCommit": binding["source"],
        "sourceTree": binding["tree"],
        "postingAuthorized": False,
        "qualified": [],
        "candidates": [],
        "target": target,
    }
    index_path = output / "candidate-index.json"
    try:
        with nightly.search_deadline(deadline) as cutoff:
            nightly.search(
                index_path.parent,
                index,
                cutoff,
                index_path,
                None,
                engine,
                None,
                {},
                None,
                None,
                None,
            )
    except nightly.SearchBudgetExhausted:
        index["stopReason"] = "time_budget"
    index["status"] = "passed" if index["qualified"] else "failed"
    nightly.write_json(index_path, index)
    if alarm:
        assert timer_calls == [deadline, 0]
    assert all(not path.exists() for path in scratch_files)
    return index, events


def test_score_crossing_fill_cutoff_harvests_cached_fallback_first(
    tmp_path,
    monkeypatch,
    pool_binding,
    audio_finishing_receipt,
):
    lead, capture = "LEAD", "FOLLOW_SUIT_CAPTURE"
    deals = [[(lead, 59)], [(capture, 60, {capture}, 20, False)]] + [[(lead, 59)]] * 3
    index, events = run_scored_search(
        monkeypatch,
        tmp_path / "shard",
        deals,
        pool_binding,
        audio_finishing_receipt,
        target=5,
        deadline=30,
        render_seconds={"1.0": 30},
        alarm=True,
    )
    first, second = index["candidates"]
    assert index["qualified"] == [first["id"]]
    assert index["stopReason"] == "time_budget"
    assert second["reasons"] == ["time_budget"]
    assert events.index(("score", "1.0")) < events.index(("render", "0.0"))
    assert events.index(("render", "0.0")) < events.index(("bundle", "1.0"))
    for stage in ("round_proof", "viewer_proof", "replay", "score"):
        assert events.count((stage, "0.0")) == events.count((stage, "1.0")) == 1


def test_dispatch_crossing_fill_cutoff_keeps_the_priority_cutoff(
    tmp_path, monkeypatch, pool_binding, audio_finishing_receipt
):
    lead, capture = "LEAD", "FOLLOW_SUIT_CAPTURE"
    # At deadline=30 and target=5, fill_start() is 30 * (1 - 0.72) = 8.4.
    # Deal 0 finishes at t=7 (< 8.4), and Deal 1 scores in 0s so it can only
    # defer if the dispatch-time crossing enforces priority_cutoff.
    deals = [
        [(lead, 59, {lead}, 7, False)],
        [(capture, 60, {capture}, 0, False)],
    ] + [[]] * 3
    index, events = run_scored_search(
        monkeypatch,
        tmp_path / "shard",
        deals,
        pool_binding,
        audio_finishing_receipt,
        target=5,
        deadline=30,
        cutoff_crossing_candidate="1.0",
        render_seconds={"1.0": 30},
    )
    first, preferred = index["candidates"]
    assert index["qualified"] == [first["id"]]
    assert preferred["reasons"] == ["time_budget"]
    assert events.index(("score", "1.0")) < events.index(("render", "0.0"))
    assert events.index(("render", "0.0")) < events.index(("bundle", "1.0"))


def test_backfill_reaching_target_skips_provisional_extra_clip(
    tmp_path, monkeypatch, pool_binding, audio_finishing_receipt
):
    lead, capture = "LEAD", "FOLLOW_SUIT_CAPTURE"
    deals = (
        [[(lead, 59)]] * 3
        + [[(lead, 59, {lead}, 34, False)]]
        + [[(capture, 59)], [(capture, 60)]]
    )
    index, events = run_scored_search(
        monkeypatch,
        tmp_path / "shard",
        deals,
        pool_binding,
        audio_finishing_receipt,
        target=4,
        deadline=45,
    )
    expected = ["0.0", "1.0", "2.0", "3.0", "5.0"]
    assert [name for stage, name in events if stage == "render"] == expected
    assert [
        row["exactStateId"] for row in index["candidates"] if row["id"] in index["qualified"]
    ] == expected


@pytest.mark.parametrize(
    ("slow_stage", "next_stage"), [("bundle", "hook"), ("hook", "render")]
)
def test_between_preflight_stages_cutoff_resumes_from_completed_evidence(
    tmp_path,
    monkeypatch,
    pool_binding,
    audio_finishing_receipt,
    slow_stage,
    next_stage,
):
    lead, capture = "LEAD", "FOLLOW_SUIT_CAPTURE"
    deals = [[(lead, 59)], [(capture, 60)]] + [[(lead, 59)]] * 3
    output = tmp_path / "shard"
    index, events = run_scored_search(
        monkeypatch,
        output,
        deals,
        pool_binding,
        audio_finishing_receipt,
        target=5,
        deadline=30,
        alarm=True,
        **{f"{slow_stage}_seconds": {"1.0": 19}},
    )
    first, preferred, *_ = index["candidates"]
    assert index["qualified"][:2] == [first["id"], preferred["id"]]
    assert events.index((slow_stage, "1.0")) < events.index(("render", "0.0"))
    assert events.index(("render", "0.0")) < events.index((next_stage, "1.0"))
    for stage in (
        "round_proof",
        "viewer_proof",
        "replay",
        "score",
        "bundle",
        "hook",
        "render",
    ):
        assert events.count((stage, "0.0")) == events.count((stage, "1.0")) == 1
    directory = output / preferred["id"]
    bundle = json.loads((directory / "bundle.json").read_bytes())
    hook = json.loads((directory / "hook" / "hook-layout-evidence.json").read_bytes())
    media = json.loads((directory / "media.json").read_bytes())
    assert bundle["bundleSha256"] == hook["bundleSha256"] == media["bundleSha256"]
    assert (directory / "candidate.mp4").read_text() == "1.0"


@pytest.mark.parametrize("refusal", [False, True])
def test_running_priority_render_finishes_after_soft_cutoff(
    tmp_path,
    monkeypatch,
    pool_binding,
    audio_finishing_receipt,
    refusal,
):
    lead, capture = "LEAD", "FOLLOW_SUIT_CAPTURE"
    deals = [[(lead, 59)], [(capture, 60)]] + [[(lead, 59)]] * 3
    output = tmp_path / "shard"
    index, events = run_scored_search(
        monkeypatch,
        output,
        deals,
        pool_binding,
        audio_finishing_receipt,
        target=5,
        deadline=30,
        render_seconds={"1.0": 19, "4.0": 30},
        alarm=True,
        audio_refusal="1.0" if refusal else None,
    )
    first, preferred, next_fill, last_fill, global_timeout = index["candidates"]
    expected = (
        [first, next_fill, last_fill]
        if refusal
        else [preferred, first, next_fill, last_fill]
    )
    assert index["qualified"] == [row["id"] for row in expected]
    assert index["stopReason"] == "time_budget"
    assert global_timeout["reasons"] == ["time_budget"]
    directory = output / preferred["id"]
    bundle = json.loads((directory / "bundle.json").read_bytes())
    assert preferred["stage"] == "media_preflight"
    if refusal:
        assert preferred["status"] == "rejected"
        assert preferred["reasons"] == ["encoded_meter_decode_short"]
        receipt = preferred["encodedAudioRejection"]
        assert receipt["bundleSha256"] == bundle["bundleSha256"]
        assert receipt["meterSamples192k"] == 191_996
        assert not (directory / "candidate.mp4").exists()
    else:
        assert preferred["status"] == "passed"
        assert "encodedAudioRejection" not in preferred
        assert (directory / "candidate.mp4").read_text() == "1.0"
    assert index["mechanismCounts"]["rejected"] == (
        {capture: 1, lead: 1} if refusal else {lead: 1}
    )
    assert [name for stage, name in events if stage == "render"] == [
        "1.0",
        "0.0",
        "2.0",
        "3.0",
        "4.0",
    ]
    for stage in ("round_proof", "viewer_proof", "replay", "score"):
        assert events.count((stage, "0.0")) == events.count((stage, "1.0")) == 1


def test_cached_preferred_clip_can_fill_the_extra_slot_after_backfill(
    tmp_path,
    monkeypatch,
    pool_binding,
    audio_finishing_receipt,
):
    lead, capture, underplay = "LEAD", "FOLLOW_SUIT_CAPTURE", "FOLLOW_SUIT_UNDERPLAY"
    deals = [[(capture, 60)]] + [[(lead, 59)]] * 3 + [[(underplay, 60)]]
    index, events = run_scored_search(
        monkeypatch,
        tmp_path / "shard",
        deals,
        pool_binding,
        audio_finishing_receipt,
        target=4,
        deadline=30,
        alarm=True,
        hook_seconds={"4.0": 13},
    )
    assert len(index["qualified"]) == 5
    assert events.index(("hook", "4.0")) < events.index(("render", "3.0"))
    assert events.index(("render", "3.0")) < events.index(("render", "4.0"))
    for stage in (
        "round_proof",
        "viewer_proof",
        "replay",
        "score",
        "bundle",
        "hook",
        "render",
    ):
        assert events.count((stage, "4.0")) == 1


def test_score_priority_composes_with_complementary_cache(
    tmp_path,
    monkeypatch,
    pool_binding,
    audio_finishing_receipt,
):
    lead, capture, underplay = "LEAD", "FOLLOW_SUIT_CAPTURE", "FOLLOW_SUIT_UNDERPLAY"
    discard = nightly.COMPLEMENTARY_MECHANISM
    deals = [
        [(underplay, 59, {underplay, discard}, 1, False), (discard, 59), (capture, 60)],
        [(discard, 60, {discard}, 1, True)],
        [(lead, 60)],
        [],
        [],
        [],
        [],
        [],
    ]
    index, events = run_scored_search(
        monkeypatch,
        tmp_path / "shard",
        deals,
        pool_binding,
        audio_finishing_receipt,
        target=2,
        shard=nightly.COMPLEMENTARY_SHARD,
    )
    for stage in ("bundle", "hook", "render"):
        assert [name for step, name in events if step == stage] == ["0.2", "2.0"]
    for stage in ("round_proof", "viewer_proof", "replay", "score"):
        assert sorted(name for step, name in events if step == stage) == [
            "0.0",
            "0.1",
            "0.2",
            "1.0",
            "2.0",
        ]
    counts = index["mechanismCounts"]
    assert counts["proved"] == {underplay: 1, discard: 2, capture: 1, lead: 1}
    assert counts["rejected"] == {discard: 1}
    assert counts["qualified"] == {capture: 1, lead: 1}
    assert counts["qualifiedWithoutVariety"] == {capture: 1, lead: 1}
    rows = {row["exactStateId"]: row for row in index["candidates"]}
    assert rows["1.0"]["reasons"] == ["G1_clarity"]
    assert all(rows[name]["status"] == "deferred" for name in ("0.0", "0.1"))
    assert len({rows[name]["seed"] for name in ("0.0", "0.1", "0.2")}) == 1


def test_score_priority_backfills_early_enough_for_the_existing_seal(
    tmp_path,
    monkeypatch,
    pool_binding,
    audio_finishing_receipt,
    first_audio_probe_standin,
):
    lead, capture, underplay = "LEAD", "FOLLOW_SUIT_CAPTURE", "FOLLOW_SUIT_UNDERPLAY"
    shards = tmp_path / "shards"
    for shard, mechanisms in enumerate(
        [
            [lead, lead, capture, underplay],
            [lead, lead, capture, underplay],
            [lead, lead, capture],
            [lead, lead, underplay],
        ]
    ):
        deals = [[(mechanism, 59)] for mechanism in mechanisms] + [[]]
        # The first scored clip is deferred, and the second score reaches the
        # start of the fill window. There is time to render all the saved clips.
        if shard == 0:
            deals[1] = [(lead, 59, {lead}, 11, False)]
        index, events = run_scored_search(
            monkeypatch,
            shards / str(shard),
            deals,
            pool_binding,
            audio_finishing_receipt,
            target=len(mechanisms),
            shard=shard,
            deadline=19,
        )
        assert len(index["qualified"]) == len(mechanisms)
        assert not index["mechanismCounts"]["qualifiedWithoutVariety"]
        for stage in ("round_proof", "viewer_proof", "replay", "score", "render"):
            assert sorted(name for step, name in events if step == stage) == [
                f"{deal}.0" for deal in range(len(mechanisms))
            ]
        if len(mechanisms) == 4:
            assert events.index(("score", "1.0")) < events.index(("render", "0.0"))
        if shard == 0:
            assert events.index(("render", "1.0")) < events.index(("score", "2.0"))
    pool = tmp_path / "pool"
    nightly.seal_pool(shards, pool, **pool_binding)
    sealed, _ = picker.verified_pool(pool)
    assert len(sealed["qualified"]) == 14
    assert {row["scoreInputs"]["mechanism"] for row in sealed["candidates"]} == {
        lead,
        capture,
        underplay,
    }
    assert (
        sum(row["scoreInputs"]["mechanism"] != lead for row in sealed["candidates"])
        == 6
    )
    assert sealed["status"] == "NEVER_POST" and sealed["postingAuthorized"] is False


@pytest.mark.parametrize("mode", ["extra", "deadline", "enough", "one_round"])
def test_score_priority_uses_only_the_remaining_round_time_and_video_budget(
    tmp_path,
    monkeypatch,
    pool_binding,
    audio_finishing_receipt,
    mode,
):
    lead, capture, discard, underplay = (
        "LEAD",
        "FOLLOW_SUIT_CAPTURE",
        "VOID_OFF_SUIT_DISCARD",
        "FOLLOW_SUIT_UNDERPLAY",
    )
    target, deadline = 5, 50
    deals = [[(lead, 60, {lead}, 36, False)]] + [[(lead, 60)]] * 4
    if mode == "enough":
        deals[:4] = [
            [(lead, 60, {lead}, 10, False)],
            [(capture, 60)],
            [(discard, 60)],
            [(underplay, 60)],
        ]
    if mode == "one_round":
        target, deals = 1, [[(lead, 59)]]
    else:
        # This provisional passes its synthetic gates but cannot take the extra
        # slot. Its score reaches the deadline in the deadline case.
        deals += [
            [(lead, 60)],
            [(capture, 59, {capture}, 1 if mode != "deadline" else 5, False)],
            [(capture, 60)],
            [(discard, 60)],
            [(capture, 60)],
        ]
    output = tmp_path / "shard"
    index, events = run_scored_search(
        monkeypatch,
        output,
        deals,
        pool_binding,
        audio_finishing_receipt,
        target=target,
        deadline=deadline,
    )
    expected = [f"{i}.0" for i in range(target)] + (["7.0"] if mode == "extra" else [])
    if mode == "enough":
        expected = ["1.0", "2.0", "3.0", "0.0", "4.0"]
    assert [name for stage, name in events if stage == "render"] == expected
    assert (
        len(index["qualified"])
        == len(list(output.glob("*/candidate.mp4")))
        == len(expected)
    )
    expected_scored = {
        "extra": [f"{i}.0" for i in (0, 1, 2, 3, 4, 6, 7)],
        "deadline": [f"{i}.0" for i in (0, 1, 2, 3, 4, 6)],
        "enough": [f"{i}.0" for i in range(5)],
        "one_round": ["0.0"],
    }
    assert [name for stage, name in events if stage == "score"] == expected_scored[mode]
    assert index.get("stopReason") == ("time_budget" if mode == "deadline" else None)


def test_search_holds_provisional_leads_so_late_score_qualified_nonlead_renders_in_budget(
    tmp_path, monkeypatch, pool_binding, audio_finishing_receipt
):
    lead, capture, discard, underplay = (
        "LEAD",
        "FOLLOW_SUIT_CAPTURE",
        "VOID_OFF_SUIT_DISCARD",
        "FOLLOW_SUIT_UNDERPLAY",
    )
    deals = [
        [(lead, 63.0)],
        [(discard, 46.0)],
        [(lead, 55.0)],
        [(capture, 47.0)],
        [(lead, 64.0)],
        [(capture, 62.7)],
        [(discard, 62.3)],
        [(underplay, 61.5)],
    ]
    render_seconds = {f"{i}.0": 18 for i in range(len(deals))}
    index, events = run_scored_search(
        monkeypatch,
        tmp_path / "shard",
        deals,
        pool_binding,
        audio_finishing_receipt,
        target=5,
        deadline=100,
        render_seconds=render_seconds,
        alarm=True,
    )
    rows = {row["id"]: row for row in index["candidates"]}
    admitted = [rows[key] for key in index["qualified"]]
    assert index.get("stopReason") is None
    assert len(admitted) == 5
    # All three late score-qualified non-LEAD clips render before provisional fill.
    rendered = [name for stage, name in events if stage == "render"]
    assert rendered[:3] == ["5.0", "6.0", "7.0"]
    assert rendered[3] == "4.0"
    assert sum(
        nightly.supplies_score_qualified_nonlead(
            row["scoreInputs"]["mechanism"], row["scorecard"]
        )
        for row in admitted
    ) == 3
    assert {
        row["scoreInputs"]["mechanism"]
        for row in admitted
        if row["scoreInputs"]["mechanism"] != lead
    } == {capture, discard, underplay}
    assert sum(row["scoreInputs"]["mechanism"] == lead for row in admitted) == 1


def test_provisional_backfill_prefers_missing_nonlead_mechanisms_and_higher_base_over_fifo_leads(
    tmp_path, monkeypatch, pool_binding, audio_finishing_receipt
):
    lead, capture, discard, underplay, ruff = (
        "LEAD",
        "FOLLOW_SUIT_CAPTURE",
        "VOID_OFF_SUIT_DISCARD",
        "FOLLOW_SUIT_UNDERPLAY",
        "TRUMP_RUFF",
    )
    deals = [
        [(lead, 48.0)],
        [(capture, 50.2), (underplay, 54.6)],
        [(lead, 64.0)],
        [(ruff, 52.5)],
        [(discard, 47.0)],
    ]
    index, events = run_scored_search(
        monkeypatch,
        tmp_path / "shard",
        deals,
        pool_binding,
        audio_finishing_receipt,
        target=4,
        deadline=60,
    )
    rendered = [name for stage, name in events if stage == "render"]
    # Unseen non-LEAD mechanisms fill in descending base order, followed by the
    # highest base-score LEAD anchor rather than the earlier FIFO LEAD or lower-base capture.
    assert rendered == ["1.1", "3.0", "4.0", "2.0"]
    assert len(index["qualified"]) == 4
    for stage in ("round_proof", "viewer_proof", "replay", "score"):
        assert events.count((stage, "1.1")) == 1
        assert events.count((stage, "2.0")) == 1


def test_shard_complementary_priorities_and_lead_skip_expand_nonlead_mechanism_spread(
    tmp_path, monkeypatch, pool_binding, audio_finishing_receipt
):
    lead, capture, discard, underplay, ruff = (
        "LEAD",
        "FOLLOW_SUIT_CAPTURE",
        "VOID_OFF_SUIT_DISCARD",
        "FOLLOW_SUIT_UNDERPLAY",
        "TRUMP_RUFF",
    )
    assert nightly.COMPLEMENTARY_MECHANISMS == {
        1: discard,
        2: ruff,
        3: underplay,
    }
    # Shard 2 prioritizes TRUMP_RUFF in its complementary window before falling back to LEAD.
    ruff_deals = [
        [(lead, 64.0), (ruff, 61.0)],
        [(capture, 62.0)],
        [(discard, 61.0)],
        [(underplay, 60.5)],
    ]
    shard2, events2 = run_scored_search(
        monkeypatch,
        tmp_path / "shard-2",
        ruff_deals,
        pool_binding,
        audio_finishing_receipt,
        target=3,
        shard=2,
        deadline=60,
    )
    assert [name for stage, name in events2 if stage == "render"][0] == "0.1"
    assert ("round_proof", "0.0") not in events2
    assert shard2["mechanismCounts"]["qualifiedWithoutVariety"][ruff] == 1

    # Once a shard has buffered target provisional deals including a V=0-capable LEAD anchor,
    # subsequent LEAD-only deals are skipped during non-LEAD score discovery.
    skip_deals = [
        [(lead, 64.0)],
        [(lead, 55.0)],
        [(lead, 54.0)],
        [(lead, 53.0)],
        [(lead, 52.0)],
        [(lead, 65.0)],
        [(capture, 62.0)],
        [(discard, 61.5)],
        [(underplay, 60.5)],
    ]
    shard0, events0 = run_scored_search(
        monkeypatch,
        tmp_path / "shard-0",
        skip_deals,
        pool_binding,
        audio_finishing_receipt,
        target=5,
        shard=0,
        deadline=100,
    )
    assert ("round_proof", "5.0") not in events0
    assert ("score", "5.0") not in events0
    assert [name for stage, name in events0 if stage == "render"][:3] == [
        "6.0",
        "7.0",
        "8.0",
    ]
    assert shard0["mechanismCounts"]["qualifiedWithoutVariety"] == {
        capture: 1,
        discard: 1,
        underplay: 1,
        lead: 1,
    }


def test_four_shard_pool_yields_score_qualified_nonlead_spread_and_preserves_seal_gates(
    tmp_path,
    monkeypatch,
    pool_binding,
    audio_finishing_receipt,
    first_audio_probe_standin,
    capsys,
):
    lead, capture, discard, underplay, ruff = (
        "LEAD",
        "FOLLOW_SUIT_CAPTURE",
        "VOID_OFF_SUIT_DISCARD",
        "FOLLOW_SUIT_UNDERPLAY",
        "TRUMP_RUFF",
    )
    shards = tmp_path / "shards"
    shard_deals = {
        0: [
            [(lead, 64.0)],
            [(discard, 46.0)],
            [(lead, 56.0)],
            [(capture, 47.0)],
            [(lead, 63.0)],
            # Gate-failing non-LEAD must stay rejected fail-closed.
            [(capture, 66.0, {capture}, 1, True)],
            [(capture, 62.7)],
            [(discard, 61.5)],
        ],
        1: [
            [(lead, 63.5)],
            [(capture, 50.2), (underplay, 54.6)],
            [(lead, 58.0)],
            [(discard, 62.7)],
            [(lead, 57.0)],
            [(discard, 62.3)],
        ],
        2: [
            [(lead, 63.8)],
            [(lead, 48.3)],
            [(discard, 48.0)],
            [(lead, 62.0), (ruff, 61.2)],
            [(capture, 66.0)],
            [(ruff, 52.3)],
        ],
        3: [
            [(lead, 64.7)],
            [(lead, 55.7)],
            [(lead, 54.0)],
            [(underplay, 61.8)],
            [(capture, 60.3)],
            [(discard, 62.3)],
        ],
    }
    for shard, deals in shard_deals.items():
        render_seconds = {
            f"{deal}.{play}": 14
            for deal, positions in enumerate(deals)
            for play in range(len(positions))
        }
        index, _ = run_scored_search(
            monkeypatch,
            shards / f"shard-{shard}",
            deals,
            pool_binding,
            audio_finishing_receipt,
            target=5,
            shard=shard,
            deadline=100,
            render_seconds=render_seconds,
            alarm=True,
        )
        assert index["status"] == "passed"
    pool = tmp_path / "pool"
    nightly.seal_pool(shards, pool, **pool_binding)
    log = capsys.readouterr().out
    sealed, _ = picker.verified_pool(pool)
    assert sealed["status"] == "NEVER_POST" and sealed["postingAuthorized"] is False
    assert len(sealed["qualified"]) >= nightly.MINIMUM_POOL_SIZE
    score_qualified_nonlead = [
        row
        for row in sealed["candidates"]
        if nightly.supplies_score_qualified_nonlead(
            row["scoreInputs"]["mechanism"], row["scorecard"]
        )
    ]
    nonlead_mechanisms = {
        row["scoreInputs"]["mechanism"]
        for row in sealed["candidates"]
        if row["scoreInputs"]["mechanism"] != lead
    }
    assert len(score_qualified_nonlead) >= 6
    assert len(nonlead_mechanisms) >= 3
    assert sum(row["scoreInputs"]["mechanism"] == lead for row in sealed["candidates"]) <= 6
    assert f"score_qualified_nonlead={len(score_qualified_nonlead)}" in log
    assert f"nonlead_mechanisms={len(nonlead_mechanisms)}" in log

    # Verify the sealed pool clears Policy C for 2 days + 2 distinct reserves even at V=0.
    captions = [f"synthetic-caption-{i}" for i in range(picker.PICKS)]
    gate = SimpleNamespace(
        CONFIRMED="CONFIRMED",
        variety_windows=lambda chronology: ([entry[2] for entry in chronology], ()),
        check_history=lambda _known, _captions, latest, _forbidden, binding, _chronology: (
            ["CONSECUTIVE_MECHANISM"]
            if binding["opener"]["mechanism"] == latest[-1]["mechanism"]
            else [],
            0,
        ),
        check_score=lambda base, *_: ["SCORE_BELOW_60"] if base < 60 else [],
    )
    picker_rows = [
        {
            **row,
            "scoreInputs": {
                **row["scoreInputs"],
                "contract": row.get("contract", "sun"),
                "trickBand": "16-23",
            },
        }
        for row in sealed["candidates"]
    ]
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    for previous in nightly.PublicPlayMechanism:
        live = ([], set(), [], [], [(stamp, stamp, {"mechanism": previous.value})], [])
        days, reserves = picker.select(gate, picker_rows, captions, live)
        assert [len(day) for day in days] == [4, 4]
        assert len(reserves) >= 2 and len({row["mechanism"] for row in reserves}) >= 2


@pytest.mark.parametrize(
    "extra",
    [
        None,
        "LEAD",
        "FOLLOW_SUIT_CAPTURE",
        "FOLLOW_SUIT_UNDERPLAY",
        "VOID_OFF_SUIT_DISCARD",
    ],
)
def test_greedy_picker_replays_score_scarcity_across_tie_orders(extra):
    from itertools import permutations

    lead, capture, underplay, discard = (
        "LEAD",
        "FOLLOW_SUIT_CAPTURE",
        "FOLLOW_SUIT_UNDERPLAY",
        "VOID_OFF_SUIT_DISCARD",
    )
    eligible = {lead: 5, capture: 3, underplay: 1, discard: 0}
    if extra is not None:
        eligible[extra] += 1
    score_refused = {lead: 3, capture: 1, underplay: 3, discard: 1}
    captions = [f"synthetic-caption-{i}" for i in range(8)]
    gate = SimpleNamespace(
        CONFIRMED="CONFIRMED",
        variety_windows=lambda chronology: ([entry[2] for entry in chronology], ()),
        check_history=lambda _known, _captions, latest, _forbidden, binding, _chronology: (
            ["CONSECUTIVE_MECHANISM"]
            if binding["opener"]["mechanism"] == latest[-1]["mechanism"]
            else [],
            0,
        ),
        check_score=lambda base, *_: ["SCORE_BELOW_60"] if base < 60 else [],
    )
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    for tie_order in permutations(eligible):
        rows = []
        for mechanism in tie_order:
            for rank in range(eligible[mechanism] + score_refused[mechanism]):
                key = str(len(rows)).zfill(2)
                rows.append(
                    {
                        "id": key,
                        "video": {"sha256": key},
                        "scoreInputs": {
                            "mechanism": mechanism,
                            "scenarioFamily": key,
                            "visibleOpenerSha256": key,
                            "dealHash": f"deal-{key}",
                            "exactStateId": key,
                            "contract": "sun",
                            "trickBand": "0-7",
                        },
                        "scorecard": {
                            "parts": {
                                "D": 25,
                                "S": 20,
                                "R": 10,
                                "C": 5 if rank < eligible[mechanism] else 4,
                                "V": 15,
                            },
                            "difficultyPrior": 50,
                            "mechanismFrequency": 0,
                            "exactStateId": key,
                        },
                    }
                )
        for previous in nightly.PublicPlayMechanism:
            past = {"mechanism": previous.value}
            live = ([], set(), [], [], [(stamp, stamp, past)], [])
            if extra in (None, lead):
                with pytest.raises(
                    picker.PlanError, match="^INSUFFICIENT_DISTINCT_FALLBACKS$"
                ) as error:
                    picker.select(gate, rows, captions, live)
                counts = error.value.details["selection_counts"]
                assert counts["historyRejected"] == 0
                assert counts["scoreRejectedMechanisms"] == score_refused
                assert counts["eligibleMechanisms"] == {
                    mechanism: count for mechanism, count in eligible.items() if count
                }
            else:
                days, reserves = picker.select(gate, rows, captions, live)
                assert [len(day) for day in days] == [4, 4]
                assert len(reserves) == len({row["mechanism"] for row in reserves}) == 2
                picks = [row["mechanism"] for day in days for row in day]
                assert all(
                    left != right
                    for left, right in zip([previous.value] + picks, picks)
                )


def _policy_c_shadow_gate():
    def check_history(known, used, latest, _forbidden, binding, _chronology):
        reasons = []
        if binding["captionSha256"] in used:
            reasons.append("RECENT_CAPTION_REPEAT")
        for row in known:
            if (
                row.get("deal") == binding["deal"]
                or row.get("exactStateId") == binding["exactStateId"]
                or row.get("dealHash") == binding["dealHash"]
                or row.get("artifactSha256") == binding["mediaSha256"]
                or row.get("visibleOpenerSha256") == binding["visibleOpenerSha256"]
            ):
                reasons.append("LIFETIME_REPEAT")
                break
        mech = binding["opener"]["mechanism"]
        fam = binding["opener"]["family"]
        if latest and latest[-1].get("scenarioFamily") == fam:
            reasons.append("CONSECUTIVE_FAMILY")
        if latest and latest[-1]["mechanism"] == mech:
            reasons.append("CONSECUTIVE_MECHANISM")
            return reasons, 0.0
        if any(row.get("scenarioFamily") == fam for row in latest[-14:]):
            return reasons, 0.0
        cell = (binding["contract"], binding["trickBand"])
        if len(latest) >= 3 and all(
            (row.get("contract"), row.get("trickBand")) == cell for row in latest[-3:]
        ):
            return reasons, 0.0
        if len(latest) >= 2 and latest[-2]["mechanism"] == mech:
            return reasons, 7.5
        return reasons, 15.0

    return SimpleNamespace(
        CONFIRMED="CONFIRMED",
        variety_windows=lambda chronology: ([entry[2] for entry in chronology], ()),
        check_history=check_history,
        check_score=lambda base, variety, d, s: (
            ["SLOT_SCORE_BELOW_60"] if base + variety < 60 else []
        ),
    )


def _policy_c_candidate(
    index,
    mechanism,
    base,
    *,
    surprise=15.0,
    contract=None,
    trick_band=None,
):
    cid = f"cand-{index:02d}"
    return {
        "id": cid,
        "video": {"sha256": f"media-{index:02d}"},
        "scoreInputs": {
            "mechanism": mechanism,
            "scenarioFamily": f"fam-{index:02d}",
            "visibleOpenerSha256": f"open-{index:02d}",
            "dealHash": f"deal-{index:02d}",
            "exactStateId": f"state-{index:02d}",
            "contract": contract or ("sun" if index % 2 == 0 else "hokum"),
            "trickBand": trick_band or ("0-7" if index % 2 == 0 else "8-15"),
        },
        "scorecard": {
            "parts": {
                "D": 25.0,
                "S": surprise,
                "R": base - 25.0 - surprise,
                "V": 15.0,
            },
            "difficultyPrior": 50,
            "mechanismFrequency": 0,
            "exactStateId": f"state-{index:02d}",
        },
    }


def _advance_shadow_live(gate, live, candidates, day_picks, day_slots):
    known, used, _, forbidden, chronology, unresolved = live
    simulated = []
    extra_chronology = []
    for offset, (pick, slot) in enumerate(zip(day_picks, day_slots, strict=True)):
        binding = {
            **picker.candidate_binding(candidates[pick["id"]], pick["captionSha256"]),
            "account": "shadow",
            "slotUtc": slot,
        }
        route = SimpleNamespace(binding=binding, mechanism=pick["mechanism"])
        post = shadow.simulated_post(gate, route, str(8 * 10**18 + offset))
        stamp = datetime.fromisoformat(slot)
        simulated.append(post)
        extra_chronology.append((stamp, stamp, post))
    next_known = [*known, *simulated]
    next_used = set(used) | {post["captionSha256"] for post in simulated}
    next_chronology = [*chronology, *extra_chronology]
    next_latest, _ = gate.variety_windows(next_chronology)
    return next_known, next_used, next_latest, forbidden, next_chronology, unresolved


def test_picker_projected_policy_c_avoids_same_day_variety_decay_and_passes_shadow_day():
    gate = _policy_c_shadow_gate()
    t0 = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    t1 = datetime(2026, 12, 6, 15, 0, tzinfo=UTC)
    past = [
        {
            "id": "p0",
            "deal": "past-0",
            "exactStateId": "ps0",
            "dealHash": "pd0",
            "artifactSha256": "pm0",
            "visibleOpenerSha256": "po0",
            "mechanism": "FOLLOW_SUIT_CAPTURE",
            "scenarioFamily": "pf0",
            "contract": "sun",
            "trickBand": "0-7",
        },
        {
            "id": "p1",
            "deal": "past-1",
            "exactStateId": "ps1",
            "dealHash": "pd1",
            "artifactSha256": "pm1",
            "visibleOpenerSha256": "po1",
            "mechanism": "LEAD",
            "scenarioFamily": "pf1",
            "contract": "hokum",
            "trickBand": "8-15",
        },
    ]
    live = (past, set(), past, [], [(t0, t0, past[0]), (t1, t1, past[1])], [])
    # Mirror the 18-candidate distribution where static greedy selection
    # repeats VOID_OFF_SUIT_DISCARD (base 47.67) in Day-1 Slots 1 and 3.
    specs = (
        [("LEAD", 62.0, 15.0)] * 8
        + [("FOLLOW_SUIT_CAPTURE", 48.0, 15.0)] * 3
        + [("FOLLOW_SUIT_CAPTURE", 53.0, 15.0)] * 2
        + [("VOID_OFF_SUIT_DISCARD", 47.67, 20.0)] * 3
        + [("TRUMP_RUFF", 50.0, 15.0)]
        + [("FOLLOW_SUIT_UNDERPLAY", 50.0, 15.0)]
    )
    rows = [
        _policy_c_candidate(i, mech, base, surprise=surprise)
        for i, (mech, base, surprise) in enumerate(specs)
    ]
    captions = [f"{i:064x}" for i in range(picker.PICKS)]

    days, fallbacks = picker.select(gate, rows, captions, live)
    assert [len(day) for day in days] == [4, 4]
    assert len(fallbacks) >= 2 and len({row["mechanism"] for row in fallbacks}) >= 2

    candidates = {row["id"]: row for row in rows}
    day1_slots = [f"2026-12-07T{hour:02d}:00:00Z" for hour in (9, 12, 15, 18)]
    combo1, policy1 = shadow.combination_checks(
        gate, live, [], candidates, set(captions), day1_slots, days[0], fallbacks
    )
    assert shadow.day_qa_blockers(combo1, policy1) == []

    day2_live = _advance_shadow_live(gate, live, candidates, days[0], day1_slots)
    day2_slots = [f"2026-12-08T{hour:02d}:00:00Z" for hour in (9, 12, 15, 18)]
    combo2, policy2 = shadow.combination_checks(
        gate, day2_live, [], candidates, set(captions), day2_slots, days[1], fallbacks
    )
    assert shadow.day_qa_blockers(combo2, policy2) == []


@pytest.mark.parametrize(
    ("counts", "expected_reason", "expected_stop_slot"),
    [
        # All clips need V=15 (base 48), so no mechanism can repeat within 2 slots:
        # max valid length is 3 LEAD + 2 CAPTURE + 2 DISCARD = 7 (stops at slot 8).
        (
            [("LEAD", 10), ("FOLLOW_SUIT_CAPTURE", 2), ("VOID_OFF_SUIT_DISCARD", 2)],
            "INSUFFICIENT_DIVERSE_CANDIDATES",
            8,
        ),
        # 8 slots can be filled (3 LEAD, 3 CAPTURE, 2 DISCARD), leaving only LEAD reserves.
        (
            [("LEAD", 6), ("FOLLOW_SUIT_CAPTURE", 3), ("VOID_OFF_SUIT_DISCARD", 2)],
            "INSUFFICIENT_DISTINCT_FALLBACKS",
            None,
        ),
    ],
)
def test_picker_holds_closed_when_projected_policy_c_leaves_no_valid_schedule(
    tmp_path, monkeypatch, capsys, counts, expected_reason, expected_stop_slot
):
    gate = _policy_c_shadow_gate()
    stamp = datetime(2026, 12, 6, 15, 0, tzinfo=UTC)
    past = [
        {
            "id": "p0",
            "deal": "past-0",
            "exactStateId": "ps0",
            "dealHash": "pd0",
            "artifactSha256": "pm0",
            "visibleOpenerSha256": "po0",
            "mechanism": "TRUMP_RUFF",
            "scenarioFamily": "pf0",
            "contract": "sun",
            "trickBand": "0-7",
        }
    ]
    live = (past, set(), past, [], [(stamp, stamp, past[0])], [])
    rows = []
    for mech, count in counts:
        for _ in range(count):
            rows.append(_policy_c_candidate(len(rows), mech, 48.0))
    captions = [f"{i:064x}" for i in range(picker.PICKS)]

    output = tmp_path / "picks"
    output.mkdir()
    monkeypatch.setattr(picker, "load_nightly_gate", lambda _args: (gate, None))
    monkeypatch.setattr(
        picker,
        "prepare",
        lambda *_args, **_kwargs: picker.select(gate, rows, captions, live),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "picker",
            "--ledger",
            "a",
            "--caption-pool",
            "b",
            "--gate",
            "c",
            "--policy",
            "d",
            "--output",
            str(output),
        ],
    )
    assert picker.main() == 1
    receipt, status = capsys.readouterr().out.splitlines()
    assert status == f"NIGHTLY_PICK_HELD {expected_reason}"
    assert json.loads(receipt.split(" ", 1)[1])["stopSlotIndex"] == expected_stop_slot
    assert list(output.iterdir()) == []


def test_picker_backtracks_score_tiers_and_avoids_stale_cells_and_unviable_reserves():
    gate = _policy_c_shadow_gate()
    t0 = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    t1 = datetime(2026, 12, 6, 15, 0, tzinfo=UTC)
    past = [
        {
            "id": "p0",
            "deal": "past-0",
            "exactStateId": "ps0",
            "dealHash": "pd0",
            "artifactSha256": "pm0",
            "visibleOpenerSha256": "po0",
            "mechanism": "TRUMP_RUFF",
            "scenarioFamily": "pf0",
            "contract": "sun",
            "trickBand": "0-7",
        },
        {
            "id": "p1",
            "deal": "past-1",
            "exactStateId": "ps1",
            "dealHash": "pd1",
            "artifactSha256": "pm1",
            "visibleOpenerSha256": "po1",
            "mechanism": "FOLLOW_SUIT_UNDERPLAY",
            "scenarioFamily": "pf1",
            "contract": "sun",
            "trickBand": "0-7",
        },
    ]
    live = (past, set(), past, [], [(t0, t0, past[0]), (t1, t1, past[1])], [])
    # One low-base LEAD (needs V=15) and three higher-base LEADs (survive V=7.5),
    # plus mixed cells so staleCellLookback=3 would drop V to 0 if 3 sun/0-7 posts run consecutively.
    rows = [
        _policy_c_candidate(0, "LEAD", 58.0, contract="sun", trick_band="0-7"),
        _policy_c_candidate(1, "LEAD", 58.0, contract="hokum", trick_band="8-15"),
        _policy_c_candidate(2, "LEAD", 58.0, contract="sun", trick_band="0-7"),
        _policy_c_candidate(3, "LEAD", 48.0, contract="hokum", trick_band="8-15"),
        _policy_c_candidate(4, "LEAD", 58.0, contract="hokum", trick_band="8-15"),
        _policy_c_candidate(5, "FOLLOW_SUIT_CAPTURE", 58.0, contract="sun", trick_band="0-7"),
        _policy_c_candidate(6, "FOLLOW_SUIT_CAPTURE", 58.0, contract="hokum", trick_band="8-15"),
        _policy_c_candidate(7, "FOLLOW_SUIT_CAPTURE", 48.0, contract="sun", trick_band="0-7"),
        _policy_c_candidate(8, "FOLLOW_SUIT_CAPTURE", 58.0, contract="hokum", trick_band="8-15"),
        _policy_c_candidate(9, "VOID_OFF_SUIT_DISCARD", 48.0, contract="sun", trick_band="0-7"),
        _policy_c_candidate(10, "TRUMP_RUFF", 48.0, contract="hokum", trick_band="8-15"),
    ]
    captions = [f"{i:064x}" for i in range(picker.PICKS)]

    days, fallbacks = picker.select(gate, rows, captions, live)
    assert [len(day) for day in days] == [4, 4]
    assert len(fallbacks) >= 2 and len({row["mechanism"] for row in fallbacks}) >= 2

    candidates = {row["id"]: row for row in rows}
    day1_slots = [f"2026-12-07T{hour:02d}:00:00Z" for hour in (9, 12, 15, 18)]
    combo1, policy1 = shadow.combination_checks(
        gate, live, [], candidates, set(captions), day1_slots, days[0], fallbacks
    )
    assert shadow.day_qa_blockers(combo1, policy1) == []

    day2_live = _advance_shadow_live(gate, live, candidates, days[0], day1_slots)
    day2_slots = [f"2026-12-08T{hour:02d}:00:00Z" for hour in (9, 12, 15, 18)]
    combo2, policy2 = shadow.combination_checks(
        gate, day2_live, [], candidates, set(captions), day2_slots, days[1], fallbacks
    )
    assert shadow.day_qa_blockers(combo2, policy2) == []


def test_picker_excludes_day2_unviable_reserve_and_preserves_two_viable_mechanisms():
    gate = _policy_c_shadow_gate()
    t0 = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    past = [
        {
            "id": "p0",
            "deal": "past-0",
            "exactStateId": "ps0",
            "dealHash": "pd0",
            "artifactSha256": "pm0",
            "visibleOpenerSha256": "po0",
            "mechanism": "TRUMP_RUFF",
            "scenarioFamily": "pf0",
            "contract": "sun",
            "trickBand": "0-7",
        }
    ]
    live = (past, set(), past, [], [(t0, t0, past[0])], [])
    # 5 LEAD (base 58), 5 CAPTURE (4 at base 58, 1 at base 48), and 1 DISCARD (base 58).
    # In [LEAD, CAPTURE, LEAD, CAPTURE] x2, the base-48 CAPTURE reserve fails every
    # reachable Day-2 slot combination; the picker must either schedule it into a V=15
    # primary slot or omit it from fallbacks so shadow day 2 has zero QA blockers.
    rows = [
        *(_policy_c_candidate(i, "LEAD", 58.0) for i in range(5)),
        *(_policy_c_candidate(5 + i, "FOLLOW_SUIT_CAPTURE", 58.0) for i in range(4)),
        _policy_c_candidate(9, "FOLLOW_SUIT_CAPTURE", 48.0),
        _policy_c_candidate(10, "VOID_OFF_SUIT_DISCARD", 58.0),
    ]
    captions = [f"{i:064x}" for i in range(picker.PICKS)]

    days, fallbacks = picker.select(gate, rows, captions, live)
    assert [len(day) for day in days] == [4, 4]
    assert len(fallbacks) >= 2 and len({row["mechanism"] for row in fallbacks}) >= 2

    candidates = {row["id"]: row for row in rows}
    day1_slots = [f"2026-12-07T{hour:02d}:00:00Z" for hour in (9, 12, 15, 18)]
    combo1, policy1 = shadow.combination_checks(
        gate, live, [], candidates, set(captions), day1_slots, days[0], fallbacks
    )
    assert shadow.day_qa_blockers(combo1, policy1) == []

    day2_live = _advance_shadow_live(gate, live, candidates, days[0], day1_slots)
    day2_slots = [f"2026-12-08T{hour:02d}:00:00Z" for hour in (9, 12, 15, 18)]
    combo2, policy2 = shadow.combination_checks(
        gate, day2_live, [], candidates, set(captions), day2_slots, days[1], fallbacks
    )
    assert shadow.day_qa_blockers(combo2, policy2) == []
