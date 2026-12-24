"""Independently calculated examples for the prospective scenario evaluator."""
import asyncio
from copy import deepcopy

import pytest

from app.api.routers.staff_flow import prebooking_scenario_decision
from app.insurance import network_participation, prebooking_cash, prebooking_collection, prebooking_reference_pricing, prebooking_runtime, prebooking_scenarios
from testing.synthetic_policy import ADVANCE_POLICY


def line(code="99213", *, units=1, rate=10000, copay=0, percent="20", period="PROCEDURE", basis="clinic_contract"):
    return {"id": f"{code}:0", "code": code, "units": units, "unit_allowed_cents": rate,
            "allowed_cents": rate * units, "rate_id": f"example-{code}", "rate_source": "Synthetic dated rates",
            "allowed_basis": basis, "rate_resolution": {"status": "RESOLVED"}, "benefits": {
                "active": True, "coverage_level": "individual", "network_status": "in_network",
                "copay_cents": copay, "copay_id": f"copay-{code}", "copay_period": period,
                "coinsurance_percent": percent, "coinsurance_id": f"coinsurance-{code}",
                "deductible_applies": True, "oop_id": "member-oop", "oop_remaining_cents": 9000}}


def alternatives(*lines):
    return prebooking_scenarios.alternatives({"mode": "services", "lines": lines}, {"cost_share": "payer_returned"})


@pytest.mark.parametrize('change', [None, 'deductible', 'coinsurance', 'secondary', 'protection', 'unknown_rate', 'lower_rate', 'unverified_network'])
def test_approved_office_reference_completes_fixed_copay_estimate(change):
    service = line(rate=9633, copay=5500, percent='0', period='DAY', basis='medicare_fee_benchmark')
    service['benefits'].update(deductible_applies=False, oop_remaining_cents=732810)
    estimate = {'network_status': 'in_network', 'allowed_total_cents': 9633, 'patient_min_cents': None,
                'patient_max_cents': None, 'financial_gaps': ['clinic_rate'], 'estimate_status': 'needs_review',
                'lines': [{'code': '99213', 'units': 1, 'role': 'visit', 'allowed_cents': 9633,
                           'rate_basis': 'medicare_fee_benchmark', 'patient_cents': None}],
                'collection': {'basis': 'office_copay', 'amount_cents': 5500},
                '_pricing_scope': {'comparison': {'status': 'matched', 'binding': 'synthetic', 'match_version': 2},
                    'benefits': {'active': True, 'network_status': 'in_network', 'network_source': 'clinic_library_contract'},
                    'priced_rows': {service['id']: service}, 'review': {'selected_ids': [service['id']]}}}
    if change == 'deductible': service['benefits']['deductible_applies'] = None
    if change == 'coinsurance': service['benefits']['coinsurance_percent'] = '20'
    if change == 'secondary': estimate['financial_gaps'].append('secondary_coverage')
    if change == 'protection': estimate['qmb_protected'] = True
    if change == 'unknown_rate': service['rate_resolution']['status'] = 'RATE_UNAVAILABLE'
    if change == 'lower_rate':
        service.update(allowed_cents=3000, unit_allowed_cents=3000)
        estimate.update(allowed_total_cents=3000)
        estimate['lines'][0]['allowed_cents'] = 3000
    if change == 'unverified_network': estimate['_pricing_scope']['benefits']['network_source'] = None
    prebooking_scenarios.project_conditional_range(estimate)
    assert estimate['collection']['amount_cents'] == 5500
    if change is None:
        assert estimate['patient_min_cents'] == estimate['patient_max_cents'] == 5500
        assert estimate['lines'][0]['patient_cents'] == 5500
        assert estimate['estimate_status'] == 'conditional'
        assert estimate['financial_gaps'] == []
    else:
        assert estimate['patient_max_cents'] is None


def test_missing_deductible_bounds_positive_cost_sharing_without_inventing_a_balance():
    service = line(units=2, rate=6000, basis="medicare_fee_benchmark")
    snapshot = deepcopy(service)
    [estimate] = alternatives(service)
    # 20% of $120 at one extreme. At the other the $90 OOP cap limits the charge.
    assert (estimate["minimum_cents"], estimate["maximum_cents"], estimate["basis"]) == (2400, 9000, "reference")
    assert service == snapshot


def test_shared_visit_copay_is_counted_once_alongside_procedure_cost_sharing():
    office = line(copay=2400, percent="0", period="VISIT")
    procedure = line("11102", rate=5000, copay=2400, percent="0", period="DAY")
    imaging = line("70553", rate=15000, percent="20")
    component, bundle = alternatives(office, procedure, imaging)
    assert (component["service_ids"], component["minimum_cents"]) == (["70553:0"], 3000)
    assert (bundle["minimum_cents"], bundle["maximum_cents"]) == (5400, 9000)
    assert bundle["service_ids"] == ["99213:0", "11102:0", "70553:0"]


