import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from app.api.routers import patient_prebooking
from app.api.settings import PUBLIC_BASE_URL
from app.insurance import prebooking_cash, prebooking_collection, prebooking_ecw, prebooking_good_faith, prebooking_recovery


def test_retry_honors_payer_followup_and_does_not_repeat_an_uncertain_submission():
    details = {"given_name": "Casey", "family_name": "Example", "birth_date": "1980-01-01"}
    payer = {"stediId": "SYNTHETIC"}
    provider = {"npi": "1234567893"}
    unavailable = {"outcome": "unavailable", "http_status": 504}
    client = SimpleNamespace(check=AsyncMock(return_value=unavailable))
    assert asyncio.run(prebooking_recovery.check(client, details, payer, provider, None, [], retry=True)) == unavailable
    assert client.check.await_count == 1
    assert not prebooking_recovery._retryable({"http_status": 429, "payload": {
        "errors": [{"code": "42", "followupAction": "Resubmission Not Allowed"}]}})
    assert prebooking_recovery._retryable({"http_status": 429, "payload": {
        "errors": [{"code": "42", "followupAction": "Resubmission Allowed"}]}})


def test_self_pay_and_insured_deposit_use_different_decisions(monkeypatch):
    schedule = {"id": "cash", "filename": "Synthetic cash schedule", "effective_from": "2026-01-01",
                "rows": [{"code": "99213", "cash_cents": 15000}]}
    monkeypatch.setattr(prebooking_cash.practice_prices, "current", lambda *_: schedule)
    selected = [{"id": "office", "code": "99213", "units": 1}]
    base = {"collection": {"amount_cents": None}, "coverage": {"status": "needs_review"}}
    payer = {"displayName": "Example Commercial"}
    assert prebooking_cash.finalize(base, "clinic", payer, "2027-01-15", selected)["collection"]["decision"] == "deposit"
    chosen = prebooking_cash.finalize({**base, "payment_preference": "self_pay"},
                                     "clinic", payer, "2027-01-15", selected)
    assert chosen["collection"]["decision"] == "self_pay"
    assert chosen["self_pay_items"] == [{"code": "99213", "units": 1, "amount_cents": 15000}]
    protected = prebooking_cash.finalize({**base, "payment_preference": "self_pay", "qmb_protected": True},
                                        "clinic", payer, "2027-01-15", selected)
    assert protected["collection"]["amount_cents"] == 0


def test_payer_policy_overrides_cash_reference_for_insurance(monkeypatch):
    monkeypatch.setattr(prebooking_collection, "configured_policy",
                        lambda *_: {"mode": "collect_verified_copay"})
    deposit = AsyncMock()
    monkeypatch.setattr(prebooking_cash, "deposit_quote", deposit)
    decision = prebooking_cash.finalize({"collection": {"amount_cents": None}},
        "clinic", {"stediId": "EXAMPLE", "displayName": "Example Health"}, "2027-01-15",
        [{"code": "99213", "units": 1}])
    assert decision["collection"]["amount_cents"] == 0
    deposit.assert_not_called()


def test_good_faith_estimate_requires_the_organization_and_service_location(monkeypatch):
    monkeypatch.setattr(prebooking_good_faith.ecw_backend, "configured", lambda: True)
    monkeypatch.setattr(prebooking_good_faith.commercial_store, "list_networks", lambda *_: [
        {"status": "verified", "place_of_service": "11", "location_id": "synthetic-office",
         "billing_npi": "1234567893", "organization_name": "Example Clinic", "tin": "12-3456789"}])
    monkeypatch.setattr(prebooking_good_faith, "_location", AsyncMock(return_value={
        "address": {"line": ["100 Example St"], "city": "Example", "state": "TX", "postalCode": "75000"},
        "telecom": [{"system": "phone", "value": "800-555-0142"}],
    }))
    organization = AsyncMock(return_value=True)
    monkeypatch.setattr(prebooking_good_faith, "_organizational_npi", organization)
    args = ({"id": "clinic", "npi": "1234567893"},
            SimpleNamespace(given_name="Casey", family_name="Example", birth_date="1980-01-01"),
            "2027-01-15", "Office visit", [{"code": "99213", "amount_cents": 15000, "units": 1}], 15000)
    written = asyncio.run(prebooking_good_faith.estimate(*args))
    assert written["organization"] == "Example Clinic" and written["service_date"] == "2027-01-15"
    organization.return_value = False
    assert asyncio.run(prebooking_good_faith.estimate(*args)) is None


