from __future__ import annotations

from pathlib import Path

from baloot_platform.challenge.interestingness_v4 import (
    ActionOutcome,
    ContextFeatures,
    score_interestingness,
)
from baloot_platform.challenge.quality_diversity import QualityDiversityProfileV1
from baloot_platform.tactics import InterestingPlayMotif, load_interesting_play_profile


def test_interesting_play_profile_is_versioned_and_config_driven(root: Path) -> None:
    profile = load_interesting_play_profile(root)
    assert profile.profile_id == "interesting_saudi_baloot_v1"
    assert profile.sha256
    assert dict(profile.mode_quotas)["hokum"] == 1
    assert InterestingPlayMotif.TRUMP_SACRIFICE.value in dict(profile.motif_weights)


def test_high_drama_and_observer_visible_motifs_are_scored() -> None:
    profile = load_interesting_play_profile()
    vector = score_interestingness(
        (
            ActionOutcome(
                "optimal",
                expected_match_utility=0.80,
                match_win_probability=0.92,
                expected_round_margin=20,
            ),
            ActionOutcome(
                "tempting",
                expected_match_utility=-0.55,
                match_win_probability=0.18,
                expected_round_margin=-20,
                is_obvious_heuristic_choice=True,
            ),
        ),
        ContextFeatures(
            contract="hokum",
            counterintuitive=True,
            motifs=(InterestingPlayMotif.TRUMP_SACRIFICE.value,),
        ),
        profile,
    )
    assert vector.high_drama_score >= profile.high_drama_minimum
    assert vector.motif_scores == {InterestingPlayMotif.TRUMP_SACRIFICE.value: 1.0}
    assert all("hidden" not in reason.lower() for reason in vector.reasons)


def test_quality_diversity_profile_accepts_minimum_coverage_quotas() -> None:
    profile = QualityDiversityProfileV1.build(
        {
            "schemaVersion": 1,
            "cellDimensions": ["contract", "trick_number"],
            "topKPerCell": 2,
            "rejectedAuditModulus": 100,
            "minimumDimensionCounts": {"contract": {"sun": 2}},
        }
    )
    assert profile.minimum_dimension_counts == (("contract", "sun", 2),)
    assert profile.to_dict()["minimumDimensionCounts"] == {"contract": {"sun": 2}}