def test_household_deductible_options_preserve_the_estimated_range():
    service = line()
    service["benefits"].update(
        deductible_balance_scope="family_rule_unverified",
        accumulator_evidence={"deductible": {"in_network": {
            "individual": {"remaining_cents": 1000, "evidence_ids": ["member-deductible"]},
            "family": {"remaining_cents": 3000, "evidence_ids": ["household-deductible"]},
        }}},
    )
    [estimate] = alternatives(service)
    # $10 + 20% of $90 versus $30 + 20% of $70.
    assert (estimate["minimum_cents"], estimate["maximum_cents"], estimate["basis"]) == (2800, 4400, "contracted")
    assert {"member-deductible", "household-deductible"} <= set(estimate["benefit_evidence_ids"])


def test_procedure_copay_applies_per_unit_and_shares_member_cap():
    procedure = line("95908", units=2, copay=2200, percent="0")
    imaging = line("70553", rate=25000, percent="20")
    for service in (procedure, imaging):
        service["benefits"]["deductible_applies"] = False
    first, second, bundle = alternatives(procedure, imaging)
    assert (first["minimum_cents"], second["minimum_cents"]) == (4400, 5000)
    # The applicable common $90 limit caps the otherwise $94 charge.
    assert (bundle["minimum_cents"], bundle["maximum_cents"]) == (9000, 9000)


def test_unproved_shared_cap_does_not_combine_incompatible_accumulators():
    other = line("70553")
    other["benefits"]["oop_id"] = "alternative-tier-oop"
    assert alternatives(line(), other) == []


@pytest.mark.parametrize("terms", [
    {"oop_remaining_cents": None}, {"oop_remaining_cents": 0}, {"oop_balance_scope": "family_rule_unverified"},
    {"qmb_status": "protected"}, {"has_secondary": True}, {"diagnosis_unverified_ids": ["qualifier"]},
    {"requirements": {"authorization": {"status": "denied"}}},
])
def test_unproved_caps_or_coverage_conditions_supply_no_candidate(terms):
    service = line()
    service["benefits"].update(terms)
    assert alternatives(service) == []


def test_specialist_selects_supported_advance_less_prior_payments(monkeypatch):
    service = line()
    practice = network_participation.NMCT_PRACTICE_ID
    payer = {"stediId": "EXAMPLE", "displayName": "Example Commercial"}
    monkeypatch.setattr(prebooking_collection, "configured_policy", lambda *_: ADVANCE_POLICY)
    monkeypatch.setattr(prebooking_reference_pricing, "references", lambda *_: ([], False))
    comparison = {"status": "matched", "binding": "synthetic", "match_version": 2}
    estimate = {"network_status": "in_network", "network_evidence": {"source": "clinic_library_contract"},
                "plan_name": "Example Plan", "coverage": {"status": "active_today"}, "patient_registration": {"source": "clinic"},
                "place_of_service": "11", "financial_gaps": ["deductible"], "collection": {"amount_cents": None},
                "_pricing_scope": {"comparison": comparison, "inputs": {"service_date": "2026-12-19"},
                    "benefits": {**service["benefits"], "network_source": "clinic_library_contract"},
                    "review": {"payments": {"amount_cents": 500, "reference": "ledger"}},
                    "arrival_scenarios": alternatives(service)}}
    calls = []

    def choose(messages, names):
        calls.append((messages, names))
        return {"stopReason": "tool_use", "output": {"message": {"content": [
            {"toolUse": {"toolUseId": "choice_1", "name": names[0], "input": {"rule": "rule_1"}}}]}}}

    monkeypatch.setattr(prebooking_runtime, "_converse", choose)
    token = prebooking_runtime.current.set(prebooking_runtime.Execution({}))
    try:
        prebooking_scenario_decision.research_proposal(estimate, "rule_1")
        asyncio.run(prebooking_scenario_decision.review(estimate, practice, payer, [service], {}))
    finally:
        prebooking_runtime.current.reset(token)
    assert calls[0][1] == ["choose_financial_scenario"]
    assert '"research_proposal": "rule_1"' in calls[0][0][0]["content"][0]["text"]
    finalized = prebooking_cash.finalize(estimate, practice, payer, "2026-12-19", [service], {})
    collection = finalized["collection"]
    assert (collection["decision"], collection["amount_cents"]) == ("deposit", 1500)
    assert collection["scenario"]["services"] == [{"code": "99213", "units": 1}]
    assert collection["estimated_patient_responsibility_cents"] is None


