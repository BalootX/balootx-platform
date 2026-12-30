from __future__ import annotations

import json
import multiprocessing
from dataclasses import replace
from pathlib import Path
from time import monotonic

import pytest
import yaml
from jsonschema import Draft202012Validator, ValidationError

from baloot_platform.challenge.interestingness_v4 import (
    ActionOutcome,
    ContextFeatures,
    score_interestingness,
)
from baloot_platform.challenge.miner import ProgressiveChallengeMiner
from baloot_platform.challenge.miner import MiningRequest
import baloot_platform.challenge.miner as miner_module
from baloot_platform.analysis.search_errors import SearchTimeBudgetExceeded
from baloot_platform.challenge.quality_diversity import QualityDiversityProfileV1
from baloot_platform.core.models import Project
from baloot_platform.core.scenario import ScenarioRequest, generate_episode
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


def test_interesting_play_schema_validates_governed_yaml_and_rejects_bad_keys(root: Path) -> None:
    schema = json.loads(
        (root / "schemas/profiles/interesting_play_v1.schema.json").read_text(encoding="utf-8")
    )
    validator = Draft202012Validator(schema)
    payload = yaml.safe_load(
        (root / "configs/challenge/interesting_play_v1.yaml").read_text(encoding="utf-8")
    )
    validator.validate(payload)
    invalid = dict(payload)
    invalid["modeQuotas"] = {"invalid": 1}
    with pytest.raises(ValidationError):
        validator.validate(invalid)


def test_hidden_undeclared_project_does_not_change_observer_miner_features(root: Path) -> None:
    from baloot_platform.config import build_bundle

    bundle = build_bundle(root)
    request = ScenarioRequest.governed(
        seed=17,
        viewer="south",
        buyer="south",
        contract="hokum",
        trump_suit="hearts",
        requested_samples=2,
        exact_allocation_limit=100,
        exact_search_max_remaining=2,
        max_seed_attempts=20,
    )
    episode = generate_episode(
        bundle.rules,
        bundle.convention,
        bundle_hash=bundle.sha256,
        request=request,
    )
    baseline_motifs = ProgressiveChallengeMiner._observer_motifs(episode)
    baseline_vector = ProgressiveChallengeMiner._vector(episode)
    hidden = Project(
        owner=episode.viewer.partner,
        kind="sequence",
        cards=(),
        value=100,
        high_rank=0,
        category_priority=0,
    )
    state = episode.state_before_pause.clone()
    state.projects.append(hidden)
    altered = replace(episode, state_before_pause=state)
    assert ProgressiveChallengeMiner._observer_motifs(altered) == baseline_motifs
    assert ProgressiveChallengeMiner._vector(altered) == baseline_vector
    restored_state = altered.state_before_pause.clone()
    restored_state.projects.remove(hidden)
    restored = replace(altered, state_before_pause=restored_state)
    assert ProgressiveChallengeMiner._observer_motifs(restored) == baseline_motifs
    assert ProgressiveChallengeMiner._vector(restored) == baseline_vector


def test_mining_request_worker_count_is_optional_and_bounded() -> None:
    request = MiningRequest(
        source="simulation",
        decision_kind="play",
        seed_start=1,
        seeds=2,
        contract="hokum",
        buyer_relationship="any",
        archetype="any",
        difficulty_min=0,
        difficulty_max=100,
        minimum_publishability=0.0,
        maximum_results=1,
        require_project=False,
        pause_trick_min=1,
        pause_trick_max=7,
        maximum_seconds=1.0,
        player_profiles=(),
        shallow_samples=None,
        deep_samples=None,
        exact_allocation_limit=None,
        exact_search_remaining=None,
        content_contract="any",
    )
    assert request.workers is None


@pytest.mark.parametrize("workers", [0, -1, 100000])
def test_mining_rejects_worker_counts_outside_the_host_bound(root: Path, workers: int) -> None:
    miner = ProgressiveChallengeMiner(
        root,
        type("Store", (), {"list_challenges": lambda _self, **_kwargs: []})(),
    )
    request = MiningRequest(
        source="simulation", decision_kind="play", seed_start=1, seeds=2,
        contract="hokum", buyer_relationship="any", archetype="any",
        difficulty_min=0, difficulty_max=100, minimum_publishability=0.0,
        maximum_results=1, require_project=False, pause_trick_min=1,
        pause_trick_max=7, maximum_seconds=1.0, player_profiles=(),
        shallow_samples=2, deep_samples=None, exact_allocation_limit=100,
        exact_search_remaining=1, content_contract="any", workers=workers,
    )
    with pytest.raises(ValueError, match="workers must be between"):
        miner.mine(request)


@pytest.mark.parametrize("bundle_path", [None, "configs/bundle_ortools_research_native_v3.yaml"])
def test_worker_uses_parent_bundle_for_default_and_custom_parity(
    root: Path, bundle_path: str | None,
) -> None:
    from baloot_platform.agents.profiles import AgentProfileRegistry
    from baloot_platform.config import build_bundle

    bundle = build_bundle(root, bundle_path=bundle_path)
    registry = AgentProfileRegistry.from_mapping(bundle.component("agents"))
    request = ScenarioRequest.governed(
        seed=17, contract="hokum", requested_samples=2,
        exact_allocation_limit=100, exact_search_max_remaining=1,
    )
    backend = miner_module._search_backend_for_bundle(bundle)
    expected = generate_episode(
        bundle.rules, bundle.convention, bundle_hash=bundle.sha256,
        copy=bundle.video["localizations"], request=request,
        agent_registry=registry, exact_search_backend=backend,
    )
    miner_module._init_mining_worker(
        bundle, registry, multiprocessing.get_context("spawn").Event()
    )
    seed, actual, error = miner_module._generate_episode_worker(
        (17, request, monotonic() + 60.0)
    )
    assert seed == 17
    assert error is None
    assert actual is not None
    assert actual.bundle_hash == expected.bundle_hash == bundle.sha256
    assert actual.episode_id == expected.episode_id


def test_parallel_worker_preserves_search_budget_exception_and_custom_bundle(
    root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from baloot_platform.agents.profiles import AgentProfileRegistry
    from baloot_platform.config import build_bundle

    bundle = build_bundle(root, bundle_path="configs/bundle_ortools_research_native_v3.yaml")
    registry = AgentProfileRegistry.from_mapping(bundle.component("agents"))
    event = multiprocessing.get_context("spawn").Event()
    miner_module._init_mining_worker(bundle, registry, event)
    monkeypatch.setattr(
        miner_module,
        "generate_episode",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            SearchTimeBudgetExceeded("worker search budget exhausted")
        ),
    )
    request = ScenarioRequest.governed(
        seed=1, contract="hokum", requested_samples=2,
        exact_allocation_limit=100, exact_search_max_remaining=1,
    )
    with pytest.raises(SearchTimeBudgetExceeded, match="worker search budget exhausted"):
        miner_module._generate_episode_worker((1, request, monotonic() + 1.0))
