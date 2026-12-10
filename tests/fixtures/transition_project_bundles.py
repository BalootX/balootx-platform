"""Build synthetic, engine-replayed project and setup cases for hosted layout CI."""

from pathlib import Path
import json
import sys

from baloot_platform.analysis.models import AnalysisResult
from baloot_platform.core.auction_ir import AuctionDomainIRV1
from baloot_platform.core.bidding_machine import BiddingMachine
from baloot_platform.core.cards import Card
from baloot_platform.core.dealing import DealLayoutV1
from baloot_platform.core.engine import BalootEngine
from baloot_platform.core.enums import GamePhase, Seat
from baloot_platform.core.rules import RuleBook
from baloot_platform.core.scenario import EpisodeSpec
from baloot_platform.research.scenario_contracts import canonical_sha256
from baloot_platform.video.render_bundle import build_export_timeline, build_render_bundle
from baloot_platform.video.scene import SceneDocumentV1, content_hash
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
}


def replay_round(rules, hand_codes, *, case):
    dealer_buys = case == "dealer-buyer-baloot"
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
    if dealer_buys:
        opening = ((Seat.SOUTH, "S7"), (Seat.EAST, "SJ"), (Seat.NORTH, "S9"), (Seat.WEST, "SK"))
    else:
        first = ("S7", "SK", "D7", "SJ") if hokum else ("S7", "SA", "D7", "SJ")
        opening = zip(Seat, first, strict=True)
    for seat, code in opening:
        assert state.current_player == seat
        engine.play_card(state, Card.parse(code))
    assert not any(project.revealed for project in state.projects)
    if hokum:
        for seat, code in ((Seat.EAST, "S8"), (Seat.NORTH, "SA"), (Seat.WEST, "SQ")):
            assert state.current_player == seat
            engine.play_card(state, Card.parse(code))
        assert state.played_cards[-1].baloot
    else:
        assert state.current_player == Seat.WEST
        engine.play_card(state, min(engine.legal_moves(state), key=lambda card: card.id))
    revealed = [project for project in state.projects if project.revealed and project.owner == Seat.WEST]
    assert len(revealed) == (1 if case == "hokum-five-card" else 2)

    pauses = {}
    # The last-trick flagship pause makes the governed replay fast enough
    # for the first-trick call to survive through West's SQ in trick two.
    earliest_pause = 28 if hokum else 8
    while state.phase == GamePhase.PLAYING:
        choice = min(engine.legal_moves(state), key=lambda card: card.id)
        if len(state.played_cards) >= earliest_pause and state.current_player not in pauses:
            pauses[state.current_player] = (state.clone(), choice)
        engine.play_card(state, choice)
    assert state.phase == GamePhase.SCORED and set(pauses) == set(Seat)
    return state, pauses


def build_project_bundles(rules, profile):
    bundles = {}
    for case, hands in CASES.items():
        final, pauses = replay_round(rules, hands, case=case)
        bundles[case] = []
        for seat, (before, choice) in pauses.items():
            name = f"{case}-{seat.name.lower()}"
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
            continuation = package.scene("continuation").to_dict()
            lifecycle = next(layer["content"] for layer in continuation["layers"] if layer["id"] == "public-lifecycle")
            # The legacy adapter supplies complete public tricks. The full-round
            # timeline builder also uses their ordered play list to size the phases.
            lifecycle["plays"] = [play for trick in lifecycle["completedTricks"] for play in trick["plays"]]
            continuation["sceneId"] = content_hash({
                key: value for key, value in continuation.items() if key not in {"sceneId", "fieldDisclosures"}
            })
            scenes = tuple(
                SceneDocumentV1(continuation) if scene.value["stage"] == "continuation" else scene
                for scene in package.scenes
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
                bundles[case].append(bundle.to_dict())
    return bundles


if __name__ == "__main__":
    rule_profiles = ("saudi_federation_2023_v8", "saudi_common_v1")
    profile = notice_profile()
    Path(sys.argv[1]).write_text(
        json.dumps({
            name: build_project_bundles(RuleBook.load(ROOT / f"configs/rules/{name}.yaml"), profile)
            for name in rule_profiles
        }, ensure_ascii=False),
        encoding="utf-8",
    )
