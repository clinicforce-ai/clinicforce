"""Synthetic source fixtures exercising the production pre-booking route and calculator."""
from __future__ import annotations

import asyncio
import json
import os
from copy import deepcopy
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from app.api.routers import commercial_estimator, staff
from app.api.routers.commercial_flow import commercial_previsit_pricing, commercial_previsit_rate_fallback
from app.api.routers.staff_flow import staff_prebooking
from app.insurance import commercial, network_participation, prebooking_271, prebooking_runtime, stedi, visit_estimate
from app.insurance.stedi_benefits import accumulators

DAY = "2026-12-17"
NPI = "1234567893"
MEMBER = "SYNTHETIC-AETNA"
PERSON = {"given_name": "Pat", "family_name": "Example", "birth_date": "1980-01-01", "member_id": MEMBER}
PAYER = {"stediId": "60054", "displayName": "Aetna", "transactionSupport": {"eligibilityCheck": "SUPPORTED"}}
OFFICE = {"id": "example-office", "status": "verified", "rendering_npi": NPI, "billing_npi": NPI,
          "tin": "000000001", "location_id": "example", "place_of_service": "11", "organization_name": "Example Clinic"}
PRACTICE = network_participation.NMCT_PRACTICE_ID
REQUEST = {"payer_id": "60054", "member_id": MEMBER, "birth_date": PERSON["birth_date"],
           "visit_type": "new", "reason": "New patient consultation", "network_context_id": OFFICE["id"],
           "selected_services": [{"code": "99204", "units": 1}]}
RAW = ("ST*271*0001~HL*1**20*1~NM1*PR*2*AETNA*****PI*60054~"
       f"HL*2*1*21*1~NM1*1P*2*EXAMPLE CLINIC*****XX*{NPI}~"
       f"HL*3*2*22*0~NM1*IL*1*EXAMPLE*PAT****MI*{MEMBER}~DMG*D8*19800101~"
       "EB*B*FAM*98***27*5****N*Y~MSG*Specialist Visit or Evaluation,COPAY INCLUDED IN OOP~"
       "EB*A*FAM*98*****0***N*Y~MSG*Specialist Visit or Evaluation,COPAY INCLUDED IN OOP~"
       "EB*C*IND*30***29*0*****Y~EB*G*IND*30***29*3700*****Y~SE*11*0001~")


def payer_response(service: str, *, x12: str | None = None) -> dict:
    payload = {"id": f"ec_synthetic-{service}", "payerId": PAYER["stediId"],
        "payer": {"identification": PAYER["stediId"]}, "provider": {"npi": NPI},
        "subscriber": {"memberId": MEMBER, "dateOfBirth": PERSON["birth_date"],
                       "name": {"person": {"firstName": "Pat", "lastName": "Example"}}},
        "plans": [{"name": "Open Access MC", "benefits": {
            "statuses": [{"status": "ACTIVE_COVERAGE", "service": {"system": "STC", "value": code},
                          "dates": {"service": {"start": DAY}}} for code in sorted({"30", service})],
            "limitations": [{"service": {"system": "STC", "value": "30"},
                "messages": ["Our records indicate the provider ID you entered is participating in this patient's network."]}],
        }}]}
    if x12:
        payload["x12"] = x12
    return payload


