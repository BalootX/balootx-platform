"""Generate and qualify a bounded batch of synthetic decision clips."""

import argparse
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, replace
from hashlib import sha256
import json
from math import fsum
import os
from pathlib import Path
import random
import re
import shutil
import signal
import subprocess
from tempfile import TemporaryDirectory
import time

from baloot_platform.analysis.deductions import derive_hard_deductions
from baloot_platform.analysis.models import InformationState
from baloot_platform.challenge.interestingness_v4 import (
    ActionOutcome,
    ContextFeatures,
    score_interestingness,
)
from baloot_platform.core.auction_ir import AuctionDomainIRV1
from baloot_platform.core.bidding_machine import BiddingMachine
from baloot_platform.core.bots import BotProfile, HeuristicBot
from baloot_platform.core.engine import BalootEngine
from baloot_platform.core.enums import Contract, Seat
from baloot_platform.core.rules import RuleBook
from baloot_platform.filesystem import atomic_write_text
from baloot_platform.research.calibration.score import (
    engine_interest_base_meets_floor_v1,
    engine_interest_rank_key_v1,
    engine_interest_v1,
)
from baloot_platform.research.exact_state import (
    ExactStateNormalizerV1,
    NormalizedExactStateV1,
)
from baloot_platform.research.lesson_tags import PublicPlayMechanism, classify_public_mechanism_v1
from baloot_platform.research.proof_service import UnifiedScenarioProofServiceV1
from baloot_platform.research.scenario_contracts import (
    ScenarioProofRequestV1,
    canonical_sha256,
)
from baloot_platform.video.encoded_audio_diagnostics import retain_meter_refusal
from baloot_platform.video.media_validation import (
    EncodedLoudnessError,
    approved_layout_table_sha256,
    media_tool,
    run_media_command,
    stable_mp4,
    validate_audio_finishing,
    validate_media_loudness,
    verify_snapshot_audio_stream,
    verify_snapshot_loudness,
)
from baloot_platform.video.render_bundle import RenderBundleV1

from scripts import render_kickoff
from scripts import render_research_notice as notice
from scripts import viewer_seat_proof as viewer
from scripts.remotion_image_parity import check_parity


REMOTION = notice.ROOT / "src/baloot_platform/video/remotion"
PLAY_INDICES = range(20, 28)
MINIMUM_POOL_SIZE = 14
MINIMUM_MECHANISMS = 3
MINIMUM_NON_DOMINANT_SUPPLY = 6
COMPLEMENTARY_SHARD = 1
COMPLEMENTARY_MECHANISM = PublicPlayMechanism.VOID_OFF_SUIT_DISCARD.value
COMPLEMENTARY_MECHANISMS = {
    COMPLEMENTARY_SHARD: COMPLEMENTARY_MECHANISM,
    2: PublicPlayMechanism.TRUMP_RUFF.value,
    3: PublicPlayMechanism.FOLLOW_SUIT_UNDERPLAY.value,
}
COMPLEMENTARY_BUDGET_DIVISOR = 4
PROVISIONAL_FILL_RESERVE_SHARE = 0.72
CANDIDATE_ID = re.compile(r"candidate-[0-9a-f]{16}-[0-9]+")
SYNTHETIC_IDENTITY = notice.ROOT / "examples/synthetic-clip-identity.json"
PUBLICATION_PENDING = {"V_history_unavailable", "publication_qa_unverified"}


class Rejected(ValueError):
    """A known exclusion with an artifact-safe reason code."""


class SearchBudgetExhausted(Exception):
    """The nightly search reached its wall-clock limit."""


@dataclass(frozen=True, slots=True)
class DeferredCandidate:
    row: dict
    exact: NormalizedExactStateV1
    fixture: dict
    round_win: dict[str, int]
    variety: dict


@dataclass(frozen=True, slots=True)
class ScoredCandidate:
    row: dict
    final: dict
    bundle: RenderBundleV1 | None = None
    hook_passed: bool = False


def candidate_base_score(card):
    return fsum(value for name, value in card["parts"].items() if name != "V")


def nonlead_score_target(target):
    return (target + 1) // 2 if target >= 3 else target // 2


def supplies_score_qualified_nonlead(mechanism, card):
    return (
        mechanism != PublicPlayMechanism.LEAD
        and engine_interest_base_meets_floor_v1(card)
    )


def budget_seconds():
    seconds = int(os.environ.get("BALOOT_NIGHTLY_BUDGET_SECONDS", "1080"))
    if seconds <= 0:
        raise ValueError("nightly budget must be a positive number of seconds")
    cutoff = os.environ.get("BALOOT_NIGHTLY_JOB_DEADLINE")
    return min(seconds, int(cutoff) - time.time() - 15) if cutoff else seconds


def stop_search(_signal=None, _frame=None):
    raise SearchBudgetExhausted


@contextmanager
def search_deadline(seconds):
    if seconds <= 0:
        stop_search()
    deadline = time.monotonic() + seconds
    if not hasattr(signal, "setitimer"):
        yield deadline
        return
    previous = signal.signal(signal.SIGALRM, stop_search)
    try:
        signal.setitimer(signal.ITIMER_REAL, seconds)
        yield deadline
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def check_shard_time(deadline):
    now = time.monotonic()
    if deadline is not None and now >= deadline:
        stop_search()
    return now


def write_json(path, value):
    atomic_write_text(path, viewer.receipt_bytes(value).decode("utf-8"))
    return file_receipt(path)