def test_missing_second_rate_preserves_independently_evidenced_component():
    office = line()
    unpriced = line("70553")
    unpriced.update(allowed_cents=None, rate_resolution={"status": "RATE_UNAVAILABLE"})
    [estimate] = alternatives(office, unpriced)
    assert estimate["service_ids"] == ["99213:0"]
    assert estimate["minimum_cents"] == 2000


def test_call_script_targets_unverified_terms_for_the_actual_service():
    from app.insurance import prebooking_payer_call
    result = {"collection": {"amount_cents": 0, "decision": "deferred"},
              "financial_gaps": ["cost_sharing", "deductible"], "lines": [{
                  "code": "99213", "benefits": {"copay_cents": 2000, "coinsurance_percent": None,
                      "deductible_applicability": "APPLIES", "deductible_remaining_cents": None}}]}
    call = prebooking_payer_call.guidance(result, {"displayName": "Example", "phone": "800-555-0100"},
        [{"code": "99213", "units": 1}], "2026-12-19", pos="11")
    assert "For 99213: What coinsurance applies" in call["questions"][0]
    assert "For 99213: What applicable deductible balance remains" in call["questions"][1]
    assert "Which benefit tier" not in call["script"]
    assert [entry["question"] for entry in call["question_impacts"]] == call["questions"]
    assert "coinsurance" in call["question_impacts"][0]["impact"]
    assert "deductible" in call["question_impacts"][1]["impact"]


@pytest.mark.parametrize("review", [
    {"billing_note": {"kind": "no_collection"}},
    {"billing_note": {"kind": "self_pay"}},
    {"card_check": {"status": "mismatch"}},
    {"coordination": {"status": "primacy_conflict"}},
])
def test_verified_visit_collection_hold_blocks_fee_only_fallback(monkeypatch, review):
    from app.insurance import prebooking_reference_pricing, prebooking_saved_financials

    service = line()
    practice = network_participation.NMCT_PRACTICE_ID
    payer = {"stediId": "EXAMPLE", "displayName": "Example Commercial"}
    monkeypatch.setattr(prebooking_collection, "configured_policy", lambda *_: ADVANCE_POLICY)
    monkeypatch.setattr(prebooking_reference_pricing, "references", lambda *_: (
        [{"code": service["code"], "units": 1, "amount_cents": 10000, "source": "Example contract"}], True))
    blocker = prebooking_saved_financials.collection_hold(review)
    result = prebooking_cash.finalize({"network_status": "in_network", "place_of_service": "11",
        "network_evidence": {"source": "clinic_library_contract"}, "plan_name": "Example Plan",
        "coverage": {"status": "active_today"}, "patient_registration": {"source": "clinic"},
        "financial_gaps": ["deductible"], "collection_blocker": blocker,
        "collection": prebooking_collection._unresolved_collection()}, practice, payer, "2026-12-19", [service], {})
    assert blocker
    assert (result["collection"]["amount_cents"], result["collection"]["decision"]) == (0, "deferred")
    assert result["collection"]["estimated_patient_responsibility_cents"] is None


def test_billing_specialist_cannot_request_unavailable_source(monkeypatch):
    def choose(_messages, names):
        assert "request_financial_evidence" in names
        return {"stopReason": "tool_use", "output": {"message": {"content": [
            {"toolUse": {"toolUseId": "unchecked-source", "name": "request_financial_evidence",
                         "input": {"topic": "targeted_service_inquiry"}}}]}}}

    monkeypatch.setattr(prebooking_runtime, "_converse", choose)
    context = prebooking_runtime.Execution({})
    token = prebooking_runtime.current.set(context)
    try:
        requested = asyncio.run(prebooking_scenario_decision.request_additional_evidence(
            None, None, ["inspect_raw_271"], {"out_of_pocket"}, {}))
    finally:
        prebooking_runtime.current.reset(token)
    assert requested is None
    assert context.financial_cross_review_done