def fixture_app(patch, *, live_model: bool = False, targeted: bool = False):
    """Real estimate endpoint with synthetic clinic and payer adapters."""
    from app.api.routers.staff_flow import staff_prebooking_pricing

    patch.setattr(staff, "require_staff", AsyncMock(return_value={"id": "synthetic-staff",
        "practice_id": PRACTICE, "practice_name": "Example Clinic"}))
    patch.setattr(staff_prebooking, "_configuration", lambda *_: ({"npi": NPI}, [OFFICE]))
    patch.setattr(staff_prebooking, "_today", lambda: DAY)
    patch.setattr(staff_prebooking.prebooking_ecw, "policy", AsyncMock(return_value=None))
    patch.setattr(staff_prebooking.prebooking_identity, "resolve", AsyncMock(
        return_value=staff_prebooking.prebooking_identity.Resolution("missing")))
    patch.setattr(staff_prebooking.prebooking_identity, "retain", AsyncMock())
    patch.setattr(staff_prebooking.prebooking_payer_selection, "resolve", AsyncMock(return_value=PAYER))
    patch.setattr(staff_prebooking.provider_specialty, "lookup", AsyncMock(return_value={
        "npi": NPI, "roles": ["Neurology"]}))
    patch.setattr(staff_prebooking.stedi_financial, "credentials", lambda *_: "synthetic-key")
    patch.setattr(staff_prebooking.prebooking_recovery, "benefits_administrator", AsyncMock(return_value=None))
    patch.setattr(staff_prebooking_pricing.prebooking_saved_financials, "review", lambda *_: {})
    patch.setattr(commercial_estimator.commercial_store, "list_connections", lambda *_: [])
    patch.setattr(commercial_estimator.commercial_store, "list_cpt_requirements", lambda *_: [])
    patch.setattr(commercial_estimator.staff_store, "list_library", lambda *_: [])
    patch.setattr(commercial_previsit_pricing.library_network_exclusions, "applicable_exclusion", lambda *_: None)
    patch.setattr(commercial_previsit_pricing, "apply_nmct_product_attestation", lambda *_: False)
    patch.setattr(commercial_previsit_pricing.aetna_fees, "visit_rates", lambda *_, **__: ("commercial", [], []))

    def reference(result, *_):
        result["temporary_rate_reference"] = {"reference_place_of_service": "11", "lines": [
            {**row, "unit_reference_cents": 13066, "source_reference": "library:synthetic-blue-fee"}
            for row in result["codes"]]}

    patch.setattr(commercial_previsit_rate_fallback, "_attach_temporary_blue_cross_rates", reference)
    patch.setenv("STEDI_EXECUTION_MODE", "commercial_pilot")
    patch.setenv("STEDI_LIVE_ELIGIBILITY_ENABLED", "true")
    calls = []
    model_calls = []
    diagnostics = []

    def check(body):
        item, = body["encounter"]["services"]
        calls.append(item["value"])
        result = payer_response(item["value"] if item["system"] == "STC" else "98",
            x12=RAW if item["value"] == "98" and not targeted else None)
        if item["system"] == "CPT":
            assert body["encounter"]["placeOfService"] == {"code": "11"}
            assert body["encounter"]["dates"]["service"] == {"start": DAY}
            result["subscriber"]["dates"] = {"service": {"start": DAY}}
            benefit_rows = result["plans"][0]["benefits"]
            terms = {"network": {"indicator": "IN_NETWORK"}, "coverageLevel": "INDIVIDUAL"}
            benefit_rows["coInsurance"] = [{**terms, "service": item, "percent": ".25",
                "priorAuthIndicator": "NOT_REQUIRED", "messages": ["No referral required"]}]
            limit = {**terms, "timePeriod": "REMAINING", "service": {"system": "STC", "value": "30"}}
            benefit_rows["deductible"] = [{**limit, "amount": "0"}]
            benefit_rows["outOfPocket"] = [{**limit, "amount": "3000"}]
        return {"outcome": "complete", "payload": result}

    patch.setattr(stedi.Client, "check", AsyncMock(side_effect=check))
    converse = prebooking_runtime._converse

    def model(messages, names):
        model_calls.append(names)
        assert MEMBER not in json.dumps(messages) and PERSON["birth_date"] not in json.dumps(messages)
        if live_model:
            result = converse(messages, names)
        else:
            name = "inspect_raw_271" if "inspect_raw_271" in names else names[0]
            if "propose_financial_scenario" in names:
                name = "propose_financial_scenario"
            inputs = prebooking_runtime._tool_options(messages).get(name) or {}
            choice = {field: values[0] for field, values in inputs.items()}
            result = {"stopReason": "tool_use", "output": {"message": {"content": [
                {"toolUse": {"name": name, "toolUseId": f"request-{len(model_calls)}", "input": choice}}]}}}
        diagnostics.extend(block["toolUse"]["name"] for block in result.get("output", {}).get("message", {}).get("content", [])
                           if "toolUse" in block)
        return result

    patch.setattr(prebooking_runtime, "_converse", model)
    app = FastAPI()
    app.include_router(staff.router)

    @app.get("/__fixture/verification")
    async def verification():
        return {"payer_calls": calls, "model_tools": diagnostics}

    return app, calls, model_calls


def test_prebooking_agent_recovers_raw_office_copay_and_reference(monkeypatch):
    app, payer_calls, model_calls = fixture_app(monkeypatch)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            reply = await client.post("/api/staff/prebooking-estimate/check", json=REQUEST,
                                      headers={"Accept": "application/x-ndjson"})
        assert reply.status_code == 200, reply.text
        return [json.loads(message) for message in reply.text.splitlines()]

    events = asyncio.run(run())
    assert events[0] == {"phase": "starting_agent"}
    assert {"phase": "recovering_eligibility"} in events
    result = events[-1]["result"]
    assert payer_calls == ["30", "98"]
    assert model_calls[0] == ["start_estimate", "plan_visit_scope"]
    assert any("inspect_raw_271" in tools for tools in model_calls)
    assert result["network_status"] == "in_network"
    assert result["lines"][0]["rate_basis"] == "bcbstx_rate_fallback"
    assert result["lines"][0]["allowed_cents"] == 13066
    assert result["lines"][0]["benefits"]["copay_cents"] == 500
    assert result["plan_total_cents"] == 12566
    assert result["collection"]["amount_cents"] == 500
    assert result["collection"]["estimated_patient_responsibility_cents"] == 500
    assert result["payer_call"] is None
    assert ["confirm_calculated_arrival"] in model_calls


