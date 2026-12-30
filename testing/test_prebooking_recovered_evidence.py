"""Deidentified regression scenarios for prospective eligibility recovery."""
from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.api.routers.staff_flow import staff_prebooking_financial_recovery
from app.insurance import (commercial, payer_allowance, prebooking_cash,
                           prebooking_card_evidence, prebooking_secondary)
from app.insurance.stedi_benefits import accumulators
from test_prebooking_financial_agent import DAY, NPI, OFFICE, PAYER, PERSON, payer_response


@pytest.mark.parametrize("tier,mode,deductible,oop,expected", [
    ("in_network", "embedded", 2000, 5500, 3600),
    ("in_network", "aggregate", 6000, 5500, 5500),
    ("out_of_network", "embedded", 7000, 7500, 7500),
    ("out_of_network", "aggregate", 9000, 8000, 8000),
])
def test_household_accumulators_price_the_verified_tier(tier, mode, deductible, oop, expected):
    payload = payer_response("98")
    fields = payload["plans"][0]["benefits"]

    def dated(network, level, period, dollars):
        return {"coverageLevel": level, "network": {"indicator": network}, "timePeriod": period,
                "amount": dollars, "service": {"system": "STC", "value": "30"},
                "dates": {"benefitBegin": "2026-01-01", "benefitEnd": DAY}}

    for field, near, far in (("deductible", (20, 60), (70, 90)), ("outOfPocket", (55, 55), (75, 80))):
        fields[field] = [
            dated("IN_NETWORK", "INDIVIDUAL", "CALENDAR_YEAR", "100"),
            dated("IN_NETWORK", "INDIVIDUAL", "YEAR_TO_DATE", str(100 - near[0])),
            dated("IN_NETWORK", "FAMILY", "REMAINING", str(near[1])),
            dated("OUT_OF_NETWORK", "INDIVIDUAL", "REMAINING", str(far[0])),
            dated("OUT_OF_NETWORK", "FAMILY", "REMAINING", str(far[1])),
        ]
    terms = {"active": True, "coverage_level": "individual", "network_status": tier,
             "network_source": "payer_participation_message", "network_evidence_ids": ["provider-proof"],
             "deductible_applies": True, "coinsurance_percent": "20", "review_reasons": []}
    rules = {"deductible_family_rule": mode, "oop_family_rule": mode, "cost_share": "coinsurance",
             "allowed_basis": "payer_out_of_network"}
    accumulators.apply(terms, payload, "98", "99204", DAY, rules)
    assert terms["deductible_remaining_cents"] == deductible
    assert terms["oop_remaining_cents"] == oop
    assert terms["deductible_balance_scope"] == terms["oop_balance_scope"] == mode
    recovered = terms["accumulator_evidence"]["deductible"]["in_network"]["individual"]
    assert (recovered["annual_cents"], recovered["accumulated_cents"], recovered["remaining_cents"]) == (10000, 8000, 2000)
    assert recovered["source_id"] == "plans[0].benefits.deductible[0]+plans[0].benefits.deductible[1]"
    price = commercial.estimate([{"code": "99204", "allowed_cents": 10000, "units": 1,
        "allowed_source": "payer_out_of_network", "rate_id": "verified-rate"}], terms, rules)
    assert price["patient_cents"] == expected
    assert price["plan_cents"] == 10000 - expected


def test_distinguishes_waived_zero_and_missing_deductible_or_oop():
    line = [{"code": "99204", "allowed_cents": 12000, "units": 1}]
    terms = {"active": True, "coverage_level": "individual", "network_status": "in_network",
             "coinsurance_percent": "0", "deductible_applies": False}
    assert commercial.estimate(line, terms, {"cost_share": "coinsurance"})["patient_cents"] == 0
    with pytest.raises(commercial.CommercialError, match="out-of-pocket"):
        commercial.estimate(line, {**terms, "coinsurance_percent": "20"}, {"cost_share": "coinsurance"})
    with pytest.raises(commercial.CommercialError, match="deductible"):
        commercial.estimate(line, {**terms, "deductible_applies": None}, {"cost_share": "coinsurance"})


@pytest.mark.parametrize("variant,quote", [
    ("exact", 19000), ("copay", None), ("wrong_pos", None), ("modified", None), ("conditional", None),
])
def test_electronic_oon_rate_requires_explicit_exact_allowance(variant, quote):
    source = payer_response("98")
    row_kind = "coPayment" if variant == "copay" else "benefitDescription"
    source["plans"][0]["benefits"][row_kind] = [{
        "service": {"system": "CPT", "value": "99204"}, "network": {"indicator": "OUT_OF_NETWORK"},
        "amount": "190", "placesOfService": [{"code": "22" if variant == "wrong_pos" else "11"}],
        "messages": ["Out-of-network allowed amount per unit", *(
            ["Subject to another limitation"] if variant == "conditional" else [])],
    }]
    line = {"id": "office", "code": "99204", "units": 2,
            "modifiers": ["25"] if variant == "modified" else []}
    rates = payer_allowance.electronic_rates({"_procedure_payloads": {"office": source}}, [line],
        service_date=DAY, provider_npi=NPI, place_of_service="11", patient_binding="patient", product_binding="product")
    if quote is None:
        assert rates == []
    else:
        assert rates[0]["allowed_cents"] == quote
        assert rates[0]["source_reference"].endswith("plans[0].benefits.benefitDescription[0]")
        assert len(payer_allowance.reconcile_quotes([rates[0]], rates)) == 1
        assert len(payer_allowance.reconcile_quotes([{**rates[0], "allowed_cents": 1000}], rates)) == 2


@pytest.mark.parametrize("name,checked_mode", [("Standard Medigap Plan G", "standard_medigap"),
    ("High-deductible Medigap Plan G", None)])
