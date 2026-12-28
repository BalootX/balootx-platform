from __future__ import annotations

from baloot_platform.sakka.models import SakkaRun
from baloot_platform.sakka.service import SakkaService


class _AuditService:
    def audit_decision(self, decision_id: str, *, deep: bool, force: bool) -> dict:
        return {
            "decisionId": decision_id,
            "forced": False,
            "expectedRegret": 0.0,
            "winProbabilityDrop": 0.0,
            "qualityScore": 100.0,
        }


class _AuditStore:
    def __init__(self) -> None:
        self.run = SakkaRun(
            run_id="RUN-1",
            room_id="ROOM-1",
            board_id="BOARD-1",
            subject_id="USR-A",
            comparison_key="comparison",
            status="completed",
            version=1,
            result={},
        )

    def get_run(self, run_id: str):
        return (self.run, b"payload")

    def get_run_audit(self, run_id: str):
        return None

    def actions(self, run_id: str):
        return [
            {"decisionId": "DEC-1", "sequence": 1},
            {"decisionId": "DEC-2", "sequence": 2},
        ]

    def put_run_audit(self, run_id: str, report: dict):
        return {**report, "auditHash": "a" * 64}

    def put_run(self, run: SakkaRun, payload: bytes) -> None:
        self.run = run

    def append_room_event(self, *args, **kwargs) -> None:
        return None


def test_sakka_audit_returns_bounded_partial_report() -> None:
    service = object.__new__(SakkaService)
    service.store = _AuditStore()
    service.audit_service = _AuditService()
    service.audit_maximum_seconds = 0.5
    ticks = iter((0.0, 0.0, 1.0, 1.0))
    service.monotonic = lambda: next(ticks)

    report = service.audit_run("RUN-1", subject_id="USR-A", maximum_decisions=2)

    assert report["budgetExhausted"] is True
    assert report["budgetSeconds"] == 0.5
    assert report["decisionCount"] == 1
    assert report["failedDecisionCount"] == 0
