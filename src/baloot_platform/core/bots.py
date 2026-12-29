from __future__ import annotations

from dataclasses import dataclass

from .cards import Card
from .engine import BalootEngine
from .models import PlayedCard, RoundState
from .shuffle import SplitMix64


@dataclass(frozen=True, slots=True)
class BotProfile:
    deterministic_seed: int


class HeuristicBot:
    """Deterministic, legal baseline bot.

    It is deliberately transparent: take a trick cheaply when possible,
    otherwise shed the least valuable/weakest legal card. Search and ML agents
    are separate plugins and can replace this policy without changing rules.
    """

    def __init__(self, engine: BalootEngine, profile: BotProfile):
        self.engine = engine
        self.profile = profile
        self.rng = SplitMix64(self.profile.deterministic_seed)

    def choose(self, state: RoundState) -> Card:
        legal = self.engine.legal_moves(state)
        if not legal:
            raise ValueError("no legal move")
        assert state.contract is not None
        if state.current_trick and len(state.current_trick.plays) == 3:
            winners: list[Card] = []
            acting_seat = state.current_player
            trick = state.current_trick
            assert acting_seat is not None
            for card in legal:
                # At the fourth position the winner depends only on the four
                # visible plays. Avoid a full apply/undo transaction for every
                # candidate. The transaction remains authoritative for the
                # actual selected card below.
                trick.plays.append(
                    PlayedCard(
                        acting_seat,
                        card,
                        trick.index,
                        len(trick.plays),
                        legal,
                    )
                )
                try:
                    if self.engine._trick_winner(trick, state) == acting_seat:
                        winners.append(card)
                finally:
                    trick.plays.pop()
            if winners:
                return min(
                    winners,
                    key=lambda c: (
                        self.engine.rules.points(c, state.contract, state.trump_suit),
                        self.engine.rules.strength(c, state.contract, state.trump_suit),
                        c.id,
                    ),
                )
        return min(
            legal,
            key=lambda c: (
                self.engine.rules.points(c, state.contract, state.trump_suit),
                self.engine.rules.strength(c, state.contract, state.trump_suit),
                c.id,
            ),
        )
