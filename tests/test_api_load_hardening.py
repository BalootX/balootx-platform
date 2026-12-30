from __future__ import annotations

import asyncio
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from service_test_client import OperatorClient

from baloot_platform.service import api
from baloot_platform.storage.jobs import JobStore
from scripts import migrate_postgres


class _StreamRequest:
    headers: dict[str, str] = {}

    async def is_disconnected(self) -> bool:
        return False


@pytest.mark.parametrize(
    ("endpoint", "getter", "events"),
    [
        (api.stream_research_run_events, "get_run", "events"),
        (
            api.stream_comparison_campaign_events,
            "get_comparison_campaign",
            "comparison_campaign_events",
        ),
        (api.stream_foundry_render_batch_events, "render_get", "render_events"),
    ],
)
def test_sse_store_reads_run_off_event_loop(
    endpoint, getter: str, events: str, monkeypatch
) -> None:
    release = threading.Event()
    calls = {"get": 0}

    def slow_get(*_args):
        calls["get"] += 1
        assert threading.current_thread() is not threading.main_thread()
        assert release.wait(2)
        return {"status": "running" if calls["get"] == 1 else "completed"}

    def slow_events(*_args):
        assert threading.current_thread() is not threading.main_thread()
        assert release.wait(2)
        return []

    monkeypatch.setattr(api, "_require_trusted", lambda _request: None)
    request = _StreamRequest()
    if getter == "render_get":
        monkeypatch.setattr(api.RENDER_BATCHES, "get", slow_get)
        monkeypatch.setattr(api.RENDER_BATCHES, "events", slow_events)
        identifier = "job-1"
    elif getter == "get_run":
        monkeypatch.setattr(api.RESEARCH, "get_run", slow_get)
        monkeypatch.setattr(api.RESEARCH, "events", slow_events)
        identifier = "run-1"
    else:
        monkeypatch.setattr(api.RESEARCH, "get_comparison_campaign", slow_get)
        monkeypatch.setattr(api.RESEARCH, "comparison_campaign_events", slow_events)
        identifier = "campaign-1"

    async def build_response():
        task = asyncio.create_task(endpoint(identifier, request))
        await asyncio.sleep(0.02)
        release.set()
        response = await asyncio.wait_for(task, timeout=1)
        release.clear()
        return response

    response = asyncio.run(build_response())

    async def consume() -> list[bytes]:
        return [item async for item in response.body_iterator]

    async def prove_loop_progress() -> list[bytes]:
        task = asyncio.create_task(consume())
        await asyncio.sleep(0.02)
        release.set()
        return await asyncio.wait_for(task, timeout=1)

    assert asyncio.run(prove_loop_progress()) == []


def test_heavy_compute_admission_releases_on_exception_and_cancellation(monkeypatch):
    admission = threading.BoundedSemaphore(1)
    monkeypatch.setattr(api, "_HEAVY_COMPUTE_ADMISSION", admission)

    async def failing(request):
        del request
        raise RuntimeError("synthetic failure")

    guarded_failure = api._admit_heavy_compute(failing)
    with pytest.raises(RuntimeError, match="synthetic failure"):
        asyncio.run(guarded_failure(request=object()))
    assert admission.acquire(blocking=False)
    admission.release()

    async def blocked(request):
        del request
        await asyncio.Event().wait()

    guarded_blocked = api._admit_heavy_compute(blocked)

    async def cancel_and_check() -> None:
        task = asyncio.create_task(guarded_blocked(request=object()))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert admission.acquire(blocking=False)
        admission.release()

    asyncio.run(cancel_and_check())


def test_heavy_compute_direct_calls_work_without_fastapi_request(monkeypatch) -> None:
    admission = threading.BoundedSemaphore(1)
    monkeypatch.setattr(api, "_HEAVY_COMPUTE_ADMISSION", admission)
    monkeypatch.setattr(
        api,
        "LEARNING_STORE",
        SimpleNamespace(get_game=lambda _identifier: None, get_decision=lambda _decision_id: None),
    )

    fake_request = SimpleNamespace(state=SimpleNamespace(role="anonymous", access_claims=None))
    cases = [
        (lambda: api.audit_history_game("MISSING-GAME", api.ReplayAuditRequest()), 404),
        (
            lambda: api.reanalyze_history_decision(
                "MISSING-DEC", api.ReanalysisRequest(), fake_request
            ),
            404,
        ),
        (
            lambda: api.explain_history_decision(
                "MISSING-DEC", api.DecisionAuditRequest(), fake_request
            ),
            404,
        ),
        (
            lambda: api.run_analysis(api.AnalysisRequest(state={}), fake_request),
            403,
        ),
    ]

    for call, expected_status in cases:
        with pytest.raises(HTTPException) as error:
            call()
        assert error.value.status_code == expected_status
        assert admission.acquire(blocking=False)
        admission.release()

    admission.acquire()
    try:
        for call, _expected_status in cases:
            with pytest.raises(HTTPException) as exhausted:
                call()
            assert exhausted.value.status_code == 503
            assert exhausted.value.headers == {"Retry-After": "1"}
    finally:
        admission.release()

    @api._admit_heavy_compute
    async def async_without_request(value: str, request=None) -> str:
        assert request is None
        return value

    assert asyncio.run(async_without_request("ok")) == "ok"
    assert admission.acquire(blocking=False)
    admission.release()