def test_medicare_secondary_recovery_checks_the_current_policy(monkeypatch, name, checked_mode):
    primary = payer_response("30")
    primary["payerId"] = primary["payer"]["identification"] = "CMS"
    medicare = {"stediId": "CMS", "primaryPayerId": "CMS", "displayName": "Medicare Part B"}
    supplement = {"stediId": "12345", "displayName": "Example Supplement"}
    secondary = payer_response("30")
    secondary["payerId"] = secondary["payer"]["identification"] = "12345"
    secondary["subscriber"]["memberId"] = "SYNTHETIC-ALT"
    secondary["plans"][0]["name"] = name
    secondary["plans"][0]["benefits"].pop("limitations")
    policy = {"order": 1, "other_policies": [{**PERSON, "member_id": "SYNTHETIC-ALT",
               "insurer_text": "Example Supplement", "relationship": "self", "order": 2}]}
    roles = {"primacy_determined": True, "payer_roles": [
        {"role": "Primary Payer", "payer_name": "Medicare Part B"},
        {"role": "Secondary Payer", "payer_name": "Example Supplement"}]}
    monkeypatch.setattr(prebooking_secondary.stedi_payers, "search_payer", AsyncMock(return_value=supplement))
    mocked = AsyncMock(return_value=({"npi": NPI}, {"outcome": "complete", "payload": secondary}))
    monkeypatch.setattr(prebooking_secondary.prebooking_recovery, "general_check", mocked)
    if not checked_mode:
        monkeypatch.setattr(prebooking_secondary.prebooking_recovery, "check", AsyncMock(return_value={"outcome": "unavailable"}))
    client = SimpleNamespace(settings=SimpleNamespace(api_key="synthetic"), transport=None)
    result = asyncio.run(prebooking_secondary.verify(client, medicare, primary, PERSON, {"npi": NPI},
        policy, roles, DAY, None, OFFICE, [{"id": "office", "code": "99204", "units": 1}], []))
    assert result["ordered"] and result.get("mode") == checked_mode
    assert mocked.await_args.args[1]["member_id"] == "SYNTHETIC-ALT"
    assert mocked.await_args.args[2] == supplement


def test_bound_card_reader_recovers_clinic_identity_without_staff_names(monkeypatch):
    from app.api.routers.commercial_flow import commercial_previsit_card_hints

    monkeypatch.setattr(prebooking_card_evidence.prebooking_ecw, "_linked_patient", lambda *_: {
        **PERSON, "id": "synthetic-chart"})
    monkeypatch.setattr(prebooking_card_evidence.prebooking_ecw, "corroborate", AsyncMock(return_value=None))
    reader = AsyncMock(return_value={"fields": {"member_name": "Pat Example", "member_id": PERSON["member_id"],
        "payer": "Aetna"}, "count": 1})
    monkeypatch.setattr(commercial_previsit_card_hints, "_read_card_hints", reader)
    inquiry = {**PERSON, "given_name": "", "family_name": ""}
    recovered = asyncio.run(prebooking_card_evidence.recover("synthetic-practice", inquiry, PAYER, DAY))
    assert recovered == {"given_name": "Pat", "family_name": "Example"}
    assert reader.await_args.args[0]["patient_id"] == "synthetic-chart"
    reader.return_value["fields"]["member_id"] = "OTHER"
    assert asyncio.run(prebooking_card_evidence.recover("synthetic-practice", inquiry, PAYER, DAY)) is None


def test_recovery_recalculates_after_library_unlocks_next_evidence_step(monkeypatch):
    calls = []
    line = {"id": "office", "code": "99204", "units": 1}
    primary = payer_response("98")
    primary["subscriber"]["dates"] = {"service": {"start": DAY}}
    targeted = payer_response("98")
    targeted["subscriber"]["dates"] = {"service": {"start": DAY}}
    targeted["plans"][0]["benefits"]["coPayment"] = [{
        "amount": "27", "service": {"system": "CPT", "value": "99204"}, "timePeriod": "VISIT",
        "coverageLevel": "INDIVIDUAL", "network": {"indicator": "IN_NETWORK"}}]

    def calculate(*args):
        payload = args[-3]
        has_library = "library" in calls
        if has_library and payload.get("_procedure_payloads"):
            return {"collection": {"amount_cents": 2700}, "financial_gaps": []}
        return {"collection": {"amount_cents": None}, "financial_gaps": ["cost_sharing" if has_library else "clinic_rate"]}

    def library(*_):
        calls.append("library")
        return {"applicable_rates": 1}

    monkeypatch.setattr(staff_prebooking_financial_recovery.prebooking_library, "inspect", library)
    inquiry = AsyncMock(return_value={"outcome": "complete", "payload": targeted})
    monkeypatch.setattr(staff_prebooking_financial_recovery.prebooking_recovery, "check", inquiry)
    result, evidence, missing = asyncio.run(staff_prebooking_financial_recovery.reprice(calculate,
        practice_id="synthetic-practice", details=PERSON, context=OFFICE, payer=PAYER, provider={"npi": NPI},
        payload=primary, service_date=DAY, lines=[line], client=None, check_ids=[], unresolved=set(),
        provisional=False, uncertain=False))
    assert calls == ["library"]
    assert missing == set()
    assert result["collection"]["amount_cents"] == 2700
    assert evidence["_procedure_payloads"]["office"]["plans"][0]["benefits"]["coPayment"][0]["amount"] == "27"
    inquiry.assert_awaited_once()


def test_alternate_payer_call_is_scoped_and_never_serializes_private_evidence():
    result = {"coverage": {"status": "active_today"}, "collection": {"amount_cents": None},
        "financial_gaps": ["secondary_coverage"], "coordination_status": "secondary_verified", "place_of_service": "11",
        "_secondary_contact": {"payer": {"displayName": "Example Supplemental",
            "phoneNumber": "1-800-555-0140"}, "payload": {"private": "patient-bound"}}}
    response = prebooking_cash.finalize(result, "synthetic-practice", PAYER, DAY,
                                       [{"code": "95886", "units": 2, "modifiers": ["26"]}])
    assert response["payer_call"]["phone"] == "1-800-555-0140"
    assert response["payer_call"]["missing_information"] == ["secondary_coverage"]
    assert "95886 × 2 modifiers 26" in response["payer_call"]["script"]
    assert "POS 11" in response["payer_call"]["script"]
    assert "_secondary_contact" not in response