def file_receipt(path):
    return {"file": path.name, "sha256": notice._sha256(path)}


def verified_candidate_media(directory, row):
    video = directory / "candidate.mp4"
    path = directory / "media.json"
    video_receipt = row.get("video")
    if (
        not video.is_file()
        or not isinstance(video_receipt, dict)
        or set(video_receipt) != {"file", "sha256"}
        or video_receipt["file"] != video.name
        or not path.is_file()
    ):
        raise Rejected("qualified_media_binding_mismatch")
    raw = path.read_bytes()
    if row.get("mediaPreflight") != {"file": path.name, "sha256": sha256(raw).hexdigest()}:
        raise Rejected("qualified_media_binding_mismatch")
    media = json.loads(raw)
    video_sha256 = video_receipt["sha256"]
    if (
        not isinstance(media, dict)
        or media.get("status") != "passed"
        or media.get("fullDecode") != "passed"
        or media.get("videoSha256") != video_sha256
    ):
        raise Rejected("qualified_media_binding_mismatch")
    with stable_mp4(video) as snapshot:
        measured = verify_snapshot_loudness(
            snapshot, repository_root=notice.ROOT, media_probe=media.get("mediaProbe"), video_sha256=video_sha256,
        )
        validate_media_loudness(
            media, video_sha256=snapshot.sha256, video_size=snapshot.size,
            audio=measured["audioStream"], measured=measured,
        )
    return media


def synthetic_identity():
    return json.loads(SYNTHETIC_IDENTITY.read_bytes())


def check_names(identity):
    expected = notice.seeded_player_names(synthetic_identity(), identity["gameSerial"])
    if identity["players"] != expected:
        raise Rejected("generic_or_unapproved_player_names")


def check_renderer_runtime(renderer_root):
    runtime = Path(os.environ.get("BALOOTX_REMOTION_RUNTIME", renderer_root))
    if renderer_root != REMOTION or check_parity(
        runtime / "node_modules", REMOTION / "package-lock.json"
    ):
        raise Rejected("stale_render_runtime")


def variety_inputs(exact, action, rules):
    state = exact.round_state
    deal_hash = state.shuffle.deck_commitment
    opener = {
        "hand": sorted(card.code for card in state.hand(state.current_player)),
        "table": sorted(play.card.code for play in state.current_trick.plays),
    }
    play_index = len(state.played_cards)
    band = play_index // 8 * 8
    return {
        "scenarioFamily": f"synthetic-{deal_hash}",
        "dealHash": deal_hash,
        "visibleOpenerSha256": canonical_sha256(opener),
        "mechanism": classify_public_mechanism_v1(
            rules=rules,
            current_trick=exact.state["currentTrick"] or {"plays": []},
            contract=state.contract.value,
            trump=exact.state.get("trumpSuit"),
            action=action,
        ),
        "contract": state.contract.value,
        "trickBand": f"{band}-{band + 7}",
    }


def synthetic_prefixes(engine, seed, contract):
    rng = random.Random(seed)
    dealer, buyer = Seat(rng.randrange(4)), Seat(rng.randrange(4))
    state = engine.create_round(seed=seed, dealer=dealer)
    engine.shuffle_and_initial_deal(state, cut_position=rng.randrange(1, 32))
    auction = BiddingMachine(
        dealer,
        state.purchase_card.suit,
        AuctionDomainIRV1.from_rules(engine.rules.data),
        state.purchase_card.rank,
    )
    while auction.result is None:
        bid = (
            contract.value
            if auction.actor == buyer and contract.value in auction.legal_actions()
            else "pass"
        )
        trump = state.purchase_card.suit if bid == "hokum" else None
        auction.submit(bid, trump=trump)
    if not engine.complete_deal_from_bid_result(state, auction.result):
        raise Rejected("auction_incomplete")
    engine.prepare_projects(state)
    bot = HeuristicBot(engine, BotProfile(deterministic_seed=seed))
    prefix = {
        "schemaVersion": 1,
        "deckOrder": list(state.shuffle.deck_order),
        "dealer": dealer.name.lower(),
        "roundNumber": state.round_number,
        "matchScore": list(state.match_score),
        "auctionActions": [
            {
                "actor": bid.seat.name.lower(),
                "action": bid.action,
                **(
                    {"trumpSuit": bid.trump.name.lower()}
                    if bid.trump is not None
                    else {}
                ),
            }
            for bid in state.bid_history
        ],
    }
    plays = []
    for index in range(PLAY_INDICES.stop):
        if index in PLAY_INDICES:
            current_trick = state.current_trick.public_dict()
            legal = engine.legal_actions(state)
            mechanisms = {
                classify_public_mechanism_v1(
                    rules=engine.rules,
                    current_trick=current_trick,
                    contract=state.contract,
                    trump=state.trump_suit,
                    action=card.code,
                )
                for card in legal
            }
            yield {**prefix, "playActions": plays.copy()}, mechanisms
        play = engine.play_card(state, bot.choose(state), ekka=False)
        plays.append({"actor": play.seat.name.lower(), "card": play.card.code})