def test_heavy_compute_http_endpoints_enforce_503_and_release_on_error(monkeypatch) -> None:
    admission = threading.BoundedSemaphore(1)
    monkeypatch.setattr(api, "_HEAVY_COMPUTE_ADMISSION", admission)
    monkeypatch.setattr(
        api,
        "LEARNING_STORE",
        SimpleNamespace(get_game=lambda _identifier: None, get_decision=lambda _decision_id: None),
    )
    monkeypatch.setattr(api, "_trusted_authorized", lambda _request: False)

    client = OperatorClient(api.app)
    endpoints = [
        ("/api/v1/history/games/MISSING-GAME:audit", {}, 404),
        ("/api/v1/history/decisions/MISSING-DEC:reanalyze", {}, 404),
        ("/api/v1/history/decisions/MISSING-DEC:explain", {}, 404),
        ("/api/v1/analyses", {"state": {}}, 403),
    ]

    admission.acquire()
    try:
        for path, payload, _expected_status in endpoints:
            response = client.post(path, json=payload)
            assert response.status_code == 503
            assert response.headers["retry-after"] == "1"
    finally:
        admission.release()

    for path, payload, expected_status in endpoints:
        response = client.post(path, json=payload)
        assert response.status_code == expected_status
        assert admission.acquire(blocking=False)
        admission.release()


def test_sqlite_api_load_indexes_use_id_on_fresh_and_upgraded_databases(
    tmp_path: Path, root: Path
) -> None:
    sqlite_migrations = sorted((root / "migrations/sqlite").glob("*.sql"))
    assert sqlite_migrations

    fresh = sqlite3.connect(tmp_path / "fresh.sqlite3")
    fresh.executescript(
        """
        CREATE TABLE jobs(
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, status TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE job_events(
            id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL
        );
        """
    )
    for migration in sqlite_migrations:
        fresh.executescript(migration.read_text())
    assert {row[1] for row in fresh.execute("PRAGMA index_list(jobs)")} >= {
        "jobs_list_idx"
    }
    assert {row[1] for row in fresh.execute("PRAGMA index_list(job_events)")} >= {
        "job_events_job_idx"
    }
    fresh.close()

    upgraded_path = tmp_path / "upgraded.sqlite3"
    upgraded = sqlite3.connect(upgraded_path)
    upgraded.executescript(
        """
        CREATE TABLE jobs(
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL DEFAULT 'default',
            kind TEXT NOT NULL DEFAULT 'video', status TEXT NOT NULL,
            priority INTEGER NOT NULL DEFAULT 100, progress REAL NOT NULL,
            request_json TEXT NOT NULL, created_at TEXT, updated_at TEXT
        );
        CREATE TABLE job_events(
            id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL,
            type TEXT NOT NULL, payload_json TEXT NOT NULL, created_at TEXT
        );
        """
    )
    upgraded.close()
    JobStore(upgraded_path)
    with sqlite3.connect(upgraded_path) as conn:
        for migration in sqlite_migrations:
            conn.executescript(migration.read_text())
        assert {row[1] for row in conn.execute("PRAGMA index_list(jobs)")} >= {
            "jobs_list_idx"
        }


def test_postgres_api_load_migration_uses_job_id_and_is_runner_valid(root: Path) -> None:
    source = (root / "migrations/036_api_load_indexes.sql").read_bytes()
    sql = migrate_postgres._migration_sql(source, "036_api_load_indexes.sql")
    assert "ON jobs(tenant_id, status, created_at DESC, job_id DESC)" in sql
    assert "ON job_events(job_id, id)" in sql
    assert sql.count("CREATE INDEX IF NOT EXISTS") == 2
