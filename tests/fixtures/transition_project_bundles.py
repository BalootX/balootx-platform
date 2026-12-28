"""Build synthetic, engine-replayed project and setup cases for hosted layout CI."""

import json
import sys
from pathlib import Path

from baloot_platform.analysis.models import AnalysisResult
from baloot_platform.core.auction_ir import AuctionDomainIRV1
from baloot_platform.core.bidding_machine import BiddingMachine
from baloot_platform.core.cards import Card
from baloot_platform.core.dealing import DealLayoutV1
from baloot_platform.core.engine import BalootEngine
from baloot_platform.core.enums import GamePhase, Seat
from baloot_platform.core.rules import RuleBook
from baloot_platform.core.scenario import EpisodeSpec
from baloot_platform.identity.models import DISPLAY_NAME_MAX_LENGTH
from baloot_platform.research.scenario_contracts import canonical_sha256
from baloot_platform.video.render_bundle import (
    build_export_timeline,
    build_render_bundle,
)
from baloot_platform.video.scene import reduce_scene_document
from baloot_platform.video.scene_adapter import build_legacy_episode_scene_package
from scripts.render_research_notice import ROOT, notice_profile

CASES = {
    "two-siri": {
        Seat.NORTH: "S7 S9 SQ D8 D10 HQ C10 CK",
        Seat.WEST: "SA S8 H7 H8 H9 C7 C8 C9",
        Seat.SOUTH: "D7 D9 DQ DK HA H10 CQ CA",
        Seat.EAST: "SJ HJ DJ CJ S10 SK HK DA",
    },
    "eight-cards": {
        Seat.NORTH: "S7 S9 SQ D8 D10 H7 HQ C7",
        Seat.WEST: "SA HA DA CA SK HK DK CK",
        Seat.SOUTH: "D7 D9 DQ H8 H10 CQ C8 C10",
        Seat.EAST: "SJ S8 S10 DJ H9 HJ C9 CJ",
    },
    "five-card-sequence": {
        Seat.NORTH: "S7 S9 S8 D8 D10 HQ C10 CK",
        Seat.WEST: "SA SQ SK H7 H8 H9 H10 HJ",
        Seat.SOUTH: "D7 D9 DQ DK HA DA C7 CA",
        Seat.EAST: "SJ S10 CQ HK DJ CJ C8 C9",
    },
    "hokum-baloot": {
        Seat.NORTH: "S7 SA D8 D10 HQ S9 C10 CK",
        Seat.WEST: "SK SQ H7 H8 H9 C7 C8 C9",
        Seat.SOUTH: "D7 D9 DQ DK HA H10 CQ CA",
        Seat.EAST: "SJ S8 S10 HJ DJ CJ HK DA",
    },
    "hokum-fifty-baloot": {
        Seat.NORTH: "S7 SA D8 D10 HQ S9 C10 CK",
        Seat.WEST: "SK SQ H7 H8 H9 H10 C7 C8",
        Seat.SOUTH: "D7 D9 DQ DK HA C9 CQ CA",
        Seat.EAST: "SJ S8 S10 HJ DJ CJ HK DA",
    },
    "hokum-five-card": {
        Seat.NORTH: "S7 SA D8 D10 HQ S9 H7 CK",
        Seat.WEST: "SK SQ H9 C7 C8 C9 C10 CJ",
        Seat.SOUTH: "D7 D9 DQ DK HA H10 CQ CA",
        Seat.EAST: "SJ S8 S10 HJ DJ H8 HK DA",
    },
    "dealer-buyer-baloot": {
        Seat.NORTH: "D7 SA D8 D10 HQ S9 C10 CK",
        Seat.WEST: "H7 H8 H9 C7 C8 SK C9 SQ",
        Seat.SOUTH: "S7 D9 DQ DK HA H10 CQ CA",
        Seat.EAST: "SJ S8 S10 HJ DJ CJ HK DA",
    },
    "trump-siri-pause": {
        Seat.NORTH: "D7 S9 D8 D10 HQ C8 C10 CK",
        Seat.WEST: "H7 H8 H9 H10 HJ SK SQ SA",
        Seat.SOUTH: "S7 D9 DQ DK HA C9 CQ CA",
        Seat.EAST: "S8 S10 SJ DJ CJ HK DA C7",
    },
}