@pytest.mark.parametrize("request_more_evidence", [False, True, "historical"])
def test_unfamiliar_commercial_plan_with_missing_deductible_supports_refundable_amount(monkeypatch, request_more_evidence):
    from app.insurance import prebooking_collection
    from testing.synthetic_policy import ADVANCE_POLICY

    payer = {**PAYER, "stediId": "EXAMPLE", "displayName": "Example Commercial"}
    monkeypatch.setitem(globals(), "PAYER", payer)
    live_model = os.getenv("CLINICFORCE_TEST_LIVE_BEDROCK") == "1" and not request_more_evidence
    app, _, model_calls = fixture_app(monkeypatch, live_model=live_model)
    model = prebooking_runtime._converse
    proposals_seen_by_specialist = []
    reviewed_sources = []
    checked_services = []

    def observe_model(messages, names):
        if request_more_evidence == "historical" and "read_historical_claim_evidence" in names:
            return {"stopReason": "tool_use", "output": {"message": {"content": [
                {"toolUse": {"toolUseId": "historical-source", "name": "read_historical_claim_evidence", "input": {}}}]}}}
        if request_more_evidence is True and "request_financial_evidence" in names:
            snapshot = json.loads(messages[-1]["content"][-1]["text"])
            assert snapshot["research_proposal"] == "rule_1"
            options = snapshot["tool_inputs"]["request_financial_evidence"]["topic"]
            assert "targeted_service_inquiry" in options
            reviewed_sources.extend(options)
            return {"stopReason": "tool_use", "output": {"message": {"content": [
                {"toolUse": {"toolUseId": "ask-for-procedure-benefits", "name": "request_financial_evidence",
                             "input": {"topic": "targeted_service_inquiry"}}}]}}}
        if names == ["choose_financial_scenario"]:
            facts = json.loads(messages[-1]["content"][-1]["text"])
            proposals_seen_by_specialist.append(facts["research_proposal"])
        return model(messages, names)

    monkeypatch.setattr(prebooking_runtime, "_converse", observe_model)
    monkeypatch.setattr(prebooking_collection, "configured_policy", lambda *_: ADVANCE_POLICY)
    monkeypatch.setattr(commercial_previsit_pricing.payer_fees, "schedule_for_service", lambda *_: ("example", "commercial"))

    def rates(_schedule, _source, _benefits, _inputs, selected, _rules):
        return [{"id": "example-office-fee", "line_id": selected[0]["id"], "code": "99204", "units": 1,
                 "allowed_cents": 10000, "basis": "payer_fee_schedule",
                 "source_reference": "Synthetic dated employer PPO clinic rate"}], []

    monkeypatch.setattr(commercial_previsit_pricing.payer_fees, "visit_rates", rates)
    if request_more_evidence == "historical":
        from app.insurance import payer_allowance, prebooking_claim_evidence, prebooking_reference_pricing
        monkeypatch.setattr(commercial_previsit_pricing.payer_fees, "visit_rates", lambda *_: ([], []))
        monkeypatch.setattr(commercial_previsit_rate_fallback, "_attach_temporary_blue_cross_rates", lambda *_: None)
        monkeypatch.setattr("app.insurance.prebooking_public_rates.cached_rates", lambda *_: {})
        monkeypatch.setattr(prebooking_reference_pricing.medicare_fees, "benchmark", lambda *_: None)
        monkeypatch.setattr(prebooking_reference_pricing.prebooking_cash, "quote", lambda *_, **__: None)
        async def history(_practice, _details, _registered, _payer, _context, lines, _day, *, product, **_):
            return {"status": "historical_allowance_evidence", "matched_references": [
                {"id": line["id"], "code": line["code"], "modifiers": line.get("modifiers") or [],
                 "units": line["units"], "unit_allowed_cents": 10000,
                 "source": "Matched prior adjudicated allowance (2026-11-15)",
                 "product_binding": payer_allowance.product_binding(product)} for line in lines]}
        monkeypatch.setattr(prebooking_claim_evidence, "read", history)
    member = {"coverageLevel": "INDIVIDUAL", "network": {"indicator": "IN_NETWORK"}}
    office = {**member, "service": {"system": "STC", "value": "98"},
              "messages": ["PHYSICIAN OFFICE VISIT SPECIALIST", "No referral required"]}

    async def submit(body):
        request_service, = body["encounter"]["services"]
        checked_services.append(request_service["value"])
        payload = payer_response("98")
        payload["plans"][0]["name"] = "Example Employer PPO"
        rows = payload["plans"][0]["benefits"]
        rows["coPayment"] = [{**office, "amount": "0", "timePeriod": "VISIT"}]
        rows["coInsurance"] = [{**office, "percent": "0.20", "priorAuthIndicator": "NOT_REQUIRED"}]
        rows["outOfPocket"] = [{**member, "service": {"system": "STC", "value": "30"},
                               "amount": "90", "timePeriod": "REMAINING"}]
        if request_more_evidence is True and request_service["system"] == "CPT":
            payload["subscriber"]["dates"] = {"service": {"start": DAY}}
            for field in ("coPayment", "coInsurance"):
                rows[field][0]["service"] = request_service
            rows["deductible"] = [{**member, "service": {"system": "STC", "value": "30"},
                                   "amount": "40", "timePeriod": "REMAINING"}]
        return {"outcome": "complete", "payload": payload}

    monkeypatch.setattr(stedi.Client, "check", AsyncMock(side_effect=submit))

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            reply = await client.post("/api/staff/prebooking-estimate/check", json={
                **REQUEST, "payer_id": payer["stediId"], "insurer_text": payer["displayName"]})
            assert reply.status_code == 200
            observed = (await client.get("/__fixture/verification")).json()
        return reply.json(), observed

    result, observed = asyncio.run(check())
    collection = result["collection"]
    if request_more_evidence is True:
        # A matched commercial product with unresolved arithmetic does not require a chart card scan.
        assert "targeted_service_inquiry" in reviewed_sources
        assert "discover_plan_identity" not in reviewed_sources
        assert checked_services.count("99204") == 1
        assert collection["amount_cents"] == collection["estimated_patient_responsibility_cents"] == 5200
        assert "deductible" not in result["financial_gaps"]
        return
    assert collection["amount_cents"] == 2000
    assert collection["decision"] == "deposit"
    assert collection["estimated_patient_responsibility_cents"] is None
    assert "deductible" in result["financial_gaps"]
    scenario = collection["scenario"]
    assert scenario["services"] == [{"code": "99204", "units": 1}]
    expected_basis = "reference" if request_more_evidence == "historical" else "contracted"
    assert (scenario["minimum_cents"], scenario["maximum_cents"], scenario["rate_basis"]) == (2000, 9000, expected_basis)
    if request_more_evidence == "historical":
        assert result["lines"][0]["rate_basis"] == "historical_adjudicated_reference"
    assert any("propose_financial_scenario" in offered for offered in model_calls)
    assert "choose_financial_scenario" in observed["model_tools"]
    if not live_model or "propose_financial_scenario" in observed["model_tools"]:
        assert proposals_seen_by_specialist == ["rule_1"]