def winning_fixture(exact, prefix, proof_service, profile_sha, candidate_id):
    request = {
        "schemaVersion": 1,
        "mode": "exact",
        "visibility": "complete_state",
        "claim": "winning_root_action_count",
        "targetTeam": exact.round_state.current_player.team.name.lower(),
        "utility": "round_win",
        "successThreshold": 1,
        "budgetProfile": "late_game_exact_v1",
    }
    proof = proof_service.prove(
        exact,
        ScenarioProofRequestV1.build(request),
        bundle_hash=profile_sha,
    ).to_dict()
    if proof["completionStatus"] != "exact_complete":
        raise Rejected("round_win_proof_incomplete")
    if proof["winningRootActionCount"] != 1:
        raise Rejected("no_unique_round_winner")
    action = proof["selectedAction"]
    variation = proof["principalVariation"]
    if len(prefix["playActions"]) + len(variation) != 32 or any(
        "+" in play for play in variation
    ):
        raise Rejected("unsupported_render_continuation")
    return {
        "schemaVersion": 1,
        "scenarioId": candidate_id,
        "exactTracePrefix": prefix,
        "rulesMeaning": {"actingSeat": exact.next_actor},
        "expected": {
            "selectedAction": action,
            "winningRootActionCount": 1,
            "principalVariation": variation,
        },
        "proof": {
            **request,
            "claim": "selected_action_is_unique_winner",
            "selectedAction": action,
        },
    }, {row["action"]: int(row["value"]) for row in proof["rootActions"]}


def exact_viewer_inputs(proof, *, rules_sha):
    if proof["status"] != "exact_complete":
        raise Rejected(proof["reason"])
    if proof["rulesSha256"] != rules_sha:
        raise Rejected("viewer_proof_binding_failed")
    inputs = proof["scorerInputs"]
    return inputs


def candidate_score(
    exact, proof, inputs, proof_sha, round_win, margin, engine, solver, profile
):
    state = exact.round_state
    result = solver.solve(
        state, maximum_seconds=None, maximum_nodes=2_000_000, all_root_values=True
    )
    if result["status"] != "exact":
        raise Rejected("actual_deal_margin_proof_incomplete")
    values = {row["action"]: row["value"] for row in result["rootActions"]}
    action = proof["selectedAction"]
    if values.keys() != round_win.keys():
        raise Rejected("actual_deal_root_binding_failed")
    naive = HeuristicBot(engine, BotProfile(deterministic_seed=0)).choose(state).code
    shares = {row["action"]: row["bestShare"] for row in proof["moves"]}
    info = InformationState.from_complete(state, state.current_player)
    deductions = derive_hard_deductions(info)
    # The difficulty prior uses the proven round outcome as its win signal.
    prior = score_interestingness(
        [
            ActionOutcome(
                move,
                value / 40,
                float(round_win[move] > 0),
                value,
                best_deal_share=shares[move],
                is_obvious_heuristic_choice=move == naive,
            )
            for move, value in values.items()
        ],
        ContextFeatures(
            contract=state.contract.value,
            tricks_remaining=8 - len(state.completed_tricks),
        ),
    ).difficulty_prior
    beats = notice.setup_beats(
        {
            "bidHistory": exact.state["biddingHistory"],
            "dealer": exact.state["dealer"],
            "purchaseRecipient": exact.state["purchaseRecipient"],
            "escalationHistory": exact.state["escalationHistory"],
        }
    )
    measurements = {
        "exactStateId": exact.exact_state_id,
        "action": action,
        "legal": sorted(values),
        "roundWin": round_win,
        "pointMargins": values,
        "ddGap": values[action]
        - max(value for move, value in values.items() if move != action),
        "ddSwing": max(values.values()) - min(values.values()),
        "worldCoverageComplete": inputs["worldsComplete"],
        "bestShare": inputs["bestShare"],
        "strictShare": inputs["strictShare"],
        "worldMeanGap": inputs["worldMeanGap"],
        "baselineRegret": None,
        "naiveRegret": max(values.values()) - values[naive],
        "naiveAction": naive,
        "interestingnessV4": {"difficulty_prior": prior},
        "legalReplayVerified": True,
        "hardDeductions": len(deductions),
        "exactActorProofVerified": True,
        "exactActorProofSha256": proof_sha,
        "finalMargin": margin,
        "playIndex": len(state.played_cards),
        "auctionSetupBeats": len(beats),
        "durationSeconds": profile["exports"]["decision_clip"]["target_seconds"],
    }
    return engine_interest_v1(measurements), measurements


def check_hook(bundle_file, bundle_sha, output):
    renderer = REMOTION / "scripts/render-decision-clip.mjs"
    subprocess.run(
        ["node", str(renderer), "--check-hook", str(bundle_file), str(output)],
        cwd=REMOTION,
        check=True,
        timeout=120,
        capture_output=True,
    )
    evidence = output / "hook-layout-evidence.json"
    data = json.loads(evidence.read_bytes())
    (hook,) = data["items"]
    png = output / "layout-hook.png"
    table = output / "layout-table.json"
    binding = data["binding"]
    if not (
        data["status"] == "stills_passed"
        and data["scope"] == "hook"
        and data["postingAuthorized"] is False
        and binding["mode"] == "qualification"
        and binding["bundleSha256"] == bundle_sha
        and binding["bundleFileSha256"] == notice._sha256(bundle_file)
        and binding["tableSha256"]
        == notice._sha256(table)
        == approved_layout_table_sha256()
        and hook["phase"] == "hook"
        and hook["validation"]["status"] == "passed"
        and hook["source"] == png.name
        and hook["pngSha256"] == notice._sha256(png)
    ):
        raise Rejected("hook_layout_binding_failed")