@pytest.mark.parametrize(("basis", "permitted"), [
    ("tic_published_reference", True),
    ("medicare_fee_benchmark", False),
    ("clinic_cash_schedule_reference", False),
])
def test_good_faith_member_estimate_can_use_exact_scoped_negotiated_public_reference(monkeypatch, basis, permitted):
    service = line(basis=basis)
    practice = network_participation.NMCT_PRACTICE_ID
    payer = {"stediId": "87726", "displayName": "UnitedHealthcare"}
    monkeypatch.setattr(prebooking_collection, "configured_policy", lambda *_: ADVANCE_POLICY)
    estimate = {"network_status": "in_network", "network_evidence": {"source": "clinic_library_contract"},
                "plan_name": "Example Plan", "coverage": {"status": "active_today"},
                "patient_registration": {"source": "clinic"}, "place_of_service": "11",
                "financial_gaps": ["deductible"], "collection": {"amount_cents": None},
                "_pricing_scope": {"comparison": {"status": "matched", "binding": "synthetic", "match_version": 2},
                    "inputs": {"service_date": "2026-12-20"},
                    "benefits": {**service["benefits"], "network_source": "clinic_library_contract"},
                    "review": {}, "arrival_scenarios": alternatives(service)}}
    candidates = prebooking_scenario_decision._eligible(estimate, practice, payer, [service], {})
    assert bool(candidates) is permitted
    if permitted:
        assert candidates[0]["amount_cents"] == 2000
        assert candidates[0]["basis"] == "reference"
        from app.insurance import prebooking_reference_pricing
        monkeypatch.setattr(prebooking_reference_pricing, "references", lambda *_: ([], False))
        asyncio.run(prebooking_scenario_decision.review(estimate, practice, payer, [service], {}))
        response = prebooking_cash.finalize(estimate, practice, payer, "2026-12-20", [service], {})
        assert response["collection"]["amount_cents"] == 2000
        assert response["collection"]["decision"] == "deposit"
        assert response["collection"]["estimated_patient_responsibility_cents"] is None


def test_complete_reference_price_still_supplies_supported_financial_scenario():
    service = line(basis="tic_published_reference")
    service["benefits"].update(deductible_applies=False, deductible_remaining_cents=0)
    service["_arrival_scenario_rate"] = service["rate_id"]
    price = {"mode": "services", "complete": True, "lines": [service]}
    prebooking_scenarios.record_alternatives(price, {"cost_share": "payer_returned"})
    [scenario] = price["_arrival_scenarios"]
    assert (scenario["minimum_cents"], scenario["maximum_cents"]) == (2000, 2000)
    assert scenario["basis"] == "reference"


def test_verified_procedure_can_fund_partial_advance_with_other_service_unresolved(monkeypatch):
    from app.insurance import prebooking_reference_pricing
    procedure = line("95909")
    procedure["benefits"]["service_coverage_confirmed"] = True
    unresolved = line("99213")
    unresolved["benefits"] = {}
    selected = [procedure, unresolved]
    [component] = alternatives(*selected)
    assert component["independently_covered"] and component["service_ids"] == ["95909:0"]
    practice = network_participation.NMCT_PRACTICE_ID
    payer = {"stediId": "EXAMPLE", "displayName": "Example Commercial"}
    monkeypatch.setattr(prebooking_collection, "configured_policy", lambda *_: ADVANCE_POLICY)
    monkeypatch.setattr(prebooking_reference_pricing, "references", lambda *_: ([], False))
    from app.insurance import visit_estimate
    unresolved_category = visit_estimate.service_type("99213", {})
    result = {"collection": {"amount_cents": None}, "coverage": {"status": "active_today"},
              "network_status": "in_network", "place_of_service": "11", "network_evidence": {"source": "clinic_library_contract"},
              "plan_name": "Example Plan", "patient_registration": {"source": "clinic"},
              "financial_gaps": ["service_coverage", "deductible"],
              "collection_blocker": "ClinicForce could not establish coverage for every planned service.",
              "_unresolved_service_categories": [unresolved_category],
              "lines": selected, "_pricing_scope": {
                  "comparison": {"status": "matched", "binding": "synthetic", "match_version": 2},
                  "inputs": {"service_date": "2026-12-20"},
                  "benefits": {**procedure["benefits"], "network_source": "clinic_library_contract"},
                  "review": {"payments": {"amount_cents": 500, "reference": "ledger"}},
                  "priced_rows": {service["id"]: service for service in selected},
                  "arrival_scenarios": [component]}}
    assert prebooking_scenario_decision._eligible(result, practice, payer, selected, {})[0]["amount_cents"] == 1500
    assert not prebooking_scenario_decision._eligible({**result, "qmb_protected": True}, practice, payer, selected, {})
    assert not prebooking_scenario_decision._eligible({**result, "collection_blocker": "Verify the payer's billing restriction."},
                                                     practice, payer, selected, {})
    unresolved["benefits"]["network_conflict"] = True
    assert not prebooking_scenario_decision._eligible(result, practice, payer, selected, {})
    unresolved["benefits"].clear()
    asyncio.run(prebooking_scenario_decision.review(result, practice, payer, selected, {}))
    final = prebooking_cash.finalize(result, practice, payer, "2026-12-20", selected, {})
    assert final["collection"]["amount_cents"] == 1500
    assert final["collection"]["scenario"]["services"] == [{"code": "95909", "units": 1}]
    assert final["collection"]["estimated_patient_responsibility_cents"] is None


