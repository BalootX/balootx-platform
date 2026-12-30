from __future__ import annotations

import sqlite3
from unittest.mock import patch

import pytest

from baloot_platform.storage.jobs import JobStore


@pytest.mark.parametrize(
    ("stale_owner", "stale_token"),
    [("expired-worker", None), ("current-worker", 1)],
)
def test_reclaimed_job_rejects_stale_worker_events(tmp_path, stale_owner, stale_token):
    store = JobStore(tmp_path / "jobs.sqlite3")
    store.create("video", {"seed": 7})
    with patch("baloot_platform.storage.jobs.time.time", return_value=100):
        store.claim("expired-worker", lease_seconds=1)
    with patch("baloot_platform.storage.jobs.time.time", return_value=102):
        reclaimed = store.claim("current-worker", lease_seconds=60)
    assert reclaimed["leaseOwner"] == "current-worker"
    assert reclaimed["attempts"] == 2
    events = store.events("video")

    store.update(
        "video", status="completed", progress=1.0,
        result={"video": "stale.mp4"}, worker_id=stale_owner,
        fencing_token=stale_token,
    )

    assert store.get("video") == reclaimed
    assert store.events("video") == events

    store.update(
        "video", status="completed", progress=1.0,
        result={"video": "current.mp4"}, worker_id="current-worker",
    )
    completed = store.get("video")
    assert completed["status"] == "completed"
    assert completed["result"] == {"video": "current.mp4"}
    assert completed["leaseOwner"] is None
    completed_events = store.events("video")
    assert completed_events[:-1] == events
    assert completed_events[-1]["type"] == "completed"
    assert completed_events[-1]["payload"] == {"progress": 1.0}


def test_job_update_and_event_roll_back_together(tmp_path):
    path = tmp_path / "jobs.sqlite3"
    store = JobStore(path)
    store.create("video", {})
    store.claim("worker")
    before = store.get("video")
    events = store.events("video")
    with sqlite3.connect(path) as connection:
        connection.execute("""
            CREATE TRIGGER reject_completion_event
            BEFORE INSERT ON job_events WHEN NEW.type='completed'
            BEGIN SELECT RAISE(ABORT, 'event write rejected'); END
        """)

    with pytest.raises(sqlite3.IntegrityError, match="event write rejected"):
        store.update("video", status="completed", worker_id="worker")

    assert store.get("video") == before
    assert store.events("video") == events


def test_job_store_create_idempotency_is_atomic_across_concurrent_stores(tmp_path):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    db_path = tmp_path / "concurrent-jobs.sqlite3"
    # Initialize schema once before concurrent store instances race.
    root_store = JobStore(db_path)

    workers = 12
    barrier = threading.Barrier(workers)

    def create_racing(idx: int) -> str:
        local_store = JobStore(db_path)
        barrier.wait(timeout=10)
        return local_store.create(
            f"race-job-{idx}",
            {"idx": idx},
            kind="video",
            tenant_id="tenant-a",
            idempotency_key="shared-key",
        )

    with ThreadPoolExecutor(max_workers=workers) as pool:
        returned_ids = list(pool.map(create_racing, range(workers)))

    assert len(set(returned_ids)) == 1
    winner_id = returned_ids[0]
    assert winner_id.startswith("race-job-")
    with sqlite3.connect(db_path) as conn:
        job_rows = conn.execute(
            "SELECT id FROM jobs WHERE tenant_id='tenant-a' AND kind='video' AND idempotency_key='shared-key'"
        ).fetchall()
        event_rows = conn.execute("SELECT job_id, type FROM job_events").fetchall()
    assert [row[0] for row in job_rows] == [winner_id]
    assert event_rows == [(winner_id, "queued")]

    # Same job_id + same idempotency key remains idempotent.
    assert (
        root_store.create(
            winner_id,
            {"idx": 999},
            kind="video",
            tenant_id="tenant-a",
            idempotency_key="shared-key",
        )
        == winner_id
    )
    # Same job_id + different idempotency key still fails on primary key conflict.
    with pytest.raises(sqlite3.IntegrityError):
        root_store.create(
            winner_id,
            {"idx": 1000},
            kind="video",
            tenant_id="tenant-a",
            idempotency_key="different-key",
        )
    # Different tenant or kind with the same idempotency key creates distinct jobs.
    other_tenant = root_store.create(
        "tenant-b-job",
        {"idx": 1},
        kind="video",
        tenant_id="tenant-b",
        idempotency_key="shared-key",
    )
    other_kind = root_store.create(
        "other-kind-job",
        {"idx": 2},
        kind="analysis",
        tenant_id="tenant-a",
        idempotency_key="shared-key",
    )
    assert other_tenant == "tenant-b-job"
    assert other_kind == "other-kind-job"

    # Empty idempotency key is treated as absent rather than colliding.
    empty_a = root_store.create("empty-a", {"x": 1}, idempotency_key="")
    empty_b = root_store.create("empty-b", {"x": 2}, idempotency_key="")
    assert empty_a == "empty-a" and empty_b == "empty-b"