def render_candidate(bundle, renderer, scratch, ffmpeg):
    artifacts = renderer.execute(
        bundle,
        export_preset="decision_clip",
        output_dir=scratch,
        basename="candidate",
        playback_evidence=True,
        diagnose_encoded_audio=True,
    )
    manifest = json.loads(artifacts.manifest.read_bytes())
    layout, evidence_files = notice._release_layout(
        manifest, artifacts.video, bundle.bundle_sha256
    )
    audio_finishing = manifest.get("audioFinishing")
    with stable_mp4(artifacts.video) as video:
        audio = verify_snapshot_audio_stream(
            video, repository_root=notice.ROOT, media_probe=manifest.get("mediaProbe"),
            video_sha256=layout["videoSha256"],
        )
        validate_audio_finishing(
            audio_finishing, video_sha256=video.sha256, video_size=video.size,
            bundle_sha256=bundle.bundle_sha256, audio=audio,
        )
        run_media_command(
            [
                str(ffmpeg), "-v", "error", "-xerror", "-i", str(video.path),
                "-map", "0:v:0", "-map", f"0:{audio['index']}", "-f", "null", "-",
            ],
            check=True,
            capture_output=True,
            timeout=120,
        )
    return (
        artifacts.video,
        evidence_files,
        {
            "status": "passed",
            "videoSha256": layout["videoSha256"],
            "bundleSha256": bundle.bundle_sha256,
            "fullDecode": "passed",
            "layoutGeometry": layout,
            "mediaProbe": manifest["mediaProbe"],
            "audioFinishing": audio_finishing,
            "loudness": audio_finishing["loudness"],
            "qrValidation": manifest["qrValidation"]["passed"],
            "playbackCheckpoints": len(manifest["playbackEvidence"]),
        },
    )


def qualify(
    row,
    prefix,
    directory,
    *,
    engine,
    solver,
    profile,
    proof_service,
    renderer,
    source,
    library,
    ffmpeg,
    preferred_mechanism=None,
    prefer_score_qualified_nonlead=False,
    deadline=None,
    priority_cutoff=None,
    cached: DeferredCandidate | ScoredCandidate | None = None,
) -> bool | DeferredCandidate | ScoredCandidate:
    stage = "input"

    def defer_for_fill(completed_stage):
        now = check_shard_time(deadline)
        if priority_cutoff is None or now < priority_cutoff:
            return False
        row.update(
            status="deferred", stage=completed_stage, reasons=["provisional_fill_due"]
        )
        return True

    try:
        check_shard_time(deadline)
        fixture_path = directory / "fixture.json"
        if isinstance(cached, ScoredCandidate):
            scored = cached
        else:
            if cached is None:
                exact = ExactStateNormalizerV1(engine.rules).normalize(prefix)
                row["exactStateId"] = exact.exact_state_id
                if not 2 <= len(engine.legal_actions(exact.round_state)) <= 4:
                    raise Rejected("G1_clarity")
                fixture, round_win = winning_fixture(
                    exact,
                    prefix,
                    proof_service,
                    canonical_sha256(profile),
                    row["id"],
                )
                variety = variety_inputs(
                    exact, fixture["expected"]["selectedAction"], engine.rules
                )
                row["provedMechanism"] = variety["mechanism"]
                if (
                    preferred_mechanism is not None
                    and row["provedMechanism"] != preferred_mechanism
                ):
                    row.update(
                        status="deferred",
                        stage="mechanism",
                        reasons=["preferred_mechanism_differs"],
                    )
                    return DeferredCandidate(
                        row, exact, fixture, round_win, variety
                    )
            else:
                exact, fixture = cached.exact, cached.fixture
                round_win, variety = cached.round_win, cached.variety
            row["fixture"] = write_json(fixture_path, fixture)

            stage = "viewer_proof"
            check_shard_time(deadline)
            proof = viewer.prove_fixture(
                fixture_path.read_bytes(),
                fixture_sha=row["fixture"]["sha256"],
                source_sha=source,
                maximum_allocations=4096,
                maximum_nodes=2_000_000,
                cp_work=1,
                backend="native",
                native_library=library,
            )
            row["viewerProof"] = write_json(directory / "viewer-proof.json", proof)
            inputs = exact_viewer_inputs(proof, rules_sha=engine.rules.sha256)

            stage = "input"
            check_shard_time(deadline)
            final = notice.engine_round_result(engine.rules, fixture_path)
            points = final["roundScore"]["awardedPoints"]
            stage = "score"
            check_shard_time(deadline)
            card, measurements = candidate_score(
                exact,
                proof,
                inputs,
                row["viewerProof"]["sha256"],
                round_win,
                abs(points[0] - points[1]),
                engine,
                solver,
                profile,
            )
            row["scorecard"] = card
            row["scoreInputs"] = {
                **measurements,
                **variety,
            }
            failures = [
                reason
                for reason in card["gateReasons"]
                if reason not in PUBLICATION_PENDING
            ]
            if failures:
                row.update(status="rejected", stage=stage, reasons=failures)
                return False
            scored = ScoredCandidate(row, final)

        stage = "score"
        check_shard_time(deadline)
        if prefer_score_qualified_nonlead and not supplies_score_qualified_nonlead(
            row["provedMechanism"], row["scorecard"]
        ):
            row.update(
                status="deferred",
                stage=stage,
                reasons=["score_qualified_nonlead_preferred"],
            )
            return scored

        bundle_file = directory / "bundle.json"
        bundle = scored.bundle
        if bundle is None:
            if defer_for_fill("score"):
                return scored
            stage = "input"
            bundle = notice.build_notice_bundle(
                engine.rules, profile, fixture=fixture_path, golden=row["id"]
            )
            notice.validate_notice_bundle(bundle, scored.final, fixture=fixture_path)
            check_names(bundle.value["identity"])
            row["bundle"] = write_json(bundle_file, bundle.to_dict())
            scored = replace(scored, bundle=bundle)

        if not scored.hook_passed:
            if defer_for_fill("input"):
                return scored
            stage = "hook_layout"
            hook = directory / "hook"
            try:
                check_hook(bundle_file, bundle.bundle_sha256, hook)
            finally:
                evidence = hook / "hook-layout-evidence.json"
                if evidence.is_file():
                    row["hookLayout"] = {
                        "directory": hook.name,
                        "files": [
                            file_receipt(path)
                            for path in sorted(hook.iterdir())
                            if path.is_file()
                        ],
                    }

        stage = "media_preflight"
        with TemporaryDirectory() as scratch:
            if defer_for_fill("hook_layout"):
                return replace(scored, hook_passed=True)
            video, evidence_files, media = render_candidate(
                bundle, renderer, Path(scratch), ffmpeg
            )
            check_shard_time(deadline)
            for path in evidence_files:
                shutil.copyfile(path, directory / path.name)
            row["fullLayout"] = [
                file_receipt(directory / path.name) for path in evidence_files
            ]
            row["mediaPreflight"] = write_json(directory / "media.json", media)
            row["video"] = file_receipt(shutil.move(video, directory / video.name))
        check_shard_time(deadline)
        row.update(
            status="passed", stage=stage, reasons=["candidate_preflights_passed"]
        )
        return True
    except SearchBudgetExhausted as error:
        (directory / "candidate.mp4").unlink(missing_ok=True)
        row.pop("video", None)
        # An alarm may interrupt diagnostic collection after the meter has already refused.
        cause = error.__context__
        while cause is not None and not isinstance(cause, EncodedLoudnessError):
            cause = cause.__context__
        if cause is not None:
            row.update(status="rejected", stage=stage, reasons=[cause.code])
            if stage == "media_preflight":
                row["encodedAudioRejection"] = retain_meter_refusal(
                    cause,
                    bundle_sha256=bundle.bundle_sha256,
                )
        else:
            row.update(status="rejected", stage=stage, reasons=["time_budget"])
        raise
    except EncodedLoudnessError as error:
        row.update(status="rejected", stage=stage, reasons=[error.code])
        if stage == "media_preflight":
            row["encodedAudioRejection"] = retain_meter_refusal(
                error, bundle_sha256=bundle.bundle_sha256
            )
        return False
    except (
        ValueError,
        KeyError,
        TypeError,
        RuntimeError,
        OSError,
        subprocess.SubprocessError,
    ) as error:
        reason = str(error) if isinstance(error, Rejected) else type(error).__name__
        row.update(status="rejected", stage=stage, reasons=[reason])
        return False