@pytest.mark.parametrize("permission,expected,capped", [
    (None, 2800, None), ("prohibited", 2800, 0), ("permitted", 4300, 1500),
])
def test_out_of_network_visit_uses_own_tier_and_separately_authorized_balance(monkeypatch, permission, expected, capped):
    from app.api.routers.staff_flow import staff_prebooking_pricing
    from test_prebooking_financial_agent import PRACTICE, fixture_app

    fixture_app(monkeypatch)
    line = {"id": "office", "code": "99204", "units": 1, "modifiers": []}
    body = {**PERSON, "visit_type": "new", "reason": "Office consultation", "appointment_id": "same-appointment"}
    payer = {**PAYER, "displayName": "Example Health", "stediId": "EXAMPLE"}
    primary = payer_response("30")
    primary["payerId"] = primary["payer"]["identification"] = "EXAMPLE"
    primary["plans"][0]["name"] = "Example Exact PPO"
    benefits = primary["plans"][0]["benefits"]
    benefits["limitations"][0]["messages"] = ["Provider ID you entered is out of network."]
    targeted = payer_response("98")
    targeted["payerId"] = targeted["payer"]["identification"] = "EXAMPLE"
    targeted["plans"][0]["name"] = "Example Exact PPO"
    scoped = targeted["plans"][0]["benefits"]
    scoped.pop("limitations")
    medical = {"service": {"system": "STC", "value": "30"}, "timePeriod": "REMAINING"}
    individual = {"coverageLevel": "INDIVIDUAL", "network": {"indicator": "OUT_OF_NETWORK"}}
    scoped["coInsurance"] = [{**individual, "percent": ".3", "service": {"system": "CPT", "value": "99204"},
                              "priorAuthIndicator": "NOT_REQUIRED", "messages": ["No referral required"]},
                             {**individual, "network": {"indicator": "IN_NETWORK"}, "percent": ".05",
                              "service": {"system": "STC", "value": "98"}}]
    scoped["deductible"] = [{**individual, **medical, "amount": "0"}]
    scoped["outOfPocket"] = [{**individual, **medical, "amount": "100"}]
    scoped["benefitDescription"] = [{**individual, "service": {"system": "CPT", "value": "99204"},
        "amount": "110", "messages": ["Out-of-network allowed amount per unit"], "placesOfService": [{"code": "11"}]}]
    primary["_procedure_payloads"] = {"office": targeted}
    policy = {"mode": "collect_supported_advance", "approved_by": "synthetic-admin", "approved_at": DAY,
              "reference": "approved-oon-collection-policy", "allow_supported_oon_advance": True}
    monkeypatch.setattr(staff_prebooking_pricing.prebooking_collection.commercial_store, "list_connections", lambda *_: [
        {"stedi_payer_id": "EXAMPLE", "rules": {"collection_policy": policy}}])

    def saved(_practice, _details, _context, pid, day, _lines, patient_binding, product):
        result = {"payments": {"amount_cents": 500, "reference": "verified-payment"}}
        if permission:
            result["payer_allowances"] = {"office": {"id": "matched-payer-quote", "actor_id": "admin",
                "channel": "payer_document", "reference": "payer-quote-reference", "payer_id": pid,
                "verified_at": day, "valid_through": day, "service_date": day,
                "provider_npi": NPI, "place_of_service": "11", "code": "99204", "units": 1, "modifiers": "",
                "product_binding": product, "patient_binding": patient_binding, "unit_allowed_cents": 11000,
                "balance_billing": {"permission": permission,
                    "max_additional_cents": 1500 if permission == "permitted" else 0,
                    "compliance_reference": "approved-visit-authorization", "charge_reference": "approved-charge"}}}
        return result

    monkeypatch.setattr(staff_prebooking_pricing.prebooking_saved_financials, "review", saved)
    monkeypatch.setattr(staff_prebooking_pricing.prebooking_collection, "contract_blocker", lambda *_, **kwargs: None)
    result = staff_prebooking_pricing._estimate_from_payer(
        PRACTICE, body, OFFICE, payer, {"npi": NPI}, primary, DAY, [line])
    assert result["network_status"] == "out_of_network"
    assert result["allowed_total_cents"] == 11000
    assert result["patient_max_cents"] == 3300
    assert result["plan_total_cents"] == 7700
    assert result["collection"]["amount_cents"] == expected, result
    assert result["collection"].get("balance_billing_cents") == capped
    assert Decimal(result["lines"][0]["benefits"]["coinsurance_percent"]) == 30
    assert result["lines"][0]["rate_source"].startswith("Payer quote " if permission else "Stedi 271 ")


def test_exhausted_limit_is_independent_of_rate_only_for_explicit_covered_service():
    from app.insurance import prebooking_collection

    response = payer_response("98")
    row = {"status": "ACTIVE_COVERAGE", "service": {"system": "CPT", "value": "99204"},
           "placesOfService": [{"code": "11"}], "dates": {"benefitEnd": DAY}}
    response["plans"][0]["benefits"]["statuses"].append(row)
    line = {"id": "office", "code": "99204", "units": 1}
    price = {"lines": [{"id": "office", "benefits": {"active": True, "oop_id": "scoped-0",
                                                  "oop_remaining_cents": 0}}]}
    evidence = {"_procedure_payloads": {"office": response}}
    scoped = prebooking_collection.covered_zero_without_allowance
    assert scoped(evidence, price, [line], DAY, "11")
    assert not scoped(evidence, price, [line], DAY, "22")
    row["dates"]["benefitEnd"] = "2026-01-01"
    assert not scoped(evidence, price, [line], DAY, "11")


def test_named_secondary_discovery_does_not_select_the_primary_or_another_policy(monkeypatch):
    from app.insurance import prebooking_discovery, stedi_discovery

    def item(payer, identifier, member):
        return {"payer": {"name": payer, "identification": identifier}, "subscriber": {"memberId": member}}

    items = [item("Primary Health", "10001", "PRIMARY"), item("Second Health", "10002", "SECOND")]
    calls = []

    def response(request):
        calls.append((request.method, request.url.path))
        return httpx.Response(200, json={"status": "COMPLETE", "items": items})

    monkeypatch.setattr(stedi_discovery, "request_body", lambda *_: {"synthetic": True})
    monkeypatch.setattr(stedi_discovery, "candidates", lambda *_: [
        {"index": i, "active_medical": True, "identity_status": "MATCHED", "member_id": itm["subscriber"]["memberId"]}
        for i, itm in enumerate(items)])
    monkeypatch.setattr(stedi_discovery, "active_policy_count", lambda matching, *_: len(matching))
    monkeypatch.setattr(stedi_discovery, "parse_discovery_candidate", lambda entry: {
        "payer": entry["payer"]["name"], "payer_identifier": entry["payer"]["identification"],
        "member_id": entry["subscriber"]["memberId"], "relationship": "self"})
    route = AsyncMock(return_value={"stediId": "10002", "displayName": "Second Health"})
    monkeypatch.setattr(prebooking_discovery.stedi_payers, "search_payer", route)
    opts = {"transport": httpx.MockTransport(response)}
    inquiry = {**PERSON, "member_id": "", "service_date": DAY}
    assert asyncio.run(prebooking_discovery.lookup(inquiry, NPI, "synthetic", **opts))["status"] == "multiple"
    matched = asyncio.run(prebooking_discovery.lookup(inquiry, NPI, "synthetic", named_payer="Second Health", **opts))
    assert matched["member_id"] == "SECOND" and matched["payer_id"] == "10002"
    route.assert_awaited_once()
    assert route.await_args.args[:2] == ("Second Health", ["10002"])
    assert len(calls) == 2 and all(method == "POST" for method, _ in calls)


