"""Reproduce the earlier Aetna header echo, separate copay cap and live route."""
import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock

import httpx
import pytest

from app.insurance import commercial, prebooking, prebooking_aetna_snapshot, stedi, visit_estimate
from app.insurance.stedi_benefits.terms import copay_limit_relation
from test_prebooking_financial_agent import (DAY, MEMBER, NPI, OFFICE, PAYER, PERSON, PRACTICE,
                                            REQUEST, fixture_app, payer_response)
from app.api.routers.commercial_flow import commercial_previsit_pricing
from app.api.routers.staff_flow import staff_prebooking_pricing

VISIT = "2026-12-18"
LINE = {"id": "office", "code": "99213", "units": 1}
DETAILS = {**PERSON, "reason": "Office visit", "relationship": "self", "_prebooking_aetna_office_scope": True}


def _response():
    payload = payer_response("98")
    payload["plans"][0].pop("name")
    payload["subscriber"]["dates"] = {"service": {"start": DAY},
        "plan": {"start": "2026-01-01", "end": "2026-12-31"}}
    benefits = payload["plans"][0]["benefits"]
    for status in benefits["statuses"]:
        status.pop("dates", None)
        status["planCoverageDescription"] = "Aetna Commercial EPO"
    def term(service, level, **fields):
        return {"service": {"system": "STC", "value": service}, "coverageLevel": level,
                "network": {"indicator": "IN_NETWORK"}, **fields}
    office = {"placesOfService": [{"code": "11"}]}
    benefits["coPayment"] = [term("98", "EMPLOYEE_AND_SPOUSE", amount="25", **office, messages=[
        "All Other In-Network Providers", "Specialist Visit or Evaluation,COPAY NOT INCLUDED IN OOP"]),
        term("98", "EMPLOYEE_AND_SPOUSE", amount="15", **office, messages=["Primary Care Visit or Evaluation"])]
    benefits["coInsurance"] = [term("98", "EMPLOYEE_AND_SPOUSE", percent="0", **office,
        messages=["Specialist Visit or Evaluation", "Primary Care Visit or Evaluation"])]
    benefits["deductible"] = [term("30", level, amount=amount, timePeriod=period) for level, amount, period in
        [("INDIVIDUAL", "250", "CALENDAR_YEAR"), ("INDIVIDUAL", "0", "REMAINING"),
         ("FAMILY", "500", "CALENDAR_YEAR"), ("FAMILY", "0", "REMAINING")]]
    benefits["outOfPocket"] = [term("30", level, amount=amount, timePeriod=period) for level, amount, period in
        [("INDIVIDUAL", "1500", "CALENDAR_YEAR"), ("INDIVIDUAL", "1400", "REMAINING"),
         ("FAMILY", "3000", "CALENDAR_YEAR"), ("FAMILY", "2900", "REMAINING")]]
    benefits["limitations"] += [term("30", "EMPLOYEE_AND_SPOUSE", messages=[
        "This plan may require precert for certain services. To check if one is required please refer to the Code Search Tool on the Aetna website or submit a Precert transaction."]),
        term("98", "EMPLOYEE_AND_SPOUSE", **office, messages=[
        "All Other In-Network Providers", "Specialist Visit or Evaluation/Plan Ded Waived"]),
        term("98", "INDIVIDUAL", amount="5450", timePeriod="CALENDAR_YEAR", messages=["All Other In-Network Providers"]),
        term("98", "INDIVIDUAL", amount="5179.40", timePeriod="REMAINING", messages=["COPAY MAX"]),
        term("98", "FAMILY", amount="10900", timePeriod="CALENDAR_YEAR", messages=["All Other In-Network Providers"]),
        term("98", "FAMILY", amount="10175.44", timePeriod="REMAINING", messages=["COPAY MAX"]),
        {"service": {"system": "STC", "value": "98"}, "coverageLevel": "EMPLOYEE_AND_SPOUSE", "messages": [
            "Plan includes NAP, but program limitations may apply in relation to Third Party Discount Networks. Final determination is made at the time of claim processing.", "SELF FUNDED"]}]
    return payload


def _bound(payload):
    return prebooking_aetna_snapshot.bind_request(payload, DETAILS, PAYER, NPI, VISIT)


