"""An expired recovery lease cannot publish an obsolete arrival decision."""
import asyncio
import json
from unittest.mock import AsyncMock, Mock

from fastapi.responses import JSONResponse

from app.api.routers.staff_flow import staff_prebooking
from app.api.services import prebooking_jobs
from app.core import prebooking_card_resume_store


def test_stale_worker_returns_pending_without_finishing_card_continuation(monkeypatch):
    monkeypatch.setattr(staff_prebooking, "execute_prebooking", AsyncMock(return_value=JSONResponse({
        "coverage": {"status": "active_today"}, "collection": {"amount_cents": 6000, "decision": "partial"}})))
    monkeypatch.setattr(prebooking_jobs.store, "finish", Mock(return_value=False))
    card_finish = Mock()
    monkeypatch.setattr(prebooking_card_resume_store, "finish", card_finish)

    job = {"id": "job", "attempts": 1, "inputs": {"birth_date": "1980-01-01"},
           "actor": {"id": "staff", "practice_id": "clinic", "practice_name": "Clinic",
                     "prebooking_resume_link": "card-upload"}}
    body = json.loads(asyncio.run(prebooking_jobs._execute(job)).body)
    assert body["recovery_pending"] is True
    assert body["recovery_job_id"] == job["id"]
    assert body["collection"]["amount_cents"] is None
    card_finish.assert_not_called()
