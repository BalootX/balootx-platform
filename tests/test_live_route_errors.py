from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from baloot_platform.service.routes.live import build_live_router


class EmptyStore:
    def get(self, identifier):
        return None


class FakeTickets:
    def consume(self, ticket, *, room_id):
        return SimpleNamespace(subject_id="USR-1")


class FakeIdentities:
    def resolve_subject(self, subject_id):
        return SimpleNamespace(subject_id=subject_id)


class FakeService:
    store = EmptyStore()


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(build_live_router(FakeService(), FakeIdentities(), object(), FakeTickets()))
    return TestClient(app)


def test_live_websocket_rejects_bad_since_as_client_error():
    with _client() as client:
        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect("/api/v1/live/rooms/unknown/events?ticket=t&since=bad"):
                pass
    assert exc.value.code == 4400


def test_live_websocket_rejects_unknown_room_as_client_error():
    with _client() as client:
        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect("/api/v1/live/rooms/unknown/events?ticket=t&since=0"):
                pass
    assert exc.value.code == 4404