def test_exact_current_payer_medicaid_protection_suppresses_positive_collection():
    from app.insurance import identity, prebooking_collection

    payload = payer_response("30")
    person = {"patient_first": PERSON["given_name"], "patient_last": PERSON["family_name"],
              "patient_birth_date": PERSON["birth_date"], "member_id": PERSON["member_id"],
              "relationship": "self", "payer_id": PAYER["stediId"]}
    comparison = identity.compare(payload, person)
    status = payload["plans"][0]["benefits"]["statuses"][0]
    status["messages"] = ["Member cannot be balanced billed for medical copayments, coinsurance or deductibles on this Plan.",
                          "Member is cost-share protected by the state Medicaid."]
    benefits = commercial.normalize_stedi_271(payload, "30", False, service_date=DAY)
    protected = prebooking_collection.payer_cost_share_protection(payload, benefits, comparison, DAY, NPI)
    assert protected
    final = prebooking_cash.finalize({"coverage": {"status": "active_today"}, "cost_share_protected": protected,
        "collection": {"amount_cents": 2800}, "patient_min_cents": 2800, "patient_max_cents": 2800},
        "practice", PAYER, DAY, [{"code": "99204", "units": 1}])
    assert final["collection"]["decision"] == "protected"
    assert final["collection"]["amount_cents"] == 0 and final["patient_max_cents"] is None
    status["messages"].pop()
    assert not prebooking_collection.payer_cost_share_protection(payload, benefits, comparison, DAY, NPI)


@pytest.mark.parametrize("separate_cap,mode,expected", [(False, None, 0), (True, None, None), (False, "aggregate", 500000)])
def test_member_specific_exhausted_individual_medical_limit(separate_cap, mode, expected):
    payload = payer_response("98")
    rows = payload["plans"][0]["benefits"]["outOfPocket"] = []
    for level, annual, remaining in (("INDIVIDUAL", 5000, 0), ("FAMILY", 10000, 5000)):
        for period, amount in (("CALENDAR_YEAR", annual), ("REMAINING", remaining)):
            rows.append({"coverageLevel": level, "network": {"indicator": "IN_NETWORK"},
                         "service": {"system": "STC", "value": "30"}, "amount": str(amount), "timePeriod": period})
    terms = {"active": True, "coverage_level": "individual", "network_status": "in_network",
             "deductible_applies": False, "oop_annual_cents": 500000, "oop_remaining_cents": 0,
             "oop_id": "plans[0].benefits.outOfPocket[1]", "separate_copay_limit": separate_cap, "review_reasons": []}
    accumulators.apply(terms, payload, "98", "99214", DAY, {"oop_family_rule": mode})
    assert terms["oop_remaining_cents"] == expected
    if expected == 0:
        assert terms["oop_balance_scope"] == "individual_limit_met"
        assert commercial.estimate([{"code": "99214", "allowed_cents": 10656, "units": 1}],
                                   {**terms, "copay_cents": 4000}, {"cost_share": "payer_returned"})["patient_cents"] == 0


@pytest.mark.parametrize("day,expected", [("2026-10-01", True), ("2026-12-18", False)])
def test_qmb_enrollment_is_dated_by_cob_period(day, expected):
    from app.insurance.stedi_benefits.qmb import current_ids
    source = payer_response("30")
    source["plans"][0]["benefits"]["otherOrAdditionalPayer"] = [{"insuranceTypeCode": "QM",
        "dates": {"coordinationOfBenefits": {"start": "2026-01-01", "end": "2026-11-30"}}}]
    assert bool(current_ids(source, day)) is expected


def test_qualified_beneficiary_period_omitted_from_json_is_recovered():
    from app.insurance import prebooking_271
    from app.insurance.stedi_benefits.qmb import current_ids
    from testing.test_prebooking_financial_agent import RAW
    raw = RAW.replace("SE*11*0001~", "EB*R***QM*State QMB Plan~DTP*290*RD8*20260101-20261231~SE*13*0001~")
    payload = payer_response("30", x12=raw)
    recovered = prebooking_271.recover(payload, PERSON, NPI)
    assert recovered and current_ids(recovered, DAY)
    assert current_ids(recovered, "2027-01-01") == []


def test_exact_procedure_deductible_waiver_overrides_plan_wide_deductible():
    payload = payer_response("30")
    benefits = payload["plans"][0]["benefits"]
    standard = {"coverageLevel": "INDIVIDUAL", "network": {"indicator": "IN_NETWORK"}}
    benefits["deductible"] = [
        {**standard, "service": {"system": "STC", "value": "30"}, "timePeriod": "CALENDAR_YEAR", "amount": "500"},
        {**standard, "service": {"system": "CPT", "value": "64612"}, "timePeriod": "CALENDAR_YEAR", "amount": "0"},
    ]
    benefits["coPayment"] = [{**standard, "service": {"system": "CPT", "value": "64612"}, "amount": "50"}]
    benefits["coInsurance"] = [{**standard, "service": {"system": "CPT", "value": "64612"}, "percent": "0"}]
    benefits["outOfPocket"] = [{**standard, "service": {"system": "STC", "value": "30"}, "timePeriod": "REMAINING", "amount": "2846.09"}]
    terms = commercial.normalize_stedi_271(payload, "30", True, procedure_code="64612", service_date=DAY, place_of_service="11")
    assert terms["deductible_applies"] is False
    assert terms["deductible_applicability_ids"] == ["plans[0].benefits.deductible[1]"]
    terms.update(network_status="in_network", requires_review=False)
    assert commercial.estimate([{"code": "64612", "allowed_cents": 8971, "units": 1}], terms,
                               {"cost_share": "payer_returned"})["patient_cents"] == 5000