def generate(output, *, run_id, source, tree, library, rounds, target, shard=0):
    output.mkdir(parents=True, exist_ok=False)
    index = {
        "schemaVersion": 1,
        "sourceCommit": source,
        "sourceTree": tree,
        "runId": run_id,
        "shard": shard,
        "roundBudget": rounds,
        "target": target,
        "synthetic": True,
        "postingAuthorized": False,
        "publicationHistory": "NOT_CHECKED",
        "publicationQA": "NOT_CHECKED",
        "status": "failed",
        "stage": "setup",
        "reason": "generation_interrupted",
        "candidates": [],
        "qualified": [],
    }
    index_path = output / "candidate-index.json"
    write_json(index_path, index)
    qualified = index["qualified"]
    solver = None
    try:
        try:
            with search_deadline(budget_seconds()) as deadline:
                rules = RuleBook.load(viewer.RULES_PATH)
                engine = BalootEngine(rules)
                profile = notice.notice_profile()
                profile["identity"] = synthetic_identity()
                proof_service = UnifiedScenarioProofServiceV1.from_repository(
                    notice.ROOT
                )
                renderer = notice.RemotionProfessionalRenderer(
                    profile,
                    repository_root=notice.ROOT,
                    timeout_seconds=notice.render_timeout_seconds(),
                )
                check_renderer_runtime(renderer.renderer_root)
                ffmpeg = media_tool(notice.ROOT, "ffmpeg")
                media_tool(notice.ROOT, "ffprobe")
                solver = viewer.DoubleDummySolver(rules, library)
                index["stage"] = "search"
                write_json(index_path, index)
                search(
                    output,
                    index,
                    deadline,
                    index_path,
                    library,
                    engine,
                    solver,
                    profile,
                    proof_service,
                    renderer,
                    ffmpeg,
                )
        except SearchBudgetExhausted:
            index["stopReason"] = "time_budget"
        finally:
            if solver is not None:
                solver.close()
    except Exception as error:
        index["reason"] = (
            str(error) if isinstance(error, Rejected) else type(error).__name__
        )
        return 1
    else:
        if qualified:
            index["status"] = "passed"
            del index["reason"]
        else:
            index["reason"] = "no_qualified_candidates"
        return 0 if qualified else 1
    finally:
        write_json(index_path, index)