def test_conflicting_current_member_offers_secure_card_despite_saved_active_coverage(monkeypatch):
    app, _, _ = fixture_app(monkeypatch)
    chart = {**PERSON, "source": {"_patient_id": "fixture"}, "insurer_text": "Aetna"}
    monkeypatch.setattr(staff_prebooking.prebooking_ecw, "policy", AsyncMock(return_value=chart))
    saved = AsyncMock(return_value={"active": True})
    monkeypatch.setattr(staff_prebooking.prebooking_ecw, "saved_coverage", saved)
    wrong_member = payer_response("30")
    wrong_member["subscriber"]["memberId"] = "DIFFERENT-FIXTURE"
    monkeypatch.setattr(stedi.Client, "check", AsyncMock(return_value={"outcome": "complete", "payload": wrong_member}))

    async def conflict(_client, details, *_args, **_kwargs):
        details["_prebooking_payer_identity_conflict"] = True

    monkeypatch.setattr(staff_prebooking.prebooking_recovery, "recover", conflict)

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.post("/api/staff/prebooking-estimate/check", json=REQUEST)

    response = asyncio.run(check())
    assert response.status_code == 200
    result = response.json()
    assert result["offer_patient_card"] is True
    assert result["eligibility_verification"] == "unverified"
    assert result["financial_gaps"] == ["payer_identity_conflict"]
    assert result["collection"]["amount_cents"] == 0
    assert result["collection"]["decision"] == "hold"
    assert result["collection"]["estimated_patient_responsibility_cents"] is None
    saved.assert_not_awaited()


def test_office_estimate_displays_verified_family_oop_pair_from_first_check(monkeypatch):
    app, calls, _ = fixture_app(monkeypatch)
    payload = payer_response("98")
    plan = payload["plans"][0]
    plan["name"] = "Synthetic Aetna POS Family Plan"
    rows = plan["benefits"]

    def term(service, coverage, network):
        return {"service": {"system": "STC", "value": service}, "coverageLevel": coverage,
                "network": {"indicator": network}}

    office = term("98", "FAMILY", "IN_NETWORK")
    office["messages"] = ["PHYSICIAN OFFICE VISIT SPECIALIST"]
    rows["coPayment"] = [{**office, "amount": "0", "timePeriod": "VISIT"}]
    rows["coInsurance"] = [{**office, "percent": "0.10"}]
    rows["deductible"] = [{**term("30", level, "IN_NETWORK"), "amount": "0", "timePeriod": "REMAINING"}
                          for level in ("INDIVIDUAL", "FAMILY")]
    rows["outOfPocket"] = [
        {**term("30", "INDIVIDUAL", "IN_AND_OUT_OF_NETWORK"), "amount": "0", "timePeriod": period}
        for period in ("CALENDAR_YEAR", "REMAINING")
    ] + [
        {**term("30", "FAMILY", network), "amount": amount, "timePeriod": period}
        for network, period, amount in (
            ("IN_NETWORK", "CALENDAR_YEAR", "7200"),
            ("IN_NETWORK", "REMAINING", "3245.67"),
            ("OUT_OF_NETWORK", "CALENDAR_YEAR", "14400"),
            ("OUT_OF_NETWORK", "REMAINING", "10445.67"))
    ]

    async def submit(body):
        item, = body["encounter"]["services"]
        calls.append(item["value"])
        return {"outcome": "complete", "payload": payload}

    monkeypatch.setattr(stedi.Client, "check", AsyncMock(side_effect=submit))
    monkeypatch.setattr(commercial_previsit_pricing.aetna_fees, "visit_rates", lambda *args: (
        "commercial", [{"code": "99204", "allowed_cents": 13895, "basis": "aetna_fee_schedule",
                        "source_reference": "synthetic-approved-fee"}], []))

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            result = await client.post("/api/staff/prebooking-estimate/check", json=REQUEST)
        assert result.status_code == 200
        return result.json()

    result = asyncio.run(check())
    assert calls == ["30"]
    assert result["collection"]["amount_cents"] == 1390
    assert result["plan_total_cents"] == 12505
    for terms in (result["benefits"], result["lines"][0]["benefits"]):
        assert (terms["oop_scope"], terms["oop_annual_cents"], terms["oop_remaining_cents"]) == ("family", 720000, 324567)
        family = terms["accumulator_evidence"]["oop"]["in_network"]["family"]
        assert family["annual_source_id"] == "plans[0].benefits.outOfPocket[2]"
        assert family["source_id"] == "plans[0].benefits.outOfPocket[3]"


def test_targeted_cpt_resolves_missing_coinsurance_without_a_second_general_check(monkeypatch):
    app, payer_calls, model_calls = fixture_app(monkeypatch, targeted=True)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            reply = await client.post("/api/staff/prebooking-estimate/check", json=REQUEST)
        assert reply.status_code == 200, reply.text
        return reply.json()

    result = asyncio.run(run())
    assert payer_calls == ["30", "98", "99204"]
    assert any("targeted_service_inquiry" in tools for tools in model_calls)
    assert result["lines"][0]["benefits"]["coinsurance_percent"] == "25.00"
    assert result["allowed_total_cents"] == 13066
    assert result["collection"]["amount_cents"] == 3267
    assert result["plan_total_cents"] == 9799


