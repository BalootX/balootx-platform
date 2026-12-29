from __future__ import annotations

from baloot_platform.analysis.decision_scores import canonical_sha256_v1
from baloot_platform.analysis.search_backend import PythonReferenceSearchBackend
from baloot_platform.challenge.analysis_pipeline import (
    TraceAnalysisProfileV1,
    build_finalist_reanalysis_trace_profile_v1,
)


def _stability():
    return {
        "reanalysis_samples": 256,
        "maximum_sampling_attempts": 6_000,
        "exact_allocation_limit": 256,
        "exact_search_remaining": 9,
        "exact_search_max_nodes": 120_000,
        "exact_search_max_seconds": 0.8,
        "seed_offset": 104729,
        "minimum_hidden_deals": 8,
        "minimum_best_share": 0.5,
        "maximum_competence_expected_margin_regret": 1.0,
        "maximum_competence_match_win_drop": 0.01,
        "maximum_expected_margin_drift": 5.0,
        "maximum_cohorts": 3,
        "minimum_agreement": 2,
        "third_cohort_on_disagreement": True,
        "require_same_recommended_action": True,
    }


def _reanalysis_profile(
    primary: TraceAnalysisProfileV1,
) -> TraceAnalysisProfileV1:
    return build_finalist_reanalysis_trace_profile_v1(
        _stability(),
        {
            "objective": primary.objective,
            "exact_search_max_depth": primary.exact_search_max_depth,
            "exact_search_max_cache_entries": (
                primary.exact_search_max_cache_entries
            ),
        },
        search_backend_id=PythonReferenceSearchBackend.descriptor.id,
    )


def _analysis_identity(role: str, profile: TraceAnalysisProfileV1) -> str:
    return canonical_sha256_v1({
        "schemaVersion": 1,
        "role": role,
        "traceAnalysisProfileHash": profile.sha256,
    })


def _primary_budget():
    return {
        "requested_samples": 192,
        "exact_allocation_limit": 128,
        "exact_search_max_remaining": 9,
        "maximum_sampling_attempts": 4_000,
        "exact_search_max_nodes": 80_000,
        "exact_search_max_seconds": 0.4,
        "exact_search_max_depth": 32,
        "exact_search_max_cache_entries": 100_000,
    }


def _reanalysis_budget():
    return {
        "requested_samples": 256,
        "exact_allocation_limit": 256,
        "exact_search_max_remaining": 9,
        "maximum_sampling_attempts": 6_000,
        "exact_search_max_nodes": 120_000,
        "exact_search_max_seconds": 0.8,
        "exact_search_max_depth": 32,
        "exact_search_max_cache_entries": 100_000,
    }