def search(
    output,
    index,
    deadline,
    index_path,
    library,
    engine,
    solver,
    profile,
    proof_service,
    renderer,
    ffmpeg,
):
    rng = random.Random(f"{index['runId']}:{index['shard']}")
    counts = index["mechanismCounts"] = {
        name: Counter()
        for name in (
            "hinted",
            "proved",
            "rejected",
            "qualified",
            "qualifiedWithoutVariety",
        )
    }
    qualified_counts = counts["qualified"]
    base_counts = counts["qualifiedWithoutVariety"]
    qualified = index["qualified"]
    target = index["target"]
    score_target = nonlead_score_target(target)
    retained_limit = min(index["roundBudget"], target + bool(score_target))
    total_budget = max(0.0, deadline - time.monotonic())

    def fill_start():
        needed = max(0, target - len(qualified))
        if not needed or not target:
            return deadline
        return deadline - (
            total_budget * PROVISIONAL_FILL_RESERVE_SHARE * needed / target
        )

    def score_supply_short():
        return (
            sum(
                count
                for mechanism, count in base_counts.items()
                if mechanism != PublicPlayMechanism.LEAD
            )
            < score_target
        )

    def prioritizing_score_supply():
        return score_supply_short() and (
            len(qualified) >= target or time.monotonic() < fill_start()
        )

    def done():
        return len(qualified) >= retained_limit or (
            len(qualified) >= target and not score_supply_short()
        )

    def deals():
        for trial in range(index["roundBudget"]):
            if time.monotonic() >= deadline:
                stop_search()
            seed = rng.getrandbits(64)
            contract = (Contract.SUN, Contract.HOKUM)[trial % 2]
            yield seed, contract, synthetic_prefixes(engine, seed, contract)

    def attempt(
        seed=None,
        contract=None,
        prefix=None,
        hints=(),
        *,
        preferred_mechanism=None,
        prefer_score_qualified_nonlead=False,
        cached=None,
    ):
        if time.monotonic() >= deadline:
            stop_search()
        if cached is None:
            play_index = len(prefix["playActions"])
            row = {
                "id": f"candidate-{seed:016x}-{play_index}",
                "seed": f"{seed:016x}",
                "contract": contract.value,
                "playIndex": play_index,
                "status": "rejected",
                "stage": "search",
                "reasons": ["generation_interrupted"],
            }
            index["candidates"].append(row)
            (output / row["id"]).mkdir()
            counts["hinted"].update(hints)
        else:
            row = cached.row
        result = False
        try:
            result = qualify(
                row,
                prefix,
                output / row["id"],
                engine=engine,
                solver=solver,
                profile=profile,
                proof_service=proof_service,
                renderer=renderer,
                source=index["sourceCommit"],
                library=library,
                ffmpeg=ffmpeg,
                preferred_mechanism=preferred_mechanism,
                prefer_score_qualified_nonlead=prefer_score_qualified_nonlead,
                deadline=deadline,
                priority_cutoff=(
                    fill_start()
                    if prefer_score_qualified_nonlead and len(qualified) < target
                    else None
                ),
                cached=cached,
            )
        finally:
            mechanism = row.get("provedMechanism")
            if cached is None and mechanism is not None:
                counts["proved"][mechanism] += 1
            if result is False:
                # Deferred rows count only when their final attempt has an outcome.
                counts["rejected"][mechanism or "UNPROVED"] += 1
        if result is True:
            mechanism = row["scoreInputs"]["mechanism"]
            qualified_counts[mechanism] += 1
            if engine_interest_base_meets_floor_v1(row["scorecard"]):
                base_counts[mechanism] += 1
            qualified.append(row["id"])
        write_json(index_path, index)
        return result

    remaining = deals()
    complementary_fallbacks = []
    complementary_mechanism = COMPLEMENTARY_MECHANISMS.get(index["shard"])
    if complementary_mechanism is not None:
        # Bound priority within the same deal stream and leave most of the budget for fill.
        now = time.monotonic()
        priority_deadline = now + (deadline - now) / COMPLEMENTARY_BUDGET_DIVISOR
        for _ in range(index["roundBudget"] // COMPLEMENTARY_BUDGET_DIVISOR):
            if time.monotonic() >= priority_deadline:
                break
            seed, contract, prefixes = next(remaining)
            fallback = []
            for prefix, hints in prefixes:
                if (
                    complementary_mechanism not in hints
                    or time.monotonic() >= priority_deadline
                ):
                    fallback.append((prefix, hints, None))
                    continue
                result = attempt(
                    seed,
                    contract,
                    prefix,
                    hints,
                    preferred_mechanism=complementary_mechanism,
                    prefer_score_qualified_nonlead=score_supply_short(),
                )
                if result is True:
                    break
                if isinstance(result, (DeferredCandidate, ScoredCandidate)):
                    fallback.append((prefix, hints, result))
            else:
                complementary_fallbacks.append((seed, contract, fallback))
                continue
            break

    provisional_deals = []

    def has_lead_buffer():
        if qualified_counts[PublicPlayMechanism.LEAD] > 0:
            return True
        return any(
            candidate.row["provedMechanism"] == PublicPlayMechanism.LEAD
            and engine_interest_base_meets_floor_v1(candidate.row["scorecard"])
            for deal in provisional_deals
            for candidate in deal
        )

    def supply_key(prefix_and_hints, *, prefer_nonlead):
        _, hints = prefix_and_hints
        total = len(qualified)
        return min(
            (
                (
                    prefer_nonlead and hint == PublicPlayMechanism.LEAD,
                    qualified_counts[hint],
                    base_counts[hint],
                    hint == PublicPlayMechanism.LEAD,
                )
                for hint in hints
            ),
            default=(True, total, total, True),
        )

    def fill_order():
        yield from complementary_fallbacks
        for seed, contract, prefixes in remaining:
            if qualified_counts or provisional_deals:
                # Keep looking for alternatives throughout fill. Prioritize non-LEAD
                # while score-qualified non-LEAD supply is short, then favor less
                # supplied mechanisms and fewer V=0-capable clips.
                prefer_nonlead = prioritizing_score_supply()
                prefixes = sorted(
                    prefixes,
                    key=lambda item: supply_key(item, prefer_nonlead=prefer_nonlead),
                )
            yield seed, contract, ((prefix, hints, None) for prefix, hints in prefixes)

    def eligible_for_fill(candidate):
        return len(qualified) < target or supplies_score_qualified_nonlead(
            candidate.row["provedMechanism"], candidate.row["scorecard"]
        )

    def provisional_rank_key(candidate):
        mechanism = candidate.row["provedMechanism"]
        card = candidate.row["scorecard"]
        base = candidate_base_score(card)
        is_lead = mechanism == PublicPlayMechanism.LEAD
        if supplies_score_qualified_nonlead(mechanism, card):
            tier = 0
            supply = (qualified_counts[mechanism], base_counts[mechanism])
        elif not is_lead and qualified_counts[mechanism] == 0:
            tier = 1
            supply = (0, 0)
        elif (
            is_lead
            and qualified_counts[mechanism] == 0
            and engine_interest_base_meets_floor_v1(card)
        ):
            tier = 2
            supply = (0, 0)
        elif not is_lead:
            tier = 3
            supply = (qualified_counts[mechanism], base_counts[mechanism])
        else:
            tier = 4
            supply = (qualified_counts[mechanism], 0)
        return (tier, supply, -base)

    def fill_deal(candidates):
        ordered = sorted(
            (
                (provisional_rank_key(candidate), position, candidate)
                for position, candidate in enumerate(candidates)
                if eligible_for_fill(candidate)
            ),
            key=lambda item: (item[0], item[1]),
        )
        return any(attempt(cached=candidate) is True for _, _, candidate in ordered)

    def fill_provisionals(*, until_ready=False):
        while provisional_deals and not done():
            if until_ready and prioritizing_score_supply():
                break
            best_index = None
            best_key = None
            for deal_index, candidates in enumerate(provisional_deals):
                for position, candidate in enumerate(candidates):
                    if not eligible_for_fill(candidate):
                        continue
                    key = (provisional_rank_key(candidate), deal_index, position)
                    if best_key is None or key < best_key:
                        best_key = key
                        best_index = deal_index
            if best_index is None:
                provisional_deals.clear()
                break
            fill_deal(provisional_deals.pop(best_index))

    if done():
        return
    for seed, contract, prefixes in fill_order():
        provisional = []
        for prefix, hints, cached in prefixes:
            prefer_nonlead = prioritizing_score_supply()
            if not prefer_nonlead:
                fill_provisionals(until_ready=True)
                if done():
                    return
                if fill_deal(provisional):
                    break
                provisional.clear()
                # Backfill may have filled the raw target while supply is short.
                prefer_nonlead = prioritizing_score_supply()
            if (
                (
                    len(qualified) >= target
                    or (
                        prefer_nonlead
                        and len(qualified) + len(provisional_deals) >= target
                        and has_lead_buffer()
                    )
                )
                and hints == {PublicPlayMechanism.LEAD}
            ):
                continue
            result = attempt(
                seed,
                contract,
                prefix,
                hints,
                cached=cached,
                prefer_score_qualified_nonlead=prefer_nonlead,
            )
            if result is True:
                break
            if isinstance(result, ScoredCandidate) and eligible_for_fill(result):
                provisional.append(result)
        else:
            if provisional:
                if any(
                    candidate.row.get("reasons") == ["provisional_fill_due"]
                    for candidate in provisional
                ):
                    fill_provisionals()
                    if not done():
                        fill_deal(provisional)
                else:
                    provisional_deals.append(provisional)
        fill_provisionals(until_ready=True)
        if done():
            return
    fill_provisionals()


def seal_pool(shards, output, *, source, tree, run_id):
    rows = {}
    for shard in sorted(shards.iterdir()):
        index = json.loads((shard / "candidate-index.json").read_bytes())
        if index["status"] != "passed":
            continue
        if (index["sourceCommit"], index["sourceTree"], index["runId"]) != (
            source,
            tree,
            run_id,
        ) or index["postingAuthorized"] is not False:
            raise Rejected("shard_binding_mismatch")
        for row in index["candidates"]:
            key = row["id"]
            if key not in index["qualified"]:
                continue
            if (
                not CANDIDATE_ID.fullmatch(key)
                or key in rows
                or row["status"] != "passed"
            ):
                raise Rejected("invalid_qualified_candidate")
            directory = shard / key
            try:
                verified_candidate_media(directory, row)
            except EncodedLoudnessError as exc:
                raise Rejected(f"qualified_media_evidence_invalid {key} {exc.code}") from exc
            except (OSError, ValueError) as exc:
                raise Rejected(f"qualified_media_evidence_invalid {key}") from exc
            rows[key] = (directory, row)

    seen = {
        field: {}
        for field in ("exactStateId", "dealHash", "scenarioFamily", "visibleOpenerSha256")
    }
    # The rank key starts with the full-precision score. Pool ties use the ID.
    ranked = sorted(
        rows.values(),
        key=lambda entry: (
            engine_interest_rank_key_v1(entry[1]["scorecard"])[0],
            entry[1]["id"],
        ),
    )
    admitted, exclusions = {}, []
    for directory, row in ranked:
        key, measurements = row["id"], row["scoreInputs"]
        for field, owners in seen.items():
            if (repeats_id := owners.get(measurements[field])) is not None:
                reason = f"repeat_{field}"
                exclusions.append(
                    {"id": key, "reason": reason, "repeatsId": repeats_id}
                )
                print(f"{reason} {key} repeats {repeats_id}")
                break
        else:
            admitted[key] = (directory, row)
            for field, owners in seen.items():
                owners[measurements[field]] = key

    mechanisms = Counter(row["scoreInputs"]["mechanism"] for _, row in admitted.values())
    non_dominant_supply = len(admitted) - max(mechanisms.values(), default=0)
    score_qualified_nonlead = sum(
        supplies_score_qualified_nonlead(
            row["scoreInputs"]["mechanism"], row["scorecard"]
        )
        for _, row in admitted.values()
    )
    nonlead_mechanisms = sum(
        1 for mechanism in mechanisms if mechanism != PublicPlayMechanism.LEAD
    )
    print(
        f"pool_admission_counts qualified={len(rows)} admitted={len(admitted)} "
        f"excluded={len(exclusions)} mechanisms={len(mechanisms)} "
        f"non_dominant_supply={non_dominant_supply} "
        f"score_qualified_nonlead={score_qualified_nonlead} "
        f"nonlead_mechanisms={nonlead_mechanisms}"
    )
    failures = []
    if len(admitted) < MINIMUM_POOL_SIZE:
        failures.append("pool_size_below_minimum")
    if len(mechanisms) < MINIMUM_MECHANISMS:
        failures.append("pool_mechanisms_below_minimum")
    if non_dominant_supply < MINIMUM_NON_DOMINANT_SUPPLY:
        failures.append("pool_non_dominant_supply_below_minimum")
    if failures:
        raise Rejected(", ".join(failures))

    output.mkdir(parents=True, exist_ok=False)
    for key, (directory, _) in admitted.items():
        shutil.copytree(directory, output / key)
    write_json(
        output / "candidate-index.json",
        {
            "schemaVersion": 1,
            "status": "NEVER_POST",
            "sourceCommit": source,
            "sourceTree": tree,
            "runId": run_id,
            "synthetic": True,
            "postingAuthorized": False,
            "candidates": [row for _, row in admitted.values()],
            "qualified": list(admitted),
            "exclusions": exclusions,
        },
    )
    seal = output / "SHA256SUMS.txt"
    members = {
        path.relative_to(output).as_posix(): notice._sha256(path)
        for path in sorted(output.rglob("*"))
        if path.is_file()
    }
    for key, (_, row) in admitted.items():
        if (
            members.get(f"{key}/candidate.mp4") != row["video"]["sha256"]
            or members.get(f"{key}/media.json") != row["mediaPreflight"]["sha256"]
        ):
            raise Rejected(f"qualified_media_binding_mismatch {key}")
    seal.write_text(
        "".join(f"{digest}  {relative}\n" for relative, digest in members.items()),
        encoding="utf-8",
        newline="\n",
    )
    print(
        f"NEVER_POST: {len(admitted)} checked clips across {len(mechanisms)} mechanisms"
    )
    print(f"Pool seal SHA-256: {notice._sha256(seal)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--source-projection", nargs=2, metavar=("MANIFEST", "SHA256"))
    parser.add_argument("--native-library", type=Path)
    parser.add_argument("--rounds", type=int)
    parser.add_argument("--target", type=int)
    parser.add_argument("--shard", type=int, default=0)
    parser.add_argument("--seal-shards", type=Path)
    args = parser.parse_args()
    if args.run_id <= 0:
        parser.error("the checkout or batch inputs do not match the workflow run")
    source = args.source
    if args.source_projection is not None:
        manifest, manifest_sha256 = args.source_projection
        try:
            tree = render_kickoff.verify_projected_source(
                notice.ROOT, source, Path(manifest), manifest_sha256, read_only=True,
            )
        except ValueError as error:
            parser.error(str(error))
    else:
        head, tree = render_kickoff.git(notice.ROOT, "rev-parse", "HEAD", "HEAD^{tree}", timeout=10).splitlines()
        if head != source:
            parser.error("the checkout or batch inputs do not match the workflow run")
        render_kickoff.git(notice.ROOT, "diff", "--quiet", "HEAD", "--", timeout=10)
    if args.seal_shards is not None:
        try:
            seal_pool(
                args.seal_shards, args.out, source=source, tree=tree, run_id=args.run_id
            )
        except Rejected as error:
            parser.exit(1, f"{error}\n")
        return 0
    if not (
        args.native_library
        and args.target
        and args.rounds
        and 1 <= args.target <= args.rounds
    ):
        parser.error(
            "generation requires a native library and valid round and target counts"
        )
    return generate(
        args.out.resolve(),
        run_id=args.run_id,
        source=source,
        tree=tree,
        library=args.native_library,
        rounds=args.rounds,
        target=args.target,
        shard=args.shard,
    )


if __name__ == "__main__":
    raise SystemExit(main())