@pytest.mark.parametrize("period,oop,expected", [
    ("VISIT", 10000, 7400), ("VISIT", 5000, 5000), ("PROCEDURE", 10000, 9400),
])
def test_diagnostic_lines_share_balances_and_apply_copay_at_the_right_scope(period, oop, expected):
    codes = [{"id": "ncs", "code": "95909", "units": 1}, {"id": "needle", "code": "95886", "units": 2}]
    rates = [{"code": "95909", "allowed_cents": 10000}, {"code": "95886", "allowed_cents": 5000}]
    terms = {"active": True, "coverage_level": "individual", "network_status": "in_network",
             "deductible_remaining_cents": 3000, "deductible_applies": True,
             "oop_remaining_cents": oop, "copay_cents": 1000, "copay_period": period,
             "coinsurance_percent": "20", "deductible_id": "ded", "oop_id": "oop",
             "authorization_signal": "not_required", "referral_signal": "not_required"}
    result = visit_estimate.price_lines(codes, rates, terms, {"cost_share": "cumulative",
        "prospective_accumulators": True, "nmct_visit_copay": True})
    assert result["complete"], result
    assert result["patient_max_cents"] == expected
    assert result["allowed_max_cents"] == result["patient_max_cents"] + result["plan_max_cents"] == 20000
    assert sum(row["calculation"]["deductible_cents"] for row in result["lines"]) == 3000
    assert sum(row["calculation"]["copay_cents"] for row in result["lines"]) == {"VISIT": 1000, "PROCEDURE": 3000}[period]


@pytest.mark.parametrize(("cost_share", "sequence", "deductible", "copay", "percent", "oop", "amount"), [
    ("copay", "deductible_first", 0, 3000, None, 99999, 3000),
    ("deductible", "deductible_first", 14000, None, None, 99999, 10000),
    ("coinsurance", "deductible_first", 2000, None, "20", 99999, 3600),
    ("cumulative", "deductible_first", 2000, 1000, "20", 99999, 4600),
    ("cumulative", "copay_first", 2000, 1000, "20", 99999, 4400),
    ("cumulative", "copay_first", 2000, 1000, "20", 2500, 2500),
    ("coinsurance", "deductible_first", 2000, None, "20", 0, 0),
])
def test_calculation_sequence_and_caps(cost_share, sequence, deductible, copay, percent, oop, amount):
    result = commercial.estimate([{"code": "99204", "units": 2, "allowed_cents": 5000}],
        {"active": True, "coverage_level": "individual", "network_status": "in_network",
         "deductible_remaining_cents": deductible, "copay_cents": copay, "coinsurance_percent": percent,
         "oop_remaining_cents": oop},
        {"cost_share": cost_share, "cost_share_sequence": sequence})
    assert result["patient_cents"] == amount
    assert result["patient_cents"] + result["plan_cents"] == result["allowed_cents"] == 10000


@pytest.mark.parametrize("tier,rule,expected", [
    ("in_network", "embedded", 3000), ("in_network", "aggregate", 8000),
    ("out_of_network", "embedded", 11000), ("out_of_network", "aggregate", 15000),
])
def test_household_deductible_resolves_by_rule_and_verified_tier(tier, rule, expected):
    p = payer_response("98")
    p["plans"][0]["benefits"]["deductible"] = [
        {"coverageLevel": level, "network": {"indicator": network}, "amount": amount,
         "timePeriod": period, "service": {"system": "STC", "value": "30"}}
        for level, network, period, amount in (
            ("INDIVIDUAL", "IN_NETWORK", "CALENDAR_YEAR", "100"),
            ("INDIVIDUAL", "IN_NETWORK", "YEAR_TO_DATE", "70"),
            ("FAMILY", "IN_NETWORK", "REMAINING", "80"),
            ("INDIVIDUAL", "OUT_OF_NETWORK", "REMAINING", "110"),
            ("FAMILY", "OUT_OF_NETWORK", "REMAINING", "150"),
        )]
    terms = {"network_status": tier, "deductible_remaining_cents": None,
             "oop_remaining_cents": 100000, "deductible_applies": True, "review_reasons": []}
    accumulators.apply(terms, p, "98", "99204", DAY, {"deductible_family_rule": rule})
    assert terms["deductible_remaining_cents"] == expected
    assert terms["deductible_balance_scope"] == rule
    assert "plans[0].benefits.deductible" in terms["deductible_id"]


@pytest.mark.parametrize("bad_raw", [
    RAW.replace(MEMBER, "SYNTHETIC-OTHER"), RAW.replace(NPI, "1999999984"),
    RAW.replace("DMG*D8*19800101", "DMG*D8*19810101"), RAW.replace("SE*", "AAA*N**73*C~SE*"),
])
def test_raw_financial_rows_cannot_override_identity_or_aaa(bad_raw):
    assert prebooking_271.recover(payer_response("98", x12=bad_raw), PERSON, NPI) is None


def test_structured_explicit_zero_is_not_overwritten_by_raw():
    answer = payer_response("98", x12=RAW)
    answer["plans"][0]["benefits"]["coPayment"] = [{"coverageLevel": "FAMILY",
        "network": {"indicator": "IN_NETWORK"}, "amount": "0", "timePeriod": "VISIT",
        "service": {"system": "STC", "value": "98"}}]
    result = prebooking_271.recover(deepcopy(answer), PERSON, NPI)
    assert result and not any(row["code"] == "B" for row in result["_prebooking_raw_rows"])
    assert result["_prebooking_raw_conflicts"][0]["structured_evidence_path"] == "plans[0].benefits.coPayment[0]"
    terms = commercial.normalize_stedi_271(result, "98", True, service_date=DAY, procedure_code="99204")
    assert terms["copay_cents"] == 0
    assert any("structured and raw responses conflict" in issue for issue in terms["review_reasons"])