def replay_round(rules, hand_codes, *, case):
    trump_siri = case == "trump-siri-pause"
    dealer_buys = case == "dealer-buyer-baloot" or trump_siri
    hokum = dealer_buys or case.startswith("hokum-")
    dealer, buyer = (Seat.WEST, Seat.WEST) if dealer_buys else (Seat.EAST, Seat.NORTH)
    engine = BalootEngine(rules)
    state = engine.create_round(seed=0, dealer=dealer)
    deal = DealLayoutV1.build(engine.structural_domain, dealer=dealer, buyer=buyer)
    deck = [0] * engine.structural_domain.card_count
    for seat, codes in hand_codes.items():
        for position, code in zip(deal.positions_for(seat, final=True), codes.split(), strict=True):
            deck[position] = Card.parse(code).id
    engine.initial_deal_from_preordered(state, deck)
    auction = BiddingMachine(
        state.dealer, state.purchase_card.suit,
        AuctionDomainIRV1.from_rules(rules.data), state.purchase_card.rank,
    )
    while auction.actor != buyer:
        auction.submit("pass")
    auction.submit("hokum" if hokum else "sun")
    while not auction.finished:
        auction.submit("pass")
    assert engine.complete_deal_from_bid_result(state, auction.result)
    engine.prepare_projects(state)
    if trump_siri:
        opening = ((Seat.SOUTH, "S7"), (Seat.EAST, "S8"), (Seat.NORTH, "S9"), (Seat.WEST, "SK"))
    elif dealer_buys:
        opening = ((Seat.SOUTH, "S7"), (Seat.EAST, "SJ"), (Seat.NORTH, "S9"), (Seat.WEST, "SK"))
    else:
        first = ("S7", "SK", "D7", "SJ") if hokum else ("S7", "SA", "D7", "SJ")
        opening = zip(Seat, first, strict=True)
    def play(seat, code):
        card = Card.parse(code)
        assert state.current_player == seat and card in engine.legal_moves(state)
        engine.play_card(state, card)

    pauses = {}
    for seat, code in opening:
        if case == "two-siri" and len(state.played_cards) == 3:
            pauses["fourth-to-play"] = (state.clone(), Card.parse(code))
        play(seat, code)
    assert not any(project.revealed for project in state.projects)
    if trump_siri:
        while state.current_player != Seat.WEST:
            play(state.current_player, min(engine.legal_moves(state), key=lambda card: card.id).code)
        play(Seat.WEST, min(engine.legal_moves(state), key=lambda card: card.id).code)
        assert not state.played_cards[-1].baloot
    elif hokum:
        for seat, code in ((Seat.EAST, "S8"), (Seat.NORTH, "SA"), (Seat.WEST, "SQ")):
            play(seat, code)
        assert state.played_cards[-1].baloot
    else:
        assert state.current_player == Seat.WEST
        engine.play_card(state, min(engine.legal_moves(state), key=lambda card: card.id))
    revealed = [project for project in state.projects if project.revealed and project.owner == Seat.WEST]
    assert len(revealed) == (1 if case in {"hokum-five-card", "hokum-fifty-baloot"} else 2)
    if case == "hokum-fifty-baloot":
        assert any(project.kind == "fifty" and len(project.cards) == 4 for project in revealed)
    if trump_siri:
        assert sorted(len(project.cards) for project in revealed) == [3, 5]

    # The last-trick flagship pause makes the governed replay fast enough
    # for the first-trick call to survive through West's SQ in trick two.
    earliest_pause = 5 if trump_siri else 28 if hokum else 8
    while state.phase == GamePhase.PLAYING:
        choice = min(engine.legal_moves(state), key=lambda card: card.id)
        position = len(state.played_cards)
        seat = state.current_player.name.lower()
        if case == "hokum-baloot" and position == 7:
            pauses["after-baloot"] = (state.clone(), choice)
        if len(state.played_cards) >= earliest_pause and seat not in pauses:
            pauses[seat] = (state.clone(), choice)
        engine.play_card(state, choice)
    assert state.phase == GamePhase.SCORED and {seat.name.lower() for seat in Seat} <= pauses.keys()
    return state, pauses


