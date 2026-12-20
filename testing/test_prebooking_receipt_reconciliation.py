"""Eligibility receipt reconciliation never broadens the failed submission's scope."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.insurance import prebooking_runtime, prebooking_transaction_lookup, prebooking_transactions
from app.insurance.stedi_request_scope import same_request


BODY = {"payerId": "SYNTHETIC", "provider": {"npi": "1234567893"},
        "subscriber": {"memberId": "SYNTHETIC-MEMBER", "dateOfBirth": "1980-01-01"},
        "encounter": {"services": [{"system": "STC", "value": "30"}]}}


@pytest.mark.parametrize("before", [True, False])
def test_reconciliation_requires_manager_receipt_after_this_reservation(monkeypatch, before):
    reserved_at = datetime.now(timezone.utc) - timedelta(seconds=20)
    submitted = reserved_at + timedelta(seconds=-5 if before else 5)
    receipt = "ec_synthetic-one"
    paths = []

    def gateway(request):
        paths.append(request.url.path)
        if request.url.path.endswith("/eligibility-checks"):
            return httpx.Response(200, json={"items": [{"id": receipt, "provider": BODY["provider"],
                "submittedAt": submitted.isoformat(), "subscriberMemberId": BODY["subscriber"]["memberId"],
                "subscriberDateOfBirth": BODY["subscriber"]["dateOfBirth"]}]})
        if request.url.path.endswith("/request"):
            return httpx.Response(200, json={"document": BODY})
        return httpx.Response(200, json={"document": {"id": receipt, "plans": []}})

    original = httpx.AsyncClient
    monkeypatch.setattr(prebooking_transaction_lookup.httpx, "AsyncClient",
        lambda **kwargs: original(transport=httpx.MockTransport(gateway), **kwargs))
    client = SimpleNamespace(settings=SimpleNamespace(mode="production", api_key="synthetic"), transport=None)
    result = asyncio.run(prebooking_transaction_lookup.reconcile(client, BODY, reserved_at=reserved_at.isoformat()))
    if before:
        assert result is None and len(paths) == 1
    else:
        assert result["submission_state"] == "reconciled" and result["payload"]["id"] == receipt
        assert len(paths) == 3


def test_interrupted_journal_passes_original_reservation_time_to_read_only_lookup():
    async def run():
        execution = prebooking_runtime.Execution({})
        token = prebooking_runtime.current.set(execution)
        try:
            interrupted = AsyncMock(side_effect=asyncio.CancelledError)
            with pytest.raises(asyncio.CancelledError):
                await prebooking_transactions.recorded("eligibility", BODY, interrupted)
            stored, = execution.transaction_receipts.values()
            original_time = stored["_reserved_at"]
            lookup = AsyncMock(return_value={"outcome": "complete", "submission_state": "reconciled"})
            submit = AsyncMock()
            result = await prebooking_transactions.recorded("eligibility", BODY, submit, reconcile=lookup)
            assert result["outcome"] == "complete"
            lookup.assert_awaited_once_with(original_time)
            submit.assert_not_awaited()
        finally:
            prebooking_runtime.current.reset(token)
    asyncio.run(run())


def test_explicit_practitioner_and_subscriber_qualifiers_must_match():
    provider = {**BODY["provider"], "name": {"person": {"firstName": "Synthetic", "lastName": "Doctor"}}}
    original = {**BODY, "provider": provider}
    requested = {**BODY, "provider": {**provider, "name": {"person": {"firstName": "Different", "lastName": "Doctor"}}}}
    assert not same_request(original, requested)
    subscriber = {**BODY["subscriber"], "name": {"person": {"firstName": "Pat", "lastName": "Example", "suffix": "JR"}}}
    original = {**BODY, "subscriber": subscriber}
    requested = {**BODY, "subscriber": {**subscriber, "name": {"person": {"firstName": "Pat", "lastName": "Example", "suffix": "SR"}}}}
    assert not same_request(original, requested)


# Reuse the existing disposable PostgreSQL schema fixture for the real journal.
from testing.test_prebooking_recovery_jobs import isolated


def test_original_reservation_survives_reclaimed_database_job(isolated):
    from app.core import patient_store, prebooking_recovery_store as store

    job, created = store.reserve({"birth_date": "1980-01-01"},
        {"practice_id": "fixture", "id": "fixture", "practice_name": "Example"}, "receipt-reconciliation")
    assert created

    async def run():
        token = prebooking_runtime.current.set(prebooking_runtime.Execution({}, job_id=job["id"]))
        try:
            with pytest.raises(asyncio.CancelledError):
                await prebooking_transactions.recorded("eligibility", BODY, AsyncMock(side_effect=asyncio.CancelledError))
        finally:
            prebooking_runtime.current.reset(token)
        with patient_store._connection() as db:
            reservation = db.execute("SELECT reply FROM prebooking_recovery_transactions WHERE job_id=%s", (job["id"],)).fetchone()["reply"]
            db.execute("UPDATE prebooking_recovery_jobs SET lease_until=now() WHERE id=%s", (job["id"],))
        assert reservation["_reserved_at"]
        resumed = store.claim()
        assert resumed["id"] == job["id"] and resumed["attempts"] == 2
        lookup = AsyncMock(return_value={"outcome": "complete", "submission_state": "reconciled", "payload": {"id": "ec_fixture"}})
        duplicate = AsyncMock()
        token = prebooking_runtime.current.set(prebooking_runtime.Execution({}, job_id=resumed["id"]))
        try:
            reply = await prebooking_transactions.recorded("eligibility", BODY, duplicate, reconcile=lookup)
        finally:
            prebooking_runtime.current.reset(token)
        assert reply["payload"]["id"] == "ec_fixture"
        lookup.assert_awaited_once_with(reservation["_reserved_at"])
        duplicate.assert_not_awaited()
    asyncio.run(run())


def test_stedi_server_failure_without_payer_receipt_requires_reconciliation():
    from app.insurance import prebooking_recovery, stedi

    async def run():
        client = stedi.Client(stedi.Settings("production", "synthetic"), transport=httpx.MockTransport(
            lambda request: httpx.Response(503, json={"message": "Synthetic gateway unavailable"})))
        reply = await client.check(BODY)
        assert reply["submission_state"] == "uncertain"
        assert not prebooking_recovery._retryable(reply)
    asyncio.run(run())