if __name__ == "__main__":
    import uvicorn

    patch = pytest.MonkeyPatch()
    app, _, _ = fixture_app(patch, live_model=os.environ.get("CLINICFORCE_TEST_LIVE_BEDROCK") == "1")
    uvicorn.run(app, host="127.0.0.1", port=5193)


def test_raw_cms_rejection_preserves_subscriber_recovery_action():
    rejection = RAW.replace("SE*", "AAA*N**73*C~SE*")
    # Place the AAA at the subscriber level, before the first EB loop.
    finance = rejection.index("EB*")
    x12 = rejection[:finance] + "AAA*N**73*C~" + RAW[finance:]
    assert prebooking_271.rejection_rows({"x12": x12}) == [
        {"code": "73", "location": "SUBSCRIBER", "followupAction": "C"}]


def test_runtime_discards_a_tool_request_with_model_supplied_query_arguments(monkeypatch):
    def invalid(_messages, names):
        return {"stopReason": "tool_use", "output": {"message": {"content": [
            {"toolUse": {"name": names[0], "toolUseId": "tooluse_invalid",
                         "input": {"member": "model-supplied"}}}]}}}

    monkeypatch.setattr(prebooking_runtime, "_converse", invalid)
    execution = prebooking_runtime.Execution({"member_identifier_supplied": True})
    action = AsyncMock(return_value={"collection": {"amount_cents": 500}})
    result = asyncio.run(execution.required("calculate_collection", action))
    assert result["collection"]["amount_cents"] == 500
    action.assert_awaited_once_with()
    assert execution.history == []


def test_cloudwatch_tool_exposes_only_bound_request_codes(monkeypatch):
    from app.insurance import prebooking_diagnostics

    request = "c0138b1e-de24-4c0e-a82b-ecb9b32fde02"
    foreign = "527ef6f8-29bb-4066-93c3-52604774f1cf"

    class Logs:
        def filter_log_events(self, **query):
            assert query["filterPattern"] == '{ $.request_id = "' + request + '" }'
            assert query["logGroupName"] == "/ecs/synthetic-backend"
            assert query["endTime"] - query["startTime"] == 120000
            return {"events": [{"message": json.dumps({"event": "prebooking_recovery_attempt",
                "request_id": ref, "reason_code": code, "payload": "sensitive fixture"})}
                for ref, code in ((request, "uncertain_submission"), (foreign, "payer_route"))]}

    monkeypatch.setenv("PREBOOKING_DIAGNOSTICS_LOG_GROUP", "/ecs/synthetic-backend")
    monkeypatch.setattr(prebooking_diagnostics.boto3, "client", lambda *_args, **_kwargs: Logs())
    token = prebooking_diagnostics.request_id.set(request)
    try:
        assert prebooking_diagnostics.read() == {"count": 1, "reason_codes": ["uncertain_submission"], "http_statuses": []}
    finally:
        prebooking_diagnostics.request_id.reset(token)


def test_verified_payment_requires_the_same_evidence_bound_appointment(monkeypatch):
    from app.insurance import prebooking_saved_financials

    line = {"id": "prebooking:99204", "code": "99204", "units": 1}
    prior = {"selected_ids": ["saved"], "payments": {
        "amount_cents": 1250, "reference": "synthetic-ledger-entry", "actor_id": "synthetic-reviewer",
        "verified_at": DAY}}
    saved = {"visit": {"payer_id": "60054", "source": {"appointment_id": "matched", "location_id": "example",
                "rendering_provider": {"npi": NPI}, "billing_provider": {"npi": NPI}},
             "inputs": {"place_of_service": "11"},
             "result": {"benefits": {"identity": {"binding": "bound-patient"}},
                        "codes": [{**line, "id": "saved"}]}}, "review": prior}
    monkeypatch.setattr(prebooking_saved_financials.prebooking_identity_store, "financial_cases",
                        lambda *_: [saved])
    args = (OFFICE, "60054", DAY, [line], "bound-patient", "bound-plan")
    assert prebooking_saved_financials.review(PRACTICE, {**PERSON, "appointment_id": "matched"}, *args)["payments"]["amount_cents"] == 1250
    assert not prebooking_saved_financials.review(PRACTICE, {**PERSON, "appointment_id": "different"}, *args).get("payments")
    saved["visit"]["result"].update(billing_note={"kind": "no_collection"}, card_check={"status": "conflict"},
                                     coordination={"status": "primacy_conflict"})
    exact = prebooking_saved_financials.review(PRACTICE, {**PERSON, "appointment_id": "matched"}, *args)
    unrelated = prebooking_saved_financials.review(PRACTICE, {**PERSON, "appointment_id": "different"}, *args)
    assert exact["billing_note"] == {"kind": "no_collection"}
    assert exact["card_check"] == {"status": "conflict"}
    assert exact["coordination"] == {"status": "primacy_conflict"}
    assert not {"billing_note", "card_check", "coordination"} & unrelated.keys()


