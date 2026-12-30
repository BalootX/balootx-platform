from __future__ import annotations

from ortools.sat.python import cp_model

from baloot_platform.research.scenario_contracts import canonical_sha256


def _solve(model: cp_model.CpModel) -> cp_model.CpSolver:
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    assert solver.solve(model) == cp_model.OPTIMAL
    return solver


def _predicate(predicate_id: str, kind: str, arguments: dict) -> dict:
    return {
        "predicateId": predicate_id,
        "kind": kind,
        "version": 1,
        "hardness": "hard",
        "arguments": arguments,
    }


def _leaf(
    predicate_id: str,
    kind: str,
    arguments: dict,
    hardness: str = "hard",
) -> dict:
    return {
        "predicateId": predicate_id,
        "kind": kind,
        "version": 1,
        "hardness": hardness,
        "arguments": arguments,
    }


def _policy_templates() -> dict:
    result = {}
    for seed, seat in enumerate(("north", "west", "south", "east"), start=1):
        core = {
            "schemaVersion": 1,
            "seat": seat,
            "policyId": "fixed_action_map_v1",
            "version": "1.0.0",
            "seed": seed,
            "choices": [],
            "materialization": "seeded_legal_action_order_v1",
        }
        result[seat] = {key: value for key, value in core.items() if key != "seat"}
        result[seat]["profileHash"] = canonical_sha256(core)
    return result