def test_medicare_protection_uses_payer_returned_mbi_and_dated_enrollment(monkeypatch):
    from app.insurance import prebooking_secondary, prebooking_recovery, stedi_payers, stedi
    from app.insurance import prebooking_transaction_lookup
    monkeypatch.setattr(prebooking_transaction_lookup, "retained_exact", AsyncMock(return_value=[]))
    mbi = "1EG4TE5MK72"
    primary = payer_response("30")
    primary["plans"][0]["name"] = "Example Medicare Advantage PPO"
    primary["plans"][0]["benefits"]["otherOrAdditionalPayer"] = [{"additionalInformation": {"mbi": mbi}}]
    medicare = {"stediId": "CMS", "primaryPayerId": "CMS", "displayName": "Medicare Part B"}
    monkeypatch.setattr(stedi_payers, "search_payer", AsyncMock(return_value=medicare))
    secondary = payer_response("30")
    secondary.update(payerId="CMS", payer={"identification": "CMS"})
    secondary["subscriber"]["memberId"] = mbi
    secondary["plans"][0]["benefits"]["otherOrAdditionalPayer"] = [{"insuranceTypeCode": "QM",
        "dates": {"coordinationOfBenefits": {"start": "2026-01-01", "end": DAY}}}]
    inquiry = AsyncMock(return_value=({"npi": NPI}, {"outcome": "complete", "payload": secondary}))
    monkeypatch.setattr(prebooking_recovery, "general_check", inquiry)
    client = stedi.Client(stedi.Settings("production", "example"))
    assert prebooking_secondary.medicare_member_identifier(primary, PERSON) == mbi
    proof = asyncio.run(prebooking_secondary.verify_medicare_protection(client, primary, PERSON, OFFICE, DAY, DAY, []))
    assert proof["status"] == "qmb" and proof["service_date"] == DAY
    assert inquiry.await_args.args[1]["member_id"] == mbi
    assert inquiry.await_args.args[4] == OFFICE["billing_npi"]
    assert primary["subscriber"]["memberId"] == PERSON["member_id"]


@pytest.mark.parametrize("source,expected", [
    ("plan_information", "1EG4TE5MK72"),
    ("benefits_information", "1EG4TE5MK72"),
    ("conflicting", None),
    ("unrelated_member", None),
])
def test_medicare_protection_recovers_documented_legacy_mbi_sources(source, expected):
    """Stedi's supported 271 layouts expose HIC numbers for the bound member."""
    primary = payer_response("30")
    primary["plans"][0]["name"] = "Example Medicare Advantage PPO"
    if source in {"plan_information", "conflicting", "unrelated_member"}:
        primary["planInformation"] = {"hicNumber": "1EG4TE5MK72"}
    if source in {"benefits_information", "conflicting"}:
        primary["benefitsInformation"] = [{"code": "R", "serviceTypeCodes": ["30"],
            "benefitsAdditionalInformation": {"hicNumber": "1EG4TE5MK72" if source == "benefits_information" else "2EG4TE5MK72"}}]
    if source == "unrelated_member":
        primary["subscriber"]["memberId"] = "ANOTHER-MEMBER"
    assert prebooking_secondary.medicare_member_identifier(primary, PERSON) == expected


@pytest.mark.parametrize("variant,expected", [("raw_only", "1EG4TE5MK72"), ("conflicting", None),
                                               ("different_raw_provider", None), ("related_entity", None),
                                               ("wrong_dob", None)])
def test_qmb_recovery_reads_verified_raw_medicare_identifier(variant, expected):
    primary = payer_response("30")
    primary["plans"][0]["name"] = "Example Medicare Advantage PPO"
    mbi = "1EG4TE5MK72"
    provider = "1234567890" if variant == "different_raw_provider" else NPI
    dob = "19800102" if variant == "wrong_dob" else PERSON["birth_date"].replace("-", "")
    reference = f"REF*F6*{mbi}~"
    if variant == "related_entity":
        reference = f"LS*2120~NM1*PR*2*RELATED*****PI*OTHER~{reference}LE*2120~"
    if variant == "conflicting":
        primary["subscriber"]["additionalInformation"] = {"mbi": "2EG4TE5MK72"}
    primary["x12"] = (f"ST*271*0001~HL*1**20*1~NM1*PR*2*EXAMPLE*****PI*{primary['payerId']}~"
                     f"HL*2*1*21*1~NM1*1P*2*EXAMPLE CLINIC*****XX*{provider}~"
                     f"HL*3*2*22*0~NM1*IL*1*EXAMPLE*PAT****MI*{PERSON['member_id']}~DMG*D8*{dob}~"
                     f"{reference}SE*10*0001~")
    assert prebooking_secondary.medicare_member_identifier(primary, PERSON) == expected


def test_hets_clearance_contains_verification_timestamp(monkeypatch):
    from datetime import datetime
    from app.insurance import prebooking_secondary, prebooking_recovery, prebooking_271, stedi_payers, stedi

    from app.insurance import prebooking_transaction_lookup
    monkeypatch.setattr(prebooking_transaction_lookup, "retained_exact", AsyncMock(return_value=[]))
    mbi = "1EG4TE5MK72"
    primary = payer_response("30")
    primary["plans"][0]["name"] = "Example Medicare Advantage PPO"
    primary["plans"][0]["benefits"]["otherOrAdditionalPayer"] = [{"additionalInformation": {"mbi": mbi}}]
    route = {"stediId": "CMS", "primaryPayerId": "CMS", "displayName": "Medicare Part B"}
    secondary = payer_response("30")
    secondary.update(payerId="CMS", payer={"identification": "CMS"})
    secondary["subscriber"]["memberId"] = mbi
    monkeypatch.setattr(stedi_payers, "search_payer", AsyncMock(return_value=route))
    monkeypatch.setattr(prebooking_recovery, "general_check", AsyncMock(return_value=(
        {"npi": NPI}, {"outcome": "complete", "payload": secondary})))
    monkeypatch.setattr(prebooking_271, "recover", lambda *_: secondary)
    monkeypatch.setattr(prebooking_271, "medicare_subscriber_identity", lambda *_: PERSON)
    monkeypatch.setattr(prebooking_271, "raw_provider_npis", lambda *_: {NPI})
    monkeypatch.setattr(stedi_payers, "active_part_b_271", lambda *_: True)
    client = stedi.Client(stedi.Settings("production", "example"))
    proof = asyncio.run(prebooking_secondary.verify_medicare_protection(client, primary, PERSON, OFFICE, DAY, None, []))
    assert proof["status"] == "not_qmb" and proof["service_date"] == DAY
    assert proof["reference"] == secondary["id"]
    assert datetime.fromisoformat(proof["verified_at"]).tzinfo is not None


@pytest.mark.parametrize("variant,expected", [("agreement", "not_qmb"), ("qmb_conflict", "unconfirmed"),
                                                ("unbound", "unconfirmed"), ("protected", "qmb"),
                                                ("exact_date_no_echo", "not_qmb"),
                                                ("conflicting_date_echo", "unconfirmed"),
                                                ("conflicting_raw_date", "unconfirmed"),
                                                ("historical_qmb_no_echo", "unconfirmed"),
                                                ("truncated_raw_no_echo", "unconfirmed"),
                                                ("no_raw_part_b", "unconfirmed"),
                                                ("protected_no_echo", "qmb"), ("surname_suffix", "not_qmb"),
                                                ("unrelated_surname", "unconfirmed"),
                                                ("conflicting_suffix", "unconfirmed"), ("raw_suffix_conflict", "unconfirmed")])