def test_staff_verified_single_service_cost_sharing_uses_the_bound_calculator(monkeypatch):
    from fastapi import HTTPException
    from app.api.routers import staff
    from app.api.routers.staff_flow import staff_prebooking_answers
    from app.insurance import prebooking_verified_answers

    service = line()
    terms = service["benefits"]
    terms.update(service_coverage_confirmed=True, deductible_applies=None, deductible_remaining_cents=None,
                 copay_cents=None, coinsurance_percent=None, copay_id=None, coinsurance_id=None)
    service["issues"] = ["Confirm which copay or coinsurance term applies, including any visit-count conditions."]
    service["_arrival_scenario_rules"] = {"cost_share": "payer_returned"}
    scope = prebooking_verified_answers.scope([service])
    assert scope and scope["sequence_allowed"]
    assert set(scope["fields"]) == {"deductible_applies", "deductible_remaining_cents", "copay_cents", "coinsurance_basis_points"}
    practice = network_participation.NMCT_PRACTICE_ID
    payer = {"stediId": "EXAMPLE", "displayName": "Example Commercial"}
    monkeypatch.setattr(prebooking_collection, "configured_policy", lambda *_: ADVANCE_POLICY)
    arrival = {"place_of_service": "11", "patient_registration": {"source": "clinic"},
               "network_status": "in_network", "coverage": {"status": "active_today"},
               "network_evidence": {"source": "clinic_library_contract"},
               "collection": {"amount_cents": None}, "financial_gaps": ["cost_sharing", "deductible"],
               "_pricing_scope": {"comparison": {"status": "matched", "binding": "synthetic", "match_version": 2},
                   "inputs": {"service_date": "2026-12-20"}, "benefits": {**terms, "network_source": "clinic_library_contract"},
                   "review": {"payments": {"reference": "synthetic-payment", "amount_cents": 500}},
                   "payer_answer_scope": scope}}
    token = prebooking_runtime.current.set(prebooking_runtime.Execution({}, job_id="synthetic-job"))
    try:
        assert prebooking_scenario_decision._eligible(arrival, practice, payer, [service], {}) == []
        assert arrival["_payer_answer_scope"]["paid_cents"] == 500
        scope = arrival["_payer_answer_scope"]
        protected = {key: value for key, value in arrival.items() if key != "_payer_answer_scope"}
        protected["qmb_protected"] = True
        assert not prebooking_scenario_decision._eligible(protected, practice, payer, [service], {})
        assert "_payer_answer_scope" not in protected
    finally:
        prebooking_runtime.current.reset(token)
    result = {"network_status": "in_network", "coverage": {"status": "active_today"},
              "lines": [{"code": service["code"], "benefits": {}}], "collection": {"amount_cents": 0},
              "financial_gaps": ["cost_sharing", "deductible"]}
    answers = {"deductible_applies": True, "deductible_remaining_cents": 3000, "copay_cents": 1000,
               "coinsurance_basis_points": 2000}
    # Both sequencing alternatives produce different results for this scope.
    with pytest.raises(HTTPException) as missing_order:
        staff_prebooking_answers._recalculate(result, scope, answers, "example")
    assert missing_order.value.status_code == 409
    updated = staff_prebooking_answers._recalculate(result, scope,
        {**answers, "cost_share_sequence": "copay_first"}, "example")
    assert updated["collection"]["estimated_patient_responsibility_cents"] == 5200
    assert updated["collection"]["amount_cents"] == 4700
    assert updated["lines"][0]["benefits"]["coinsurance_percent"] == "20"
    assert updated["collection"]["basis"] == "payer_verified_terms"
    with pytest.raises(HTTPException) as extra:
        staff_prebooking_answers._recalculate(result, scope, {**answers, "oop_remaining_cents": 100000}, "example")
    assert extra.value.status_code == 422
    # Unresolved applicability and plan restrictions are not a payer-answer scope.
    service["benefits"]["service_coverage_confirmed"] = False
    assert prebooking_verified_answers.scope([service]) is None
    service["benefits"]["service_coverage_confirmed"] = True
    service["benefits"]["separate_copay_limit"] = True
    assert prebooking_verified_answers.scope([service]) is None