def test_self_pay_uses_verified_final_word_table_when_rds_schedule_is_missing(monkeypatch):
    import hashlib
    from io import BytesIO
    from zipfile import ZipFile

    from app.insurance import prebooking_cash, prebooking_library

    def row(*cells):
        return "<w:tr>" + "".join(f"<w:tc><w:p><w:r><w:t>{cell}</w:t></w:r></w:p></w:tc>" for cell in cells) + "</w:tr>"

    content = BytesIO()
    with ZipFile(content, "w") as document:
        document.writestr("word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
            '<w:p><w:r><w:t>Approved Self-Pay Prices</w:t></w:r></w:p><w:tbl>'
            + row("CPT", "Cash Price") + row("99204", "$151.60") + "</w:tbl></w:body></w:document>")
    data = content.getvalue()
    metadata = {"id": "cash", "object_key": "synthetic", "filename": "Approved.docx",
                "kind": "self_pay", "sha256": hashlib.sha256(data).hexdigest(), "effective_from": "2026-01-01"}
    monkeypatch.setattr(prebooking_library.staff_store, "list_library", lambda *_: [metadata])
    monkeypatch.setattr(prebooking_library.staff_store, "get_library", lambda *_: metadata)
    monkeypatch.setattr(prebooking_library.object_store, "get_object_bytes", lambda *_: data)
    monkeypatch.setattr(prebooking_cash.practice_prices, "current", lambda *_: None)
    lines = [{"id": "office", "code": "99204", "units": 1}]
    quote = prebooking_cash.quote("synthetic-practice", DAY, lines, include_items=True)
    assert quote["amount_cents"] == 15160 and quote["items"] == [{"code": "99204", "units": 1, "amount_cents": 15160}]
    monkeypatch.setattr(prebooking_library.object_store, "get_object_bytes", lambda *_: data + b"changed")
    assert prebooking_cash.quote("synthetic-practice", DAY, lines, include_items=True) is None


def test_supported_diagnostic_advance_when_office_coverage_remains_unresolved(monkeypatch):
    from app.insurance import prebooking_collection
    from testing.synthetic_policy import ADVANCE_POLICY

    payer = {**PAYER, "stediId": "EXAMPLE", "displayName": "Example Commercial"}
    monkeypatch.setitem(globals(), "PAYER", payer)
    app, _, _ = fixture_app(monkeypatch, live_model=os.getenv("CLINICFORCE_TEST_LIVE_BEDROCK") == "1")
    monkeypatch.setattr(prebooking_collection, "configured_policy", lambda *_: ADVANCE_POLICY)
    monkeypatch.setattr(commercial_previsit_pricing.payer_fees, "schedule_for_service", lambda *_: ("example", "commercial"))

    def rates(_schedule, _source, _benefits, _inputs, selected, _rules):
        return [{"id": f"example-{line['code']}", "line_id": line["id"], "code": line["code"], "units": 1,
                 "allowed_cents": 10000, "basis": "payer_fee_schedule", "source_reference": "Synthetic fee"}
                for line in selected], []

    monkeypatch.setattr(commercial_previsit_pricing.payer_fees, "visit_rates", rates)
    member = {"coverageLevel": "INDIVIDUAL", "network": {"indicator": "IN_NETWORK"}}
    diagnostic = {**member, "service": {"system": "STC", "value": "73"}, "messages": ["No referral required"]}

    async def submit(body):
        service, = body["encounter"]["services"]
        if service["value"] in {"98", "99213"}:
            return {"outcome": "failed", "payload": {}}
        payload = payer_response("73")
        payload["plans"][0]["name"] = "Example Employer PPO"
        rows = payload["plans"][0]["benefits"]
        rows["coPayment"] = [{**diagnostic, "amount": "0", "timePeriod": "PROCEDURE"}]
        rows["coInsurance"] = [{**diagnostic, "percent": "0.20", "priorAuthIndicator": "NOT_REQUIRED"}]
        rows["outOfPocket"] = [{**member, "service": {"system": "STC", "value": "30"},
                               "amount": "90", "timePeriod": "REMAINING"}]
        return {"outcome": "complete", "payload": payload}

    monkeypatch.setattr(stedi.Client, "check", AsyncMock(side_effect=submit))

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            reply = await client.post("/api/staff/prebooking-estimate/check", json={**REQUEST,
                "payer_id": payer["stediId"], "insurer_text": payer["displayName"], "visit_type": "established",
                "reason": "Nerve conduction studies CPT 95909 with established office visit CPT 99213",
                "selected_services": [{"code": "95909", "units": 1}, {"code": "99213", "units": 1}]})
            assert reply.status_code == 200, reply.text
            return reply.json()

    result = asyncio.run(check())
    collection = result["collection"]
    assert collection["amount_cents"] == 2000, result
    assert collection["scenario"]["services"] == [{"code": "95909", "units": 1}]
    assert collection["estimated_patient_responsibility_cents"] is None
    assert "service_coverage" in result["financial_gaps"]
    assert result["booking_readiness"]["status"] == "verification_required"
    assert result["payer_call"] is not None


def test_member_dob_first_check_avoids_unnecessary_identity_research(monkeypatch):
    app, payer_calls, _ = fixture_app(monkeypatch)
    identity_lookup = AsyncMock(side_effect=AssertionError("No speculative identity lookup before a successful payer check"))
    monkeypatch.setattr(staff_prebooking.prebooking_identity_recovery, "discover", identity_lookup)
    original = stedi.Client.check
    timeline = []
    async def check(body):
        timeline.append("check")
        if len(timeline) == 1:
            assert "name" not in body["subscriber"]
        return await original(body)
    async def policy(*args, **kwargs):
        timeline.append("policy")
        return None
    monkeypatch.setattr(stedi.Client, "check", AsyncMock(side_effect=check))
    monkeypatch.setattr(staff_prebooking.prebooking_ecw, "policy", AsyncMock(side_effect=policy))
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.post("/api/staff/prebooking-estimate/check", json=REQUEST)
    reply = asyncio.run(run())
    assert reply.status_code == 200, reply.text
    result = reply.json()
    assert timeline[0] == "check"
    identity_lookup.assert_not_awaited()
    assert payer_calls == ["30", "98"]
    assert result["patient_given_name"] == PERSON["given_name"]
    assert result["coverage"]["status"] == "active_today"
    assert result["collection"]["amount_cents"] == 500