def test_hets_protection_reconciles_exact_retained_receipts_without_repeating_inquiry(monkeypatch, variant, expected):
    from app.insurance import prebooking_recovery, prebooking_transaction_lookup, stedi, stedi_payers

    mbi = "1EG4TE5MK72"
    primary = payer_response("30")
    primary["plans"][0]["name"] = "Example Medicare Advantage PPO"
    primary["subscriber"]["additionalInformation"] = {"mbi": mbi}
    cms = {"stediId": "CMS", "primaryPayerId": "CMS", "displayName": "Medicare Part B"}
    monkeypatch.setattr(stedi_payers, "search_payer", AsyncMock(return_value=cms))

    def retained(index, qmb=False):
        payload = payer_response("30")
        payload.update(id=f"ec_synthetic-hets-{index}", payerId="CMS", payer={"identification": "CMS"})
        payload["subscriber"]["memberId"] = mbi
        payload["subscriber"]["dates"] = {"service": {"start": DAY}}
        payload["plans"][0]["benefits"]["statuses"][0]["insuranceTypeCode"] = "MB"
        payload["x12"] = (
            "ST*271*0001~HL*1**20*1~NM1*PR*2*CMS*****PI*CMS~"
            f"HL*2*1*21*1~NM1*1P*2*EXAMPLE CLINIC*****XX*{NPI}~"
            f"HL*3*2*22*0~NM1*IL*1*EXAMPLE*PAT****MI*{mbi}~DMG*D8*19800101~"
            "EB*1**30*MB~SE*10*0001~")
        if qmb:
            payload["plans"][0]["benefits"]["otherOrAdditionalPayer"] = [{"insuranceTypeCode": "QM",
                "dates": {"coordinationOfBenefits": {"start": "2026-01-01", "end": DAY}}}]
        return payload

    replies = [retained(1, variant in {"protected", "protected_no_echo"}),
               retained(2, variant in {"qmb_conflict", "protected", "protected_no_echo"})]
    if variant == "unbound":
        replies[1]["subscriber"]["dateOfBirth"] = "1980-02-02"
    if variant in {"surname_suffix", "unrelated_surname", "conflicting_suffix", "raw_suffix_conflict"}:
        last = {"surname_suffix": "EXAMPLE JR", "unrelated_surname": "EXAMPLE XX",
                "conflicting_suffix": "EXAMPLE JR", "raw_suffix_conflict": "EXAMPLE SR"}[variant]
        for reply in replies:
            reply["subscriber"]["name"]["person"]["lastName"] = last
            reply["x12"] = reply["x12"].replace("EXAMPLE*PAT****MI", f"{last if variant != 'raw_suffix_conflict' else 'EXAMPLE JR'}*PAT****MI")
        if variant == "conflicting_suffix":
            primary["subscriber"]["name"]["person"]["suffix"] = "SR"
    if variant in {"exact_date_no_echo", "conflicting_raw_date", "historical_qmb_no_echo", "truncated_raw_no_echo",
                   "no_raw_part_b", "protected_no_echo"}:
        for reply in replies:
            reply["subscriber"].pop("dates")
    if variant == "conflicting_date_echo":
        replies[1]["subscriber"]["dates"] = {"service": {"start": "2026-01-01"}}
    if variant == "conflicting_raw_date":
        replies[1]["x12"] = replies[1]["x12"].replace("SE*10*0001~", "DTP*472*D8*20260101~SE*11*0001~")
    if variant == "historical_qmb_no_echo":
        replies[1]["x12"] = replies[1]["x12"].replace("SE*10*0001~", "EB*R***QM~DTP*290*RD8*20260101-20260131~SE*12*0001~")
    if variant == "truncated_raw_no_echo":
        replies[1]["x12"] = replies[1]["x12"].replace("SE*10*0001~", "")
    if variant == "no_raw_part_b":
        replies[1]["x12"] = replies[1]["x12"].replace("EB*1**30*MB~", "EB*1**30*MA~")
    lookup = AsyncMock(return_value=replies)
    monkeypatch.setattr(prebooking_transaction_lookup, "retained_exact", lookup)
    inquiry = AsyncMock(return_value=({"npi": NPI}, {"outcome": "unavailable"}))
    monkeypatch.setattr(prebooking_recovery, "general_check", inquiry)
    client = stedi.Client(stedi.Settings("production", "example"))
    proof = asyncio.run(prebooking_secondary.verify_medicare_protection(client, primary, PERSON, OFFICE, DAY, DAY, []))
    assert proof["status"] == expected
    assert lookup.await_args.kwargs["day"] == DAY
    assert lookup.await_args.args[1]["provider"]["npi"] == OFFICE["billing_npi"]
    inquiry.assert_not_awaited()
    if variant == "exact_date_no_echo":
        assert "HETS:verified_original_request_date" in proof["evidence_ids"]
        assert prebooking_secondary.scoped_hets_protection(replies[0], {**PERSON, "member_id": mbi},
                                                          NPI, DAY, DAY)["status"] == "unconfirmed"