def build_project_bundles(rules, profile):
    def content(scene, name):
        return next(layer["content"] for layer in scene.value["layers"] if layer["id"] == name)

    bundles = {}
    for case, hands in CASES.items():
        final, pauses = replay_round(rules, hands, case=case)
        bundles[case] = []
        for label, (before, choice) in pauses.items():
            seat = before.current_player
            assert final.played_cards[len(before.played_cards)].seat == seat
            assert final.played_cards[len(before.played_cards)].card == choice
            name = f"{case}-{label}"
            episode = EpisodeSpec(
                schema_version=7, episode_id=name, bundle_hash=canonical_sha256(profile),
                viewer=seat, state_before_pause=before, final_state=final,
                pause_before_play_index=len(before.played_cards),
                analysis=AnalysisResult(
                    observer=seat, recommended_card=choice, actions=(), deductions=(), signals=(),
                    method="synthetic_layout_replay", hidden_deals=0, effective_sample_size=0,
                    difficulty=0, debate_score=0, conventions_applied=False,
                ),
                title_ar=profile["localizations"]["video.decision.choose_best_move"],
                question_ar=profile["localizations"]["video.decision.choose_best_move"],
            )
            package = build_legacy_episode_scene_package(episode, profile)
            continuation = package.scene("continuation")
            lifecycle = content(continuation, "public-lifecycle")
            # Supply the engine's public purchase and ordered play facts used
            # by the full-round timeline builder.
            lifecycle["purchaseRecipient"] = final.purchase_recipient.name.lower()
            lifecycle["plays"] = [play for trick in lifecycle["completedTricks"] for play in trick["plays"]]
            reveal = package.scene("reveal")
            prompt = content(reveal, "decision-prompt")
            analysis = content(reveal, "analysis")
            analysis.update(decisionKind="play", selectedAction=choice.code)
            scene_context = {
                "observer_view": BalootEngine.observer_view(before, seat),
                "effective_config_sha256": episode.bundle_hash,
                "locale": profile["render"]["locale"],
                "direction": profile["render"]["direction"],
            }
            replacements = {
                "continuation": reduce_scene_document(
                    **scene_context,
                    stage="continuation",
                    public_events=content(continuation, "public-events")["items"],
                    public_lifecycle_facts=lifecycle,
                    observer_lifecycle_facts=content(continuation, "observer-lifecycle"),
                ),
                "reveal": reduce_scene_document(
                    **scene_context,
                    stage="reveal",
                    public_events=content(reveal, "public-events")["items"],
                    prompt_key=prompt["textKey"],
                    legal_choices=prompt["legalChoices"],
                    acting_seat=prompt["actingSeat"],
                    prompt_contract=prompt["promptContract"],
                    rendition_type=prompt["renditionType"],
                    analysis_facts=analysis,
                ),
            }
            scenes = tuple(
                replacements.get(scene.value["stage"], scene) for scene in package.scenes
            )
            identity = {
                "gameSerial": "LAYOUT-01",
                "sceneId": package.scene("question").scene_id,
                "enrollmentUri": "balootx://layout/fixture",
                "players": {
                    player.name.lower(): "Example Player" if case == "five-card-sequence" and player != seat else "A"
                    for player in Seat
                },
            }
            for preset in ("decision_clip", "hooked_flagship"):
                timeline = build_export_timeline(scenes=scenes, profile=profile, export_preset=preset)
                bundle = build_render_bundle(
                    scenes=scenes, timeline=timeline, profile=profile, export_preset=preset,
                    localizations=profile["localizations"], identity=identity, repository_root=ROOT,
                )
                bundles[case].append({"label": label, "bundle": bundle.to_dict()})
    return bundles


if __name__ == "__main__":
    rule_profiles = ("saudi_federation_2023_v8", "saudi_common_v1")
    profile = notice_profile()
    Path(sys.argv[1]).write_text(
        json.dumps({
            "displayNameLimit": DISPLAY_NAME_MAX_LENGTH,
            "profiles": {
                name: build_project_bundles(RuleBook.load(ROOT / f"configs/rules/{name}.yaml"), profile)
                for name in rule_profiles
            },
        }, ensure_ascii=False),
        encoding="utf-8",
    )
