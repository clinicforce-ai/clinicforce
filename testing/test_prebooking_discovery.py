"""Synthetic Stedi discovery for an unsaved prospective patient."""

import asyncio
import os
from copy import deepcopy
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI

from app.api.routers import staff
from app.api.routers.staff_flow import staff_prebooking_discovery
from app.api.schemas.prebooking import PrebookingDiscoveryResponse
from app.insurance import prebooking_discovery
from test_visit_estimate import payload


def _item(member: str = "SYNTHETIC-1", payer_id: str = "EXAMPLE") -> dict:
    row = payload()
    row["subscriber"]["memberId"] = member
    row["planDateInformation"] = {"planBegin": "20260101"}
    row["payer"] = {"name": "Example Health", "payorIdentification": payer_id}
    return row


def _details(member_id: str = "", discovery_id: str | None = None) -> dict:
    return {"given_name": "Pat", "family_name": "Example", "birth_date": "1980-01-01",
            "member_id": member_id, "service_date": "2026-12-10", "discovery_id": discovery_id}


def _transport(items: list[dict], *, pending: bool = False):
    calls = []
    def send(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if "insurance-discovery" in request.url.path:
            if pending and request.method == "POST":
                return httpx.Response(202, json={"status": "PENDING", "discoveryId": "synthetic-id"})
            return httpx.Response(200, json={"status": "COMPLETE", "discoveryId": "synthetic-id",
                                              "coveragesFound": len(items), "items": items})
        if "payers/search" in request.url.path:
            return httpx.Response(200, json={"items": [{"payer": {
                "stediId": "EXAMPLE", "primaryPayerId": "EXAMPLE", "displayName": "Example Health",
                "transactionSupport": {"eligibilityCheck": "SUPPORTED"},
                "coverageTypes": ["medical"]}}]})
        raise AssertionError(request.url)
    return httpx.MockTransport(send), calls


def test_name_and_birth_date_find_one_active_payer_and_member_without_ecw():
    transport, calls = _transport([_item()])
    found = asyncio.run(prebooking_discovery.lookup(_details(), "1234567893", "synthetic-key",
                                                     transport=transport))
    assert found["status"] == "matched"
    assert found["payer_id"] == "EXAMPLE"
    assert found["member_id"] == "SYNTHETIC-1"
    assert found["relationship"] == "self"
    assert len([call for call in calls if call[0] == "POST"]) == 1


def test_wrong_card_member_or_multiple_active_policies_are_not_auto_selected():
    transport, _ = _transport([_item()])
    wrong = asyncio.run(prebooking_discovery.lookup(_details("OTHER"), "1234567893", "synthetic-key",
                                                     transport=transport))
    assert wrong["status"] == "no_match"
    second = deepcopy(_item("SYNTHETIC-2", "OTHER-PAYER"))
    second["payer"] = {"name": "Other Health", "payorIdentification": "OTHER-PAYER"}
    transport, _ = _transport([_item(), second])
    multiple = asyncio.run(prebooking_discovery.lookup(_details(), "1234567893", "synthetic-key",
                                                        transport=transport))
    assert multiple["status"] == "multiple"
    assert "member_id" not in multiple


def test_dependent_discovery_fills_policyholder_for_followup_inquiry():
    dependent = _item("FAMILY-1")
    dependent["subscriber"] = {"firstName": "Parent", "lastName": "Example",
                               "dateOfBirth": "19500101", "memberId": "FAMILY-1"}
    dependent["dependent"] = {"firstName": "Pat", "lastName": "Example",
                              "dateOfBirth": "19800101", "relationToSubscriberCode": "19"}
    transport, _ = _transport([dependent])
    found = asyncio.run(prebooking_discovery.lookup(_details(), "1234567893", "synthetic-key",
                                                     transport=transport))
    assert found["status"] == "matched"
    assert found["relationship"] == "dependent"
    assert found["member_id"] == "FAMILY-1"
    assert found["subscriber_given_name"] == "Parent"
    assert found["subscriber_birth_date"] == "1950-01-01"


def test_dependent_discovery_keeps_member_and_policyholder_name_without_holder_dob():
    dependent = _item("FAMILY-1")
    dependent["subscriber"] = {"firstName": "Parent", "lastName": "Example",
                               "memberId": "FAMILY-1"}
    dependent["dependent"] = {"firstName": "Pat", "lastName": "Example",
                              "dateOfBirth": "19800101", "relationToSubscriberCode": "19"}
    transport, _ = _transport([dependent])
    found = asyncio.run(prebooking_discovery.lookup(_details(), "1234567893", "synthetic-key",
                                                     transport=transport))
    assert found["status"] == "matched"
    assert found["relationship"] == "dependent"
    assert found["member_id"] == "FAMILY-1"
    assert found["subscriber_given_name"] == "Parent"
    assert found["subscriber_family_name"] == "Example"
    assert found["subscriber_birth_date"] is None


def test_pending_discovery_resumes_without_second_paid_submission():
    transport, calls = _transport([_item()], pending=True)
    pending = asyncio.run(prebooking_discovery.lookup(_details(), "1234567893", "synthetic-key",
                                                       transport=transport))
    assert pending["status"] == "pending"
    found = asyncio.run(prebooking_discovery.lookup(_details(discovery_id=pending["discovery_id"]),
                                                     "1234567893", "synthetic-key", transport=transport))
    assert found["status"] == "matched"
    assert len([call for call in calls if call[0] == "POST"]) == 1


def test_unsaved_discovery_route_requires_demographics_and_returns_no_store_match():
    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://test", headers={"Origin": "http://test"}) as client:
            with patch.object(staff, "require_staff", AsyncMock(return_value={
                    "practice_id": "clinic", "practice_name": "Example Clinic"})), \
                 patch.object(staff_prebooking_discovery, "today", return_value="2026-12-10"), \
                 patch.object(staff_prebooking_discovery, "configuration", return_value=({"npi": "1234567893"}, [])), \
                 patch.object(staff_prebooking_discovery.stedi_financial, "credentials", return_value="synthetic-key"), \
                 patch.object(staff_prebooking_discovery.prebooking_discovery, "lookup",
                              AsyncMock(return_value={"status": "matched", "message": "One active policy matched.",
                                  "payer_id": "EXAMPLE", "payer_name": "Example Health",
                                  "member_id": "SYNTHETIC-1", "relationship": "self"})) as lookup, \
                 patch.dict(os.environ, {"STEDI_EXECUTION_MODE": "commercial_pilot",
                                        "STEDI_LIVE_ELIGIBILITY_ENABLED": "true"}):
                missing = await client.post("/api/staff/prebooking-estimate/discover", json={
                    "birth_date": "1980-01-01"})
                reply = await client.post("/api/staff/prebooking-estimate/discover", json={
                    "given_name": "Pat", "family_name": "Example", "birth_date": "1980-01-01"})
        assert missing.status_code == 422
        assert reply.status_code == 200, reply.text
        assert reply.headers["cache-control"] == "no-store"
        PrebookingDiscoveryResponse.model_validate(reply.json())
        assert lookup.await_count == 1
        assert lookup.await_args.args[0]["member_id"] == ""
    asyncio.run(run())