@pytest.mark.parametrize("change", ["unbound", "expired", "different_provider", "medicare", "different_year", "not_office"])
def test_snapshot_does_not_bypass_coverage_or_authorized_scope(change):
    payload = _response()
    details, day = dict(DETAILS), VISIT
    if change == "expired":
        payload["subscriber"]["dates"]["plan"]["end"] = DAY
    elif change == "different_provider":
        payload["provider"]["npi"] = "1111111111"
    elif change == "medicare":
        for status in payload["plans"][0]["benefits"]["statuses"]:
            status["planCoverageDescription"] = "Aetna Medicare Advantage PPO"
    elif change == "different_year":
        day = "2027-01-01"
        payload["subscriber"]["dates"]["plan"].pop("end")
    elif change == "not_office":
        details["_prebooking_aetna_office_scope"] = False
    if change != "unbound":
        payload = prebooking_aetna_snapshot.bind_request(payload, details, PAYER, NPI, day)
    terms = commercial.normalize_stedi_271(payload, "30", False, service_date=day)
    assert not prebooking_aetna_snapshot.valid(payload, terms, day)
    assert prebooking.evaluate(payload, details, day)["status"] != "active_today"


def test_selected_office_copay_note_preserves_explicit_separate_limit_relation():
    assert copay_limit_relation([{"messages": ["Specialist Visit or Evaluation,COPAY NOT INCLUDED IN OOP"]}]) == "excluded"
    assert copay_limit_relation([{"messages": ["Specialist Visit or Evaluation,COPAY INCLUDED IN OOP"]}]) == "included"
    assert copay_limit_relation([{"messages": ["COPAY NOT INCLUDED IN OOP", "COPAY INCLUDED IN OOP"]}]) is None
    assert copay_limit_relation([{"messages": ["COPAY NOT INCLUDED IN HEALTH SAVINGS ACCOUNT"]}]) is None


def test_prior_date_aetna_office_advance_from_production_shape(monkeypatch):
    payload = _bound(_response())
    assert prebooking.evaluate(payload, DETAILS, VISIT)["status"] == "active_today"
    assert prebooking.confirmed_service_category(payload, "98", VISIT, [LINE], {"npi": NPI, "roles": ["Neurology"]}, OFFICE, explicit_date=True)
    benefits = commercial.normalize_stedi_271(payload, "30", True, service_date=VISIT, provider_npi=NPI)
    benefits.update(network_status="in_network", network_source="clinic_product_roster")
    comparison = {"status": "matched", "match_version": 2, "binding": "synthetic-matched"}
    rate = {"id": "fee", "code": "99213", "allowed_cents": 7553, "basis": "aetna_fee_schedule", "source_reference": "Approved clinic fixture"}
    price = visit_estimate.price_lines([LINE], [rate], benefits, {
        "cost_share": "payer_returned", "prospective_accumulators": True, "place_of_service": "11",
        "office_service_types": ["98"], "provider_npi": NPI, "provider_specialties": ["Neurology"]}, payload=payload, service_date=VISIT)
    terms = price["lines"][0]["benefits"]
    assert terms["copay_limit_relation"] == "excluded"
    assert terms["authorization_signal"] == "unknown"
    assert terms["copay_remaining_cents"] == 517940
    assert terms["copay_family_remaining_cents"] == 1017544
    assert terms["service_date_matches"] is False and price["lines"][0]["calculation"] is None
    monkeypatch.setattr(staff_prebooking_pricing.prebooking_collection, "configured_policy", lambda *_: {})
    decision = prebooking_aetna_snapshot.advance(PRACTICE, PAYER, payload, benefits, comparison,
        price, [LINE], OFFICE, DETAILS, {}, VISIT)
    assert decision and decision["amount_cents"] == 2500 and decision["basis"] == "refundable_reference_advance"
    denied = deepcopy(price)
    denied["lines"][0]["benefits"]["authorization_signal"] = "required"
    assert prebooking_aetna_snapshot.advance(PRACTICE, PAYER, payload, benefits, comparison,
        denied, [LINE], OFFICE, DETAILS, {}, VISIT) is None
    paid = prebooking_aetna_snapshot.advance(PRACTICE, PAYER, payload, benefits, comparison,
        price, [LINE], OFFICE, DETAILS, {"payments": {"amount_cents": 1000, "reference": "payment-proof",
            "actor_id": "staff", "verified_at": DAY}}, VISIT)
    assert paid and paid["amount_cents"] == 1500
    assert prebooking_aetna_snapshot.advance(PRACTICE, PAYER, payload, benefits, comparison,
        price, [LINE], OFFICE, DETAILS, {"payments": {"amount_cents": 1000}}, VISIT) is None
    uncertain_cap = deepcopy(price)
    uncertain_cap["lines"][0]["benefits"]["copay_family_remaining_cents"] = None
    assert prebooking_aetna_snapshot.advance(PRACTICE, PAYER, payload, benefits, comparison,
        uncertain_cap, [LINE], OFFICE, DETAILS, {}, VISIT) is None