def test_supported_partial_arrival_preserves_secure_payer_answer_scope(monkeypatch):
    service = line()
    practice = network_participation.NMCT_PRACTICE_ID
    payer = {"stediId": "EXAMPLE", "displayName": "Example Commercial"}
    monkeypatch.setattr(prebooking_collection, "configured_policy", lambda *_: ADVANCE_POLICY)
    verification = {"fields": ["deductible_remaining_cents"], "sequence_allowed": False}
    result = {"coverage": {"status": "active_today"}, "network_status": "in_network",
              "network_evidence": {"source": "clinic_library_contract"}, "plan_name": "Example Plan",
              "patient_registration": {"source": "clinic"},
              "place_of_service": "11", "financial_gaps": ["deductible"],
              "collection": {"amount_cents": 2000, "decision": "partial", "basis": "office_copay"},
              "_pricing_scope": {"comparison": {"status": "matched", "binding": "synthetic", "match_version": 2},
                  "inputs": {"service_date": "2026-12-20"},
                  "benefits": {**service["benefits"], "network_source": "clinic_library_contract"},
                  "review": {"payments": {"amount_cents": 500, "reference": "ledger"}},
                  "payer_answer_scope": verification}}
    token = prebooking_runtime.current.set(prebooking_runtime.Execution({}, job_id="synthetic-job"))
    try:
        assert prebooking_scenario_decision._eligible(result, practice, payer, [service], {}) == []
    finally:
        prebooking_runtime.current.reset(token)
    assert result["collection"]["amount_cents"] == 2000
    assert result["_payer_answer_scope"] == {**verification, "paid_cents": 500, "payer_id": payer["stediId"]}


@pytest.mark.parametrize('basis,expected', [('clinic_contract', 1500), ('bcbstx_rate_fallback', 0)])
def test_signed_blue_cross_permits_proven_contracted_share_not_unbound_reference(monkeypatch, basis, expected):
    service = line(basis=basis)
    practice = network_participation.NMCT_PRACTICE_ID
    payer = {'stediId': '84980', 'displayName': 'Blue Cross and Blue Shield of Texas'}
    monkeypatch.setattr(prebooking_collection, 'configured_policy', lambda *_: ADVANCE_POLICY)
    monkeypatch.setattr(prebooking_reference_pricing, 'references', lambda *_: ([], False))
    estimate = {'network_status': 'in_network', 'network_evidence': {'source': 'clinic_library_contract'},
                'coverage': {'status': 'active_today'}, 'patient_registration': {'source': 'clinic'},
                'place_of_service': '11', 'financial_gaps': ['deductible'],
                'collection': {'amount_cents': None, 'reason': 'Deductible rule pending',
                    '_evidence_advance': {'amount_cents': 1500, 'method': 'percentage_reference_floor'}},
                '_pricing_scope': {'comparison': {'status': 'matched', 'binding': 'synthetic', 'match_version': 2},
                    'inputs': {'service_date': '2026-12-19'},
                    'benefits': {**service['benefits'], 'network_source': 'clinic_library_contract'},
                    'review': {'payments': {'amount_cents': 500, 'reference': 'ledger'}},
                    'arrival_scenarios': alternatives(service)}}
    asyncio.run(prebooking_scenario_decision.review(estimate, practice, payer, [service], {}))
    result = prebooking_cash.finalize(estimate, practice, payer, '2026-12-19', [service], {})
    assert result['collection']['amount_cents'] == expected
    assert result['collection']['estimated_patient_responsibility_cents'] is None


def test_family_deductible_dependency_reuses_reported_balance():
    from app.insurance.prebooking_payer_call import _scoped_financial_questions
    terms = {"deductible_applicability": "APPLIES",
             "deductible_balance_scope": "family_rule_unverified",
             "accumulator_evidence": {"deductible": {"in_network": {"family": {
                 "annual_cents": 400000, "remaining_cents": 190703, "conflict": False}}}}}
    [question] = _scoped_financial_questions({"network_status": "in_network", "lines": [{"code": "99213", "benefits": terms}]}, "deductible")
    assert "$1,907.03 remaining" in question
    assert "aggregate or embedded" in question
    assert "if embedded" in question