def test_job_store_create_rolls_back_on_event_insert_failure(tmp_path):
    db_path = tmp_path / "create-rollback.sqlite3"
    store = JobStore(db_path)
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            CREATE TRIGGER reject_queued_event
            BEFORE INSERT ON job_events WHEN NEW.type='queued'
            BEGIN SELECT RAISE(ABORT, 'queued event rejected'); END
            """
        )

    with pytest.raises(sqlite3.IntegrityError, match="queued event rejected"):
        store.create("atomic-job", {"seed": 1}, idempotency_key="atomic-key")

    assert store.get("atomic-job") is None
    assert store.list_jobs() == []


def test_job_store_closes_connections_on_all_paths(tmp_path, monkeypatch):
    import baloot_platform.storage.jobs as jobs_module

    opened: list[sqlite3.Connection] = []
    real_connect = jobs_module.sqlite3.connect

    def tracking_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(jobs_module.sqlite3, "connect", tracking_connect)

    db_path = tmp_path / "close-all-paths.sqlite3"
    store = JobStore(db_path)
    assert store.create("job-1", {"x": 1}, idempotency_key="k1") == "job-1"
    assert store.create("job-2", {"x": 2}, idempotency_key="k1") == "job-1"
    with pytest.raises(sqlite3.IntegrityError):
        store.create("job-1", {"x": 3}, idempotency_key="k2")

    claimed = store.claim("worker-1")
    assert claimed is not None and claimed["jobId"] == "job-1"
    assert store.claim("worker-2") is None
    assert store.heartbeat("job-1", "worker-1", fencing_token=1) is True
    assert store.heartbeat("job-1", "wrong-worker", fencing_token=1) is False
    assert store.update("job-1", progress=0.5, worker_id="worker-1", fencing_token=1) is True
    assert store.update("job-1", progress=0.9, worker_id="wrong-worker", fencing_token=1) is False
    assert store.request_cancel("job-1") is True
    assert store.cancelled("job-1") is True
    assert store.get("job-1") is not None
    assert store.get("missing") is None
    assert len(store.list_jobs()) == 1
    assert len(store.events("job-1")) >= 3
    assert store.update("job-1", status="completed", worker_id="worker-1", fencing_token=1) is True
    assert store.request_cancel("job-1") is False

    # Direct _connect context manager closes both on normal exit and exception exit.
    with store._connect() as direct_conn:
        direct_conn.execute("SELECT 1").fetchone()
    with pytest.raises(RuntimeError, match="boom"), store._connect() as failing_conn:
        failing_conn.execute("BEGIN IMMEDIATE")
        failing_conn.execute(
            "INSERT INTO jobs(id,status,progress,request_json) VALUES('rolled-back','queued',0,'{}')"
        )
        raise RuntimeError("boom")
    assert store.get("rolled-back") is None

    assert len(opened) >= 18
    for conn in opened:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            conn.execute("SELECT 1")

    db_path.rename(tmp_path / "renamed-closed.sqlite3")