def test_patient_route_owns_plan_and_returns_only_the_decision(monkeypatch):
    async def run():
        profile = SimpleNamespace(patient_id="patient", given_name="Casey", family_name="Example", birth_date="1980-01-01")
        session = AsyncMock(return_value=profile)
        monkeypatch.setattr(patient_prebooking, "_profile", session)
        monkeypatch.setattr(patient_prebooking, "_linked_card", lambda *_: {})
        monkeypatch.setattr(patient_prebooking.clinic_store, "get_public_clinic",
                            lambda _: {"id": "clinic", "name": "Example Clinic"})
        monkeypatch.setattr(patient_prebooking.clinic_store, "allow_action", lambda *_: True)
        monkeypatch.setattr(patient_prebooking, "plan", lambda *_: {
            "groups": [{"codes": [{"code": "99213", "selected_by_default": True, "default_units": 1}]}],
            "planning": {"source": "office_baseline"},
        })
        decide = AsyncMock(return_value=JSONResponse({"collection": {"amount_cents": 3000, "decision": "partial"},
                                                      "patient_registration": {"member_id": "PRIVATE"}}))
        monkeypatch.setattr(patient_prebooking, "estimate_prebooking", decide)
        app = FastAPI()
        app.include_router(patient_prebooking.router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Origin": PUBLIC_BASE_URL}) as client:
            route = "/api/patient/prebooking/check"
            body = {"clinic_npi": "1234567893", "reason": "Office visit"}
            result = await client.post(route, json={**body, "insurer": "Example", "member_id": "SYNTHETIC"})
            assert result.status_code == 200, result.text
            assert result.json()["amount_cents"] == 3000
            assert "PRIVATE" not in result.text and result.headers["cache-control"] == "no-store"
            value, actor = decide.await_args.args
            assert value.given_name == "Casey" and value.selected_services[0].code == "99213"
            assert value.service_date is None and value.payment_preference == "insurance"
            assert value.subscriber_given_name == "" and value.relationship == "self"
            assert actor["patient_self_service"] is True
    asyncio.run(run())



def test_ecw_member_and_birth_date_recover_the_bound_policyholder(monkeypatch):
    ecw = prebooking_ecw.ecw_backend
    monkeypatch.setattr(ecw, "configured", lambda: True)
    monkeypatch.setattr(ecw, "settings", lambda: ("synthetic-client", "https://ecw.example.invalid"))
    access = AsyncMock(return_value="synthetic-token")
    monkeypatch.setattr(ecw, "_access_token", access)
    monkeypatch.setattr(ecw, "_read", AsyncMock(side_effect=[
        {"id": "child", "resourceType": "Patient", "birthDate": "1980-01-01",
         "name": [{"given": ["Pat"], "family": "Example"}]},
        {"id": "parent", "resourceType": "RelatedPerson", "birthDate": "1950-01-01",
         "patient": {"reference": "Patient/child"},
         "name": [{"given": ["Sam"], "family": "Example"}]},
    ]))
    monkeypatch.setattr(ecw, "_search", AsyncMock(return_value=[
        {"id": "policy", "status": "active", "subscriberId": "MEM123",
         "beneficiary": {"reference": "Patient/child"},
         "subscriber": {"reference": "RelatedPerson/parent"},
         "relationship": {"coding": [{"code": "child"}]},
         "payor": [{"display": "Example Health"}]},
    ]))
    linked = {"id": "clinic-patient", "ecw_patient_id": "child", "given_name": "Pat", "family_name": "Example"}
    rows = [linked]

    def lookup(query, params):
        assert params == ("clinic", "1980-01-01", "mem123")
        assert "i.practice_id = p.practice_id" in query and "p.identity_status = 'confirmed'" in query
        return SimpleNamespace(fetchall=lambda: rows)

    monkeypatch.setattr(prebooking_ecw.staff_store, "_connection",
                        lambda: nullcontext(SimpleNamespace(execute=lookup)))
    values = {"member_id": "MEM123", "birth_date": "1980-01-01"}
    details = asyncio.run(prebooking_ecw.policy("clinic", values, "2026-12-17"))
    assert details["given_name"] == "Pat"
    assert details["relationship"] == "dependent"
    assert details["subscriber_given_name"] == "Sam"
    assert details["source"] == {"_patient_id": "child", "coverage_id": "policy"}

    rows.append({**linked, "ecw_patient_id": "another-patient"})
    assert asyncio.run(prebooking_ecw.policy("clinic", values, "2026-12-17")) is None
    assert access.await_count == 1