@pytest.mark.parametrize('change', [None,'insufficient_cap','conflict','deductible','coinsurance','protection','other_gap','amount'])
def test_fixed_diagnostic_copay_is_invariant_under_either_household_balance(change):
    service = line('95907', rate=8440, copay=8000, percent='0', period='DAY', basis='bcbstx_rate_fallback')
    terms = service['benefits']
    terms.update(deductible_applies=False, oop_remaining_cents=None, oop_balance_scope='family_rule_unverified',
        accumulator_evidence={'oop':{'in_network':{'individual':{'remaining_cents':584000},'family':{'remaining_cents':1784000}}}})
    estimate = {'network_status':'in_network','allowed_total_cents':8440,'patient_min_cents':None,'patient_max_cents':None,
        'financial_gaps':['out_of_pocket'],'estimate_status':'needs_review','collection':{'basis':'diagnostic_day_copay','amount_cents':8000},
        'lines':[{'code':'95907','units':1,'role':'nerve','allowed_cents':8440,'patient_cents':None}],
        '_pricing_scope':{'comparison':{'status':'matched','binding':'synthetic','match_version':2},
            'benefits':{'active':True,'network_status':'in_network','network_source':'clinic_library_contract'},
            'priced_rows':{service['id']:service},'review':{'selected_ids':[service['id']]}}}
    if change=='insufficient_cap':terms['accumulator_evidence']['oop']['in_network']['individual']['remaining_cents']=1000
    if change=='conflict':terms['accumulator_evidence']['oop']['in_network']['individual']['conflict']=True
    if change=='deductible':terms['deductible_applies']=True
    if change=='coinsurance':terms['coinsurance_percent']='20'
    if change=='protection':estimate['qmb_protected']=True
    if change=='other_gap':estimate['financial_gaps'].append('secondary_coverage')
    if change=='amount':estimate['collection']['amount_cents']=2000
    prebooking_scenarios.project_conditional_range(estimate)
    if change is None:
        assert estimate['patient_min_cents']==estimate['patient_max_cents']==8000
        assert estimate['lines'][0]['patient_cents']==8000 and estimate['financial_gaps']==[]
        assert '$5,840.00' in estimate['issues'][0] and '$17,840.00' in estimate['issues'][0]
    else:
        assert estimate['patient_max_cents'] is None


@pytest.mark.parametrize("change", [None, "different_day", "different_source", "conflict", "secondary", "deductible", "unverified", "unrelated", "protected"])
def test_diagnostic_day_copay_survives_assumed_extent_only_when_shared(change):
    estimate, rows = diagnostic_estimate()
    terms = rows[0]["benefits"]
    terms = rows[0]["benefits"]
    if change == "different_day": terms["copay_period"] = "PROCEDURE"
    if change == "different_source": terms["copay_id"] = "separate"
    if change == "conflict": terms["accumulator_evidence"]["oop"]["in_network"]["individual"]["conflict"] = True
    if change == "secondary": estimate["_pricing_scope"]["benefits"]["has_secondary"] = True
    if change == "deductible": terms["deductible_applies"] = True
    if change == "unverified": terms["service_coverage_confirmed"] = False
    if change == "unrelated": estimate["financial_gaps"].append("clinic_rate")
    if change == "protected": estimate["qmb_protected"] = True
    prebooking_scenarios.project_conditional_range(estimate)
    result = prebooking_cash.finalize(estimate, "synthetic", {"displayName":"Example"}, "2026-12-24", rows)
    if change:
        assert result["collection"]["amount_cents"] == 0
    else:
        assert result["collection"]["amount_cents"] == result["collection"]["estimated_patient_responsibility_cents"] == 8000
        assert result["collection"]["decision"] == "insured"
        assert result["estimate_status"] == "conditional" and result["planning_provisional"]
        assert not result.get("planning_question") and not result["financial_gaps"]
        assert "Confirm the services planned for this visit." not in result["booking_readiness"]["reasons"]
        assert not result["payer_call"]


def diagnostic_estimate():
    rows = [line(code, rate=rate, copay=8000, percent="0", period="DAY", basis="bcbstx_rate_fallback")
            for code, rate in (("95886", 8918), ("95907", 8440))]
    for row in rows:
        row["benefits"].update(copay_id="shared-day", deductible_applies=False, service_coverage_confirmed=True,
            oop_remaining_cents=None, oop_balance_scope="family_rule_unverified",
            accumulator_evidence={"oop":{"in_network":{"individual":{"remaining_cents":576000},"family":{"remaining_cents":1776000}}}})
    estimate = {"coverage":{"status":"active_today"}, "patient_given_name":"A", "patient_family_name":"B",
                "planning_provisional":True, "network_status":"in_network", "allowed_total_cents":17358,
                "patient_min_cents":None, "patient_max_cents":None, "financial_gaps":["out_of_pocket"],
                "estimate_status":"needs_review", "collection":{"basis":"diagnostic_day_copay","amount_cents":8000},
                "lines":[{"code":row["code"],"units":1,"allowed_cents":row["allowed_cents"],"patient_cents":None,
                          "issues":[],"benefits":row["benefits"]} for row in rows],
                "_pricing_scope":{"comparison":{"status":"matched","binding":"synthetic","match_version":2},
                    "benefits":{"active":True,"network_status":"in_network","network_source":"clinic_library_contract"},
                    "priced_rows":{row["id"]:row for row in rows}, "review":{"selected_ids":[row["id"] for row in rows]}}}
    return estimate, rows