def test_independent_billing_review_reassesses_evidence_before_new_inquiry(monkeypatch):
    from app.insurance import prebooking_runtime
    import json

    recovery = staff_prebooking_financial_recovery
    primary = payer_response("98")
    targeted = payer_response("98")
    targeted["subscriber"]["dates"] = {"service": {"start": DAY}}
    targeted["plans"][0]["benefits"]["coPayment"] = [{
        "amount": "27", "service": {"system": "CPT", "value": "99204"}, "timePeriod": "VISIT",
        "coverageLevel": "INDIVIDUAL", "network": {"indicator": "IN_NETWORK"}}]
    line = {"id": "office", "code": "99204", "units": 1}
    reviews, menus, library_reads = [], [], []

    def price(*args):
        evidence = args[-3]
        if evidence.get("_procedure_payloads"):
            return {"collection": {"amount_cents": 2700}, "financial_gaps": []}
        return {"collection": {"amount_cents": None}, "financial_gaps": ["cost_sharing"],
                "lines": [{"code": "99204", "units": 1, "allowed_cents": 10000, "benefits": {"copay_cents": None}}]}

    def model(messages, names):
        facts = json.loads(messages[-1]["content"][-1]["text"])
        menus.append(names)
        if "request_financial_evidence" in names:
            reviews.append(facts)
            name = "request_financial_evidence"
            choice = {"topic": "read_clinical_library" if not library_reads else "targeted_service_inquiry"}
        else:
            name = "review_financial_evidence" if "review_financial_evidence" in names else "targeted_service_inquiry"
            assert name in names
            choice = {key: values[0] for key, values in facts.get("tool_inputs", {}).get(name, {}).items()}
        return {"stopReason": "tool_use", "output": {"message": {"content": [
            {"toolUse": {"name": name, "toolUseId": f"choice-{len(menus)}", "input": choice}}]}}}

    def library(*_):
        library_reads.append(True)
        return {"applicable_rates": 1}

    monkeypatch.setattr(prebooking_runtime, "_converse", model)
    monkeypatch.setattr(recovery.prebooking_library, "inspect", library)
    inquiry = AsyncMock(return_value={"outcome": "complete", "payload": targeted})
    monkeypatch.setattr(recovery.prebooking_recovery, "check", inquiry)

    async def run():
        token = prebooking_runtime.current.set(prebooking_runtime.Execution({}))
        try:
            return await recovery.reprice(price, practice_id="synthetic-practice", details=PERSON.copy(),
                context=OFFICE, payer=PAYER, provider={"npi": NPI}, payload=primary, service_date=DAY,
                lines=[line], client=None, check_ids=[], unresolved=set(), provisional=False, uncertain=False)
        finally:
            prebooking_runtime.current.reset(token)

    result, _, _ = asyncio.run(run())
    assert result["collection"]["amount_cents"] == 2700
    assert len(reviews) == 2
    assert reviews[1]["attempts"]["read_clinical_library"] == "gaps_remain"
    assert reviews[1]["financial_state"][0]["allowed_cents"] == 10000
    assert all("discover_provider_contact" not in names for names in menus)
    inquiry.assert_awaited_once()


def test_provisional_service_scope_still_recovers_independent_medicare_protection(monkeypatch):
    from app.insurance import prebooking_runtime

    recovery = staff_prebooking_financial_recovery
    primary = payer_response("30")
    primary["plans"][0]["name"] = "Example Medicare Advantage PPO"
    primary["subscriber"]["additionalInformation"] = {"mbi": "1EG4TE5MK72"}
    proof = {"status": "not_qmb", "reference": "ec_synthetic-hets", "service_date": DAY}
    menus = []

    def price(*args):
        evidence = args[-3]
        return {"collection": {"amount_cents": None}, "financial_gaps": ["cost_sharing"] if
                evidence.get("_prebooking_medicare_protection") else ["billing_protection", "cost_sharing"]}

    def model(messages, names):
        menus.append(names)
        name = "check_medicare_protection"
        assert name in names
        return {"stopReason": "tool_use", "output": {"message": {"content": [
            {"toolUse": {"name": name, "toolUseId": "protection", "input": {}}}]}}}

    monkeypatch.setattr(prebooking_runtime, "_converse", model)
    lookup = AsyncMock(return_value=proof)
    monkeypatch.setattr(recovery.prebooking_secondary, "verify_medicare_protection", lookup)
    speculative = AsyncMock()
    monkeypatch.setattr(recovery.prebooking_recovery, "check", speculative)

    async def run():
        token = prebooking_runtime.current.set(prebooking_runtime.Execution({}))
        try:
            return await recovery.reprice(price, practice_id="synthetic", details=PERSON.copy(),
                context=OFFICE, payer=PAYER, provider={"npi": NPI}, payload=primary, service_date=DAY,
                lines=[{"id": "ncs", "code": "95907", "units": 1}], client=None, check_ids=[],
                unresolved=set(), provisional=True, uncertain=False, portal=True)
        finally:
            prebooking_runtime.current.reset(token)

    result, evidence, _ = asyncio.run(run())
    assert evidence["_prebooking_medicare_protection"] == proof
    assert result["financial_gaps"] == ["cost_sharing"]
    assert all("targeted_service_inquiry" not in names and "targeted_category_inquiry" not in names for names in menus)
    lookup.assert_awaited_once()
    speculative.assert_not_awaited()


def test_explicit_blanket_family_deductible_applicability_preserves_narrower_waiver():
    from app.insurance.stedi_benefits.terms import deductible_applicability_signals
    family = {'code': 'C', 'serviceTypeCodes': ['30'], 'coverageLevel': 'FAMILY',
              'benefitAmount': '1200', 'timeQualifierCode': '29', 'evidence_path': 'family',
              'messages': ['DEDUCTIBLE APPLIES TO ALL BENEFITS UNLESS OTHERWISE INDICATED']}
    coins = {'code': 'A', 'service': {'system': 'CPT', 'value': '99214'}, 'evidence_path': 'coins'}
    result = deductible_applicability_signals([(1, family), (3, coins)], None, coins, '99214', '98', True)
    assert result[1] == {True} and not result[2]
    waived = {**coins, 'messages': ['Deductible does not apply']}
    result = deductible_applicability_signals([(1, family), (3, waived)], None, waived, '99214', '98', True)
    assert result[1] == {False} and not result[2]


def test_verified_aggregate_deductible_retains_family_annual_and_remaining():
    payload = payer_response('98')
    payload['plans'][0]['benefits']['deductible'] = [
        {'service': {'system': 'STC', 'value': '30'}, 'coverageLevel': 'FAMILY',
         'network': {'indicator': 'IN_NETWORK'}, 'timePeriod': period, 'amount': amount}
        for period, amount in [('CALENDAR_YEAR', 4600), ('REMAINING', 1200)]]
    terms = {'network_status': 'in_network', 'deductible_applies': True, 'review_reasons': []}
    accumulators.apply(terms, payload, '98', '99214', DAY, {'deductible_family_rule': 'aggregate'})
    assert terms['deductible_annual_cents'] == 460000
    assert terms['deductible_remaining_cents'] == 120000
    assert terms['deductible_balance_scope'] == 'aggregate'


def test_normalize_carries_family_blanket_applicability_without_inventing_governing_balance():
    payload = payer_response('98')
    payload['plans'][0]['benefits']['deductible'] = [
        {'service': {'system': 'STC', 'value': '30'}, 'coverageLevel': 'FAMILY',
         'network': {'indicator': 'IN_NETWORK'}, 'timePeriod': period, 'amount': amount,
         'messages': ['DEDUCTIBLE APPLIES TO ALL BENEFITS UNLESS OTHERWISE INDICATED']}
        for period, amount in [('CALENDAR_YEAR', 4600), ('REMAINING', 1200)]]
    terms = commercial.normalize_stedi_271(payload, '98', True, procedure_code='99214',
        service_date=DAY, place_of_service='11', office_visit=True)
    assert terms['deductible_applicability'] == 'APPLIES'
    assert terms['deductible_applies'] is True
    assert terms['deductible_remaining_cents'] is None
    assert terms['family_deductible_remaining_cents'] == 120000


