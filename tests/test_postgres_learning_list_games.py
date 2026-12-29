from __future__ import annotations

import json
from datetime import UTC, datetime

from baloot_platform.storage.postgres_learning import PostgresLearningStore


class _SyntheticRow(dict[str, object]):
    def __init__(self, values: dict[str, object]) -> None:
        super().__init__(values)
        self.accessed: list[str] = []

    def __getitem__(self, key: str) -> object:
        self.accessed.append(key)
        return super().__getitem__(key)


def test_postgres_list_games_selects_only_its_projection_and_preserves_shape() -> None:
    store = object.__new__(PostgresLearningStore)
    captured: dict[str, object] = {}
    row = _SyntheticRow(
        {
            "game_hash": "a" * 64,
            "serial": "BAL-0001",
            "game_id": "game-1",
            "parent_game_hash": None,
            "bundle_hash": "b" * 64,
            "engine_version": "engine-v1",
            "state_hash": "c" * 64,
            "public_json": json.dumps(
                {
                    "contract": "sun",
                    "buyer": "north",
                    "roundNumber": 3,
                    "matchScore": [12, 8],
                }
            ),
            "status": "completed",
            "label": "synthetic",
            "created_at": datetime(2026, 1, 2, tzinfo=UTC),
        }
    )

    def fetch_rows(query: str, params: tuple[object, ...]) -> list[_SyntheticRow]:
        captured["query"] = query
        captured["params"] = params
        return [row]

    store._all = fetch_rows

    assert store.list_games(query="game", offset=4, limit=7) == [
        {
            "gameHash": "a" * 64,
            "serial": "BAL-0001",
            "gameId": "game-1",
            "parentGameHash": None,
            "bundleHash": "b" * 64,
            "engineVersion": "engine-v1",
            "stateHash": "c" * 64,
            "status": "completed",
            "label": "synthetic",
            "createdAt": "2026-01-02T00:00:00+00:00",
            "contract": "sun",
            "buyer": "north",
            "roundNumber": 3,
            "matchScore": [12, 8],
        }
    ]

    query = str(captured["query"])
    selected = query.split("FROM archived_games", 1)[0].removeprefix("SELECT ")
    assert tuple(column.strip() for column in selected.split(",")) == (
        "game_hash",
        "serial",
        "game_id",
        "parent_game_hash",
        "bundle_hash",
        "engine_version",
        "state_hash",
        "public_json",
        "status",
        "label",
        "created_at",
    )
    assert "trusted_payload" not in selected
    assert "*" not in selected
    assert set(row.accessed) == {
        "game_hash",
        "serial",
        "game_id",
        "parent_game_hash",
        "bundle_hash",
        "engine_version",
        "state_hash",
        "public_json",
        "status",
        "label",
        "created_at",
    }
    assert captured["params"] == ("game", "%game%", "%game%", "%game%", "%game%", 7, 4)