def test_directory_proven_response_alias_keeps_independent_service_evidence():
    from app.insurance import prebooking_requirements, prebooking_evidence
    from app.insurance.stedi_benefits.linked import same_member_and_medical_plan
    route = {"stediId": "QDTRP", "primaryPayerId": "84980", "aliases": ["SYNTHETIC-ALIAS"]}
    direct = {**payer_response("30"), "payerId": "84980"}
    service = {**payer_response("98"), "payerId": "SYNTHETIC-ALIAS"}
    assert prebooking_requirements.same_payer(direct, route)
    assert prebooking_requirements.same_payer(service, route)
    direct = prebooking_requirements.bind_route(direct, route)
    service = prebooking_requirements.bind_route(service, route)
    assert direct["payerId"] == "84980" and service["payerId"] == "SYNTHETIC-ALIAS"
    assert same_member_and_medical_plan(direct, service)
    assert prebooking_evidence.bound_service_reply(direct, service, PERSON, route, NPI)
    other = {**service, "payerId": "UNRELATED"}
    assert not prebooking_requirements.same_payer(other, route)
    assert not same_member_and_medical_plan(direct, other)


def test_member_first_recovers_required_identity_after_correctable_payer_rejection(monkeypatch):
    app, payer_calls, _ = fixture_app(monkeypatch)
    order = []
    original = stedi.Client.check
    async def check(body):
        order.append("check")
        if len(order) == 1:
            assert "name" not in body["subscriber"]
            return {"outcome": "payer_error", "payload": {"errors": [{"code": "73", "location": "SUBSCRIBER", "followupAction": "C"}]}}
        assert body["subscriber"]["name"]["person"]["firstName"] == PERSON["given_name"]
        return await original(body)
    async def discover(*args, **kwargs):
        order.append("discover")
        return staff_prebooking.prebooking_identity.Resolution("matched", {**PERSON, "relationship": "self"})
    monkeypatch.setattr(stedi.Client, "check", AsyncMock(side_effect=check))
    monkeypatch.setattr(staff_prebooking.prebooking_identity_recovery, "discover", AsyncMock(side_effect=discover))
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.post("/api/staff/prebooking-estimate/check", json=REQUEST)
    reply = asyncio.run(run())
    assert reply.status_code == 200, reply.text
    assert order == ["check", "discover", "check", "check"]
    assert payer_calls == ["30", "98"]
    result = reply.json()
    assert result["coverage"]["status"] == "active_today" and result["collection"]["amount_cents"] == 500


def test_raw_271_route_alias_can_restore_omitted_financial_rows():
    from app.insurance import prebooking_requirements
    route = {"stediId": "QDTRP", "primaryPayerId": "84980"}
    payload = {**payer_response("98", x12=RAW.replace("PI*60054", "PI*QDTRP")),
               "payerId": "84980", "payer": {"identification": "84980"}}
    payload = prebooking_requirements.bind_route(payload, route)
    enriched = prebooking_271.recover(payload, PERSON, NPI)
    assert enriched and any(row.get("code") == "B" for row in enriched["_prebooking_raw_rows"])
    unverified = {**payload, "x12": payload["x12"].replace("PI*QDTRP", "PI*UNRELATED")}
    assert prebooking_271.recover(unverified, PERSON, NPI) is None


def test_calculator_failure_is_explicitly_unavailable_not_claim_first(monkeypatch):
    app, _, _ = fixture_app(monkeypatch)
    monkeypatch.setattr(staff_prebooking, "reprice", AsyncMock(return_value=(None, payer_response("98"), set())))

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/api/staff/prebooking-estimate/check", json=REQUEST)
        assert response.status_code == 200
        return response.json()

    result = asyncio.run(run())
    assert result["collection"]["decision"] == "unavailable"
    assert result["collection"]["amount_cents"] is None
    assert result["recovery_reason"] == "calculation_evidence"


def test_current_inactive_payer_reply_takes_precedence_over_saved_active_chart(monkeypatch):
    app, _, _ = fixture_app(monkeypatch)
    chart = {**PERSON, "source": {"_patient_id": "fixture"}, "insurer_text": "Aetna"}
    monkeypatch.setattr(staff_prebooking.prebooking_ecw, "policy", AsyncMock(return_value=chart))
    saved = AsyncMock(return_value={"active": True})
    monkeypatch.setattr(staff_prebooking.prebooking_ecw, "saved_coverage", saved)
    inactive = payer_response("30")
    inactive["plans"][0]["benefits"]["statuses"][0]["status"] = "INACTIVE_COVERAGE"
    monkeypatch.setattr(stedi.Client, "check", AsyncMock(return_value={"outcome": "complete", "payload": inactive}))
    monkeypatch.setattr(staff_prebooking.prebooking_recovery, "recover", AsyncMock(return_value=None))

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.post("/api/staff/prebooking-estimate/check", json=REQUEST)

    response = asyncio.run(check())
    assert response.status_code == 200
    result = response.json()
    assert result["coverage"]["status"] == "inactive_today"
    assert result["eligibility_verification"] == "verified_inactive"
    assert result["collection"]["decision"] == "hold"
    assert result["collection"]["amount_cents"] == 0
    assert result["collection"]["estimated_patient_responsibility_cents"] is None
    assert result["offer_patient_card"] is True
    saved.assert_not_awaited()
