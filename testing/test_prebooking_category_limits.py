"""Shared service-category evidence is distinct from diagnostic cost sharing."""
from copy import deepcopy

import pytest

from app.insurance import prebooking_category_limits as limits, prebooking_payer_call
from testing.test_prebooking_financial_agent import DAY, payer_response


@pytest.fixture
def receipts():
    primary, procedure = payer_response("30"), payer_response("30")
    service = payer_response("98")
    primary["_service_payloads"] = {"98": service}
    benefits = service["plans"][0]["benefits"]
    benefits["outOfPocket"] = [
        {"service": {"system": "STC", "value": "98"}, "timePeriod": period,
         "coverageLevel": level, "network": {"indicator": "IN_NETWORK"}, "amount": amount,
         "messages": ["Professional"], "placesOfService": [{"code": "11"}]}
        for level, annual, remaining in [("INDIVIDUAL", "4000", "3843.16"), ("FAMILY", "8000", "7600.72")]
        for period, amount in [("CALENDAR_YEAR", annual), ("REMAINING", remaining)]
    ]
    benefits["deductible"] = [{**benefits["outOfPocket"][0], "amount": "1000",
                               "service": {"system": "STC", "value": "2"}}]
    return primary, procedure, benefits


def test_category_evidence_preserves_balances_but_cannot_create_cost_sharing(receipts):
    primary, procedure, _ = receipts
    terms = {"active": True, "network_status": "in_network", "service_coverage_confirmed": None}
    limits.record(terms, primary, procedure, "95724", "98", DAY, "11")
    levels = terms["accumulator_evidence"]["category_oop"]["in_network"]
    assert [(row["annual_cents"], row["remaining_cents"]) for row in levels.values()] == [
        (400000, 384316), (800000, 760072)]
    assert not any(terms.get(key) is not None for key in (
        "copay_cents", "deductible_remaining_cents", "deductible_annual_cents", "oop_remaining_cents"))
    questions = prebooking_payer_call._scoped_financial_questions(
        {"lines": [{"code": "95724", "benefits": terms}]}, "out_of_pocket")
    assert len(questions) == 1 and "reported category" in questions[0]


@pytest.mark.parametrize("reason", ["other_member", "other_location", "office_only", "mixed_tier",
                                    "wrong_code", "conflict", "wrong_date", "wrong_provider", "other_plan"])
def test_broad_balance_requires_matching_scope(receipts, reason):
    primary, procedure, benefits = receipts
    service = primary["_service_payloads"]["98"]
    rows = benefits["outOfPocket"]
    if reason == "other_member":
        service["subscriber"]["memberId"] = "OTHER"
    if reason == "wrong_provider":
        service["provider"]["npi"] = "9999999999"
    if reason == "other_plan":
        service["plans"][0]["name"] = "Different plan"
    if reason == "conflict":
        rows.append({**deepcopy(rows[1]), "amount": "0"})
    for row in rows:
        if reason == "other_location":
            row["placesOfService"] = [{"code": "22"}]
        if reason == "office_only":
            row["messages"] = ["Specialist office visit"]
        if reason == "mixed_tier":
            row["network"] = {"indicator": "OUT_OF_NETWORK"}
        if reason == "wrong_code":
            row["service"] = {"system": "STC", "value": "2"}
        if reason == "wrong_date":
            row["dates"] = {"service": {"start": "2027-01-01"}}
    terms = {"active": True, "network_status": "in_network"}
    limits.record(terms, primary, procedure, "95724", "98", DAY, "11")
    assert "accumulator_evidence" not in terms


def test_ceiling_requires_independent_procedure_terms_and_cannot_supply_a_deductible(receipts):
    from app.insurance.prebooking_evidence import invariant_calculation_inputs
    from app.insurance.prebooking_percentage_floor import _nonbinding_oop

    primary, procedure, _ = receipts
    terms = {"active": True, "network_status": "in_network", "service_date_matches": True,
             "selected_benefit_ids": ["procedure.copay"], "copay_cents": 3000}
    limits.record(terms, primary, procedure, "95724", "98", DAY, "11")
    selected = [{"code": "95724", "units": 1}, {"code": "99204", "units": 1}]
    rates = [{"code": "95724", "allowed_cents": 24914}, {"code": "99204", "allowed_cents": 15160}]
    assert invariant_calculation_inputs(terms, 24914, selected, rates)[0] == {}
    assert _nonbinding_oop(terms, 40074) is None
    terms["service_coverage_confirmed"] = True
    assert invariant_calculation_inputs(terms, 24914, selected, rates)[0] == {"oop_remaining_cents": 384316}
    assert _nonbinding_oop(terms, 40074)[0] == 384316
    assert _nonbinding_oop(terms, 384317) is None
    assert _nonbinding_oop({**terms, "family_oop_zero_applies": True}, 40074) is None
    assert _nonbinding_oop({**terms, "selected_benefit_ids": []}, 40074) is None
    assert "oop_remaining_cents" not in terms and "deductible_remaining_cents" not in terms