def test_prior_date_estimate_at_normal_staff_endpoint(monkeypatch):
    app, _, _ = fixture_app(monkeypatch)
    sent = []
    async def check(body):
        sent.append(body["encounter"])
        return {"outcome": "complete", "payload": _response()}
    monkeypatch.setattr(stedi.Client, "check", AsyncMock(side_effect=check))
    monkeypatch.setattr(commercial_previsit_pricing.aetna_fees, "visit_rates", lambda *_, **__: ("commercial", [
        {"id": "fee", "code": "99213", "allowed_cents": 7553, "basis": "aetna_fee_schedule", "source_reference": "Approved clinic fixture"}], []))
    def network(result, benefits, *_args, **_kwargs):
        benefits.update(network_status="in_network", network_source="clinic_product_roster")
        result["network_evidence"] = {"decision": "confirmed_participating", "source": "clinic_product_roster"}
        return True
    monkeypatch.setattr(commercial_previsit_pricing, "apply_nmct_product_attestation", network)
    monkeypatch.setattr(staff_prebooking_pricing.prebooking_collection, "configured_policy", lambda *_: {})
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.post("/api/staff/prebooking-estimate/check", json={**REQUEST,
                "visit_type": "established", "reason": "Office visit", "service_date": VISIT,
                "selected_services": [{"code": "99213", "units": 1}]})
    reply = asyncio.run(run())
    assert reply.status_code == 200, reply.text
    result = reply.json()
    assert result["collection"]["amount_cents"] == 2500, result
    assert result["collection"]["basis"] == "refundable_reference_advance"
    assert result["estimate_status"] == "conditional"
    assert result["patient_max_cents"] is None
    assert all(encounter["dates"]["service"]["start"] == VISIT for encounter in sent)
    assert len(sent) == 1


def test_excluded_pure_office_copay_preserves_prior_amount_despite_general_oop_zero():
    payload = _response()
    benefits_rows = payload["plans"][0]["benefits"]
    benefits_rows["deductible"][1]["amount"] = "61.35"
    benefits_rows["outOfPocket"][1]["amount"] = "0"
    benefits_rows["outOfPocket"][3]["amount"] = "1453.37"
    benefits = commercial.normalize_stedi_271(payload, "30", True, service_date=DAY, provider_npi=NPI)
    benefits.update(network_status="in_network", network_source="clinic_product_roster")
    rates = [{"id": "fee", "code": "99213", "allowed_cents": 10656, "basis": "aetna_fee_schedule", "source_reference": "Approved clinic fixture"}]
    price = visit_estimate.price_lines([LINE], rates, benefits, {
        "cost_share": "payer_returned", "prospective_accumulators": True, "place_of_service": "11",
        "office_service_types": ["98"], "provider_npi": NPI, "provider_specialties": ["Neurology"]},
        payload=payload, service_date=DAY)
    line = price["lines"][0]
    assert line["benefits"]["copay_limit_relation"] == "excluded"
    assert line["benefits"]["oop_remaining_cents"] is None
    assert line["calculation"]["charged_copay_cents"] == line["calculation"]["patient_cents"] == 2500
    assert line["calculation"]["charged_deductible_cents"] == 0
    assert line["calculation"]["charged_coinsurance_cents"] == 0
    assert line["calculation"]["separate_copay_calculation_balance"] == 517940


def test_retained_date_binding_requires_independently_verified_payer_route_alias():
    payload = _response()
    original = prebooking.request_body(DETAILS, PAYER, {"npi": NPI}, service_type="98", service_date=VISIT)
    original["payerId"] = "EXACT-HISTORICAL-ROUTE"
    no_alias = prebooking_aetna_snapshot.bind_retained_request(payload, original, DETAILS, PAYER, NPI, VISIT)
    assert not no_alias.get("_prebooking_aetna_office_request_date")
    bound = prebooking_aetna_snapshot.bind_retained_request(payload, original, DETAILS, PAYER, NPI, VISIT,
        {"exacthistoricalroute": "same-payer", "60054": "same-payer"})
    assert bound.get("_prebooking_aetna_office_request_date") == VISIT
    unrelated = prebooking_aetna_snapshot.bind_retained_request(payload, original, DETAILS, PAYER, NPI, VISIT,
        {"exacthistoricalroute": "other-payer", "60054": "same-payer"})
    assert not unrelated.get("_prebooking_aetna_office_request_date")