@pytest.mark.parametrize("count,ordered,expected", [(2, True, "commercial_secondary_pending"),
                                                     (2, False, None), (3, True, None)])
def test_multiple_active_plans_require_verified_order_and_each_policy(monkeypatch, count, ordered, expected):
    primary = payer_response("30")
    secondary = payer_response("30")
    secondary.update(id="ec_secondary", payerId="12345", payer={"identification": "12345"})
    secondary["subscriber"]["memberId"] = "SYNTHETIC-ALT"
    secondary["plans"][0]["name"] = "Commercial Secondary PPO"
    route = {"stediId": "12345", "displayName": "Second Health"}
    policy = {"order": 1, "other_policies": [{**PERSON, "member_id": "SYNTHETIC-ALT",
              "insurer_text": "Second Health", "relationship": "self", "order": 2}]}
    if count == 3:
        policy["other_policies"].append({**PERSON, "member_id": "THIRD", "insurer_text": "Third Health", "order": 3})
    roles = {"primacy_determined": ordered, "payer_roles": [
        {"role": "Primary Payer", "payer_name": PAYER["displayName"]},
        {"role": "Secondary Payer", "payer_name": "Second Health"}]}
    monkeypatch.setattr(prebooking_secondary.stedi_payers, "search_payer", AsyncMock(return_value=route))
    monkeypatch.setattr(prebooking_secondary.prebooking_recovery, "general_check",
                        AsyncMock(return_value=({"npi": NPI}, {"outcome": "complete", "payload": secondary})))
    check = AsyncMock(return_value={"outcome": "unavailable"})
    monkeypatch.setattr(prebooking_secondary.prebooking_recovery, "check", check)
    client = SimpleNamespace(settings=SimpleNamespace(api_key="synthetic"), transport=None)
    result = asyncio.run(prebooking_secondary.verify(client, PAYER, primary, PERSON, {"npi": NPI},
        policy, roles, DAY, None, OFFICE, [{"id": "office", "code": "99204", "units": 1}], []))
    assert result.get("mode") == expected
    if expected:
        assert result["evidence_ids"] == ["ec_secondary"]
    else:
        assert not result["ordered"]


@pytest.mark.parametrize("active,expected", [(True, None), (False, "inactive_secondary")])
def test_distinct_same_carrier_policies_only_clear_verified_inactive_secondary(monkeypatch, active, expected):
    primary = payer_response("30")
    other = payer_response("30")
    other["id"] = "ec_other"
    other["subscriber"]["memberId"] = "SYNTHETIC-ALT"
    if not active:
        other["plans"][0]["benefits"]["statuses"][0]["status"] = "INACTIVE_COVERAGE"
    policy = {**PERSON, "order": 1, "active_count": 2, "service_date": DAY,
              "other_policies": [{**PERSON, "member_id": "SYNTHETIC-ALT", "insurer_text": "Aetna",
                                  "relationship": "self", "order": 2}]}
    monkeypatch.setattr(prebooking_secondary.stedi_payers, "search_payer", AsyncMock(return_value=PAYER))
    inquiry = AsyncMock(return_value=({"npi": NPI}, {"outcome": "complete", "payload": other}))
    monkeypatch.setattr(prebooking_secondary.prebooking_recovery, "general_check", inquiry)
    client = SimpleNamespace(settings=SimpleNamespace(api_key="synthetic"), transport=None)
    result = asyncio.run(prebooking_secondary.verify(client, PAYER, primary, PERSON, {"npi": NPI},
        policy, {}, DAY, None, OFFICE, [{"id": "office", "code": "99204", "units": 1}], []))
    assert result.get("mode") == expected
    assert inquiry.await_args.args[1]["member_id"] == "SYNTHETIC-ALT"
    if not active:
        assert result["evidence_ids"] == ["ec_other"]
    policy["other_policies"][0]["member_id"] = PERSON["member_id"]
    assert asyncio.run(prebooking_secondary.verify(client, PAYER, primary, PERSON, {"npi": NPI},
        policy, {}, DAY, None, OFFICE, [], [])) is None
    assert inquiry.await_count == 1


@pytest.mark.parametrize("conflict", [None, "chart", "identity", "order", "inactive"])
def test_secondary_input_checks_the_chart_primary_before_pricing(monkeypatch, conflict):
    from app.insurance import prebooking_payer_selection, prebooking_patient_route
    primary = payer_response("30")
    primary["subscriber"]["memberId"] = "SYNTHETIC-ALT"
    primary.update(id="ec_primary", payerId="12345", payer={"identification": "12345"})
    route = {"stediId": "12345", "displayName": "Primary Health", "transactionSupport": {"eligibilityCheck": "SUPPORTED"}}
    policy = {**PERSON, "insurer_text": "Aetna", "order": 2, "active_count": 2, "service_date": DAY,
              "source": {"_patient_id": "chart", "coverage_id": "second"}}
    first = {**PERSON, "relationship": "self", "member_id": "SYNTHETIC-ALT", "insurer_text": "Primary Health",
             "order": 1, "source": {"_patient_id": "chart", "coverage_id": "first"}}
    policy["other_policies"] = [first]
    if conflict == "chart":
        first["source"]["_patient_id"] = "other"
    if conflict == "identity":
        first["given_name"] = "Other"
    if conflict == "order":
        first["order"] = 2
    if conflict == "inactive":
        primary["plans"][0]["benefits"]["statuses"][0]["status"] = "INACTIVE_COVERAGE"
    monkeypatch.setattr(prebooking_patient_route, "verified_chart", AsyncMock(return_value=({**first, "birth_date": PERSON["birth_date"]}, route)))
    check = AsyncMock(return_value=({"npi": NPI}, {"outcome": "complete", "payload": primary}))
    monkeypatch.setattr(prebooking_secondary.prebooking_recovery, "general_check", check)
    client = SimpleNamespace(settings=SimpleNamespace(api_key="synthetic"), transport=None)
    entered = {"outcome": "complete", "payload": payer_response("30")}
    result = asyncio.run(prebooking_payer_selection.ordered_coverage(client, "practice", PERSON.copy(), PAYER,
        {"npi": NPI}, entered, policy, OFFICE, DAY, DAY, []))
    assert result[1] == (PAYER if conflict else route)
    if not conflict:
        assert result[4]["other_policies"][0]["member_id"] == PERSON["member_id"]
        assert result[0]["ecw_multiple_policies"]
    assert check.await_count == (1 if conflict in (None, "inactive") else 0)