@pytest.mark.parametrize("case,expected", [
    ("unconfirmed", 8000), ("office_deductible_unknown", 8000), ("missing_office", 8000), ("shared", 8000), ("separate", 12000), ("different", 8000),
    ("protected", 0), ("secondary", 0), ("conflict", 0), ("paid", 5000),
])
def test_combined_visit_preserves_supported_daily_copay(monkeypatch, case, expected):
    from app.api.routers.staff_flow import staff_prebooking_pricing as pricing

    diagnostic, rows = diagnostic_estimate()
    prebooking_scenarios.project_conditional_range(diagnostic)
    office = line("99204", rate=16000, copay=8000, percent="0", period="DAY", basis="bcbstx_rate_fallback")
    office["benefits"].update(deepcopy(rows[0]["benefits"]), copay_id="office",
        reported_options=[{"id":"office", "kind":"copay", "payer_note":"SPECIALIST OFFICE VISIT"}])
    if case in {"separate", "different"}:
        office["benefits"]["copay_cents"] = 4000
    if case == "separate":
        office["benefits"]["copay_period"] = "PROCEDURE"
    if case in {"unconfirmed", "office_deductible_unknown"}:
        office["benefits"]["deductible_applies"] = None
    if case == "office_deductible_unknown":
        office["benefits"]["reported_options"][0]["payer_note"] = "DIAGNOSTIC MEDICAL PROCEDURE - PROFESSIONAL;OFFICE VISIT - PROFESSIONAL"
    if case == "unconfirmed":
        office["benefits"]["reported_options"][0]["payer_note"] = "OFFICE VISIT - PROFESSIONAL"
    selected = [office, *rows]
    estimate = deepcopy(diagnostic)
    estimate.update(patient_min_cents=None, patient_max_cents=None, allowed_total_cents=33358,
                    financial_gaps=["out_of_pocket", "deductible"], collection={"amount_cents":None})
    scope = estimate["_pricing_scope"]
    scope["priced_rows"][office["id"]] = office
    scope["review"]["selected_ids"].append(office["id"])
    scope.pop("fixed_diagnostic_day_copay")
    estimate["lines"].insert(0, {**office, "role":"visit", "patient_cents":None})
    if case == "missing_office":
        estimate.update(allowed_total_cents=None, collection_blocker="ClinicForce could not establish coverage for every planned service.")
    if case == "protected": estimate["qmb_protected"] = True
    if case == "secondary": scope["benefits"]["has_secondary"] = True
    if case == "conflict": office["benefits"]["oop_remaining_conflict_ids"] = ["conflict"]
    if case == "paid": scope["review"]["payments"] = {"amount_cents":3000, "reference":"receipt"}
    def component(*args, **kwargs):
        if args[-1] == rows:
            return diagnostic
        return {"collection":{"amount_cents":None}, "network_status":"in_network"}
    monkeypatch.setattr(pricing, "_estimate_from_payer", component)
    payer = {"stediId":"example", "displayName":"Example"}
    pricing.apply_independent_office_component(estimate, "practice", {"reason":"EMG plus separate specialist office visit"},
        {"place_of_service":"11"}, payer, {"roles":["Neurology"]}, {}, "2026-12-24", selected, provisional=True,
        unresolved={"98"} if case == "missing_office" else set())
    result = prebooking_cash.finalize(estimate, "practice", payer, "2026-12-24", selected)
    assert result["collection"]["amount_cents"] == expected
    assert not result.get("planning_question") and not result.get("patient_question")
    assert "Confirm the services planned for this visit." not in result["booking_readiness"]["reasons"]
    if case == "office_deductible_unknown":
        assert result["collection"]["office_copay_rule"] == "shared_deductible_unknown"
        assert result["financial_gaps"] == ["deductible"]
        assert len(result["payer_call"]["questions"]) == 1 and "CPT 99204" in result["payer_call"]["questions"][0]
    if case in {"unconfirmed", "different", "office_deductible_unknown", "missing_office"}:
        assert result["collection"]["decision"] == "partial"
        assert result["collection"]["estimated_patient_responsibility_cents"] is None
    if case in {"shared", "separate", "paid"}:
        assert result["collection"]["decision"] == "insured"
        assert result["collection"]["estimated_patient_responsibility_cents"] == (12000 if case == "separate" else 8000)
