"""Synthetic, unsaved eligibility checks for people who have not booked."""
import asyncio
import os
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from app.api.routers import staff
from app.api.routers.staff_flow import staff_prebooking, staff_prebooking_pricing
from app.api.schemas.prebooking import PrebookingEstimateRequest, PrebookingEstimateResponse
from app.insurance import commercial, cpt_rules, network_participation, prebooking, prebooking_bootstrap, prebooking_cash, prebooking_payer_call, prebooking_reason, prebooking_resolution, stedi, stedi_payers, visit_estimate


PAYER = {"stediId": "EXAMPLE", "displayName": "Example Health", "transactionSupport": {"eligibilityCheck": "SUPPORTED"}}
PROVIDER = {"npi": "1234567893", "name": "Example Clinic"}
PERSON = {"payer_id": "EXAMPLE", "given_name": "Pat", "family_name": "Example",
          "birth_date": "1980-01-01", "member_id": "MEM123"}


def test_payer_call_uses_only_payer_contact_and_names_visit_services():
    payer = {"displayName": "Example Health", "contacts": [{"phoneNumber": "(800) 555-0199"}]}
    result = {"collection": {"amount_cents": None}, "financial_gaps": ["cost_sharing", "out_of_pocket"]}
    payload = {"subscriber": {"contacts": [{"phoneNumber": "(212) 555-0000"}]}}
    call = prebooking_payer_call.guidance(result, payer,
        [{"code": "95911"}, {"code": "95886"}], "2027-01-15", payload)
    assert call["phone"] == "(800) 555-0199"
    assert "2027-01-15" in call["script"] and "95911, 95886" in call["script"]
    assert len(call["questions"]) == 2 and call["missing_information"] == ["cost_sharing", "out_of_pocket"]
    assert prebooking_payer_call.payer_phone({}, payload) is None
    assert prebooking_payer_call.payer_phone({}, {"payer": {"contacts": [
        {"communicationNumbers": [{"number": "800-555-0144"}]}]}}) == "800-555-0144"
    assert prebooking_payer_call.guidance({"collection": {"amount_cents": 3000}}, payer,
        [], "2027-01-15") is None


@pytest.mark.parametrize(("route", "payer", "gaps", "portal_name"), [
    ("60054", "Aetna", ["cost_sharing"], None),
    ("84980", "Blue Cross of Texas", ["deductible"], None),
    ("62308", "Cigna", ["payer_cost_estimator"], "Cigna for Health Care Professionals"),
    ("60054", "Aetna", ["secondary_coverage", "cost_sharing"], None),
    ("60054", "Aetna Meritain", ["cost_sharing"], None),
    ("60054", "Aetna Medicare", ["cost_sharing"], None),
    ("OTHER", "Aetna", ["cost_sharing"], None),
])
def test_staff_portal_handoff_matches_bound_payer_and_material_gap(route, payer, gaps, portal_name):
    from app.api.routers.patient_prebooking import _patient_view
    from app.api.schemas.prebooking import PrebookingPayerCall

    result = {"collection": {"amount_cents": 0, "decision": "deferred"},
              "patient_registration": {"member_id": "TEST-PRIVATE-ID"}, "financial_gaps": gaps}
    payer = {"stediId": route, "displayName": payer, "contacts": [{"phoneNumber": "800-555-0140"}]}
    services = [{"code": "95911", "units": 2, "modifiers": ["26"]}]
    call = prebooking_payer_call.guidance(result, payer, services, "2027-01-15", practice_id="primary", pos="11")
    assert call["phone"] == "800-555-0140"
    portal = PrebookingPayerCall.model_validate(call).provider_portal
    if portal_name:
        assert portal and portal.name == portal_name
        assert "95911 × 2 modifiers 26 on 2027-01-15 at POS 11" in portal.instructions
        assert "TEST-PRIVATE-ID" not in portal.model_dump_json()
        assert "?" not in portal.url and "#" not in portal.url
        assert "reference" in portal.evidence_to_record
    else:
        assert portal is None
    if route == "62308":
        video_call = prebooking_payer_call.guidance(
            result, payer, services, "2027-01-15", practice_id="primary", pos="10")
        assert "billing POS and modifier separately from the actual care setting" in video_call["script"]
        assert "Explanation of Estimate" in portal.evidence_to_record
    result["payer_call"] = call
    assert "provider_portal" not in _patient_view(result, "Clinic")["payer_contact"]
    result["patient_registration"] = None
    assert "provider_portal" not in prebooking_payer_call.guidance(
        result, payer, services, "2027-01-15", practice_id="primary", pos="11")


def test_dependent_registration_uses_returned_relationship():
    details = {**PERSON, "relationship": "self"}
    payload = {"subscriber": {"memberId": "MEM123", "name": {"person": {
        "firstName": "Sam", "lastName": "Example"}}, "dateOfBirth": "1950-01-01"},
        "dependent": {"name": {"person": {"firstName": "Pat", "lastName": "Example"}},
                      "dateOfBirth": "1980-01-01", "relationToSubscriber": "Child"}}
    assert prebooking.registration_details(payload, details)["relationship"] == "Child"


def test_dependent_without_member_id_keeps_subscriber_and_patient_separate():
    request = PrebookingEstimateRequest.model_validate({**PERSON, "member_id": "",
        "relationship": "dependent", "subscriber_given_name": "Sam",
        "subscriber_family_name": "Example", "reason": "Office consultation",
        "visit_type": "new", "selected_services": [{"code": "99204", "units": 1}]})
    body = prebooking.request_body(request.model_dump(mode="json"), PAYER, PROVIDER)
    assert "memberId" not in body["subscriber"]
    assert body["subscriber"]["name"]["person"]["firstName"] == "Sam"
    assert body["dependent"]["name"]["person"]["firstName"] == "Pat"


def test_prebooking_cash_reference_uses_exact_active_price_only():
    config = {"id": "synthetic", "filename": "Synthetic clinic schedule",
              "effective_from": "2026-01-01", "rows": [
                  {"code": "99204", "cash_cents": 25000, "price_kind": "per_unit"},
                  {"code": "99204", "cash_cents": 25000, "price_kind": "per_unit"},
                  {"code": "named:both-hands", "label": "Carpal Tunnel Evaluation - Both Hands",
                   "cash_cents": 70000, "price_kind": "named_package"}]}
    with patch.object(prebooking_cash.practice_prices, "current", return_value=config):
        office = prebooking_cash.quote("clinic-1", "2026-11-18", [
            {"id": "office", "code": "99204", "units": 1}])
        emg = prebooking_cash.quote("clinic-1", "2026-11-18", [
            {"id": "ncs", "code": "95911", "units": 1},
            {"id": "needle", "code": "95886", "units": 1}])
    assert office == {"amount_cents": 25000, "source": "Synthetic clinic schedule",
                      "basis": "clinic_cash_schedule", "scope": "full_visit"}
    assert emg is None


def test_legacy_nmct_staff_practice_uses_registered_clinic_cash_schedule():
    config = {"id": "synthetic", "filename": "Synthetic clinic schedule",
              "effective_from": "2026-01-01", "rows": [
                  {"code": "99204", "cash_cents": 25000, "price_kind": "per_unit"}]}
    with patch.object(prebooking_cash.practice_prices, "current", side_effect=[None, config]) as current:
        answer = prebooking_cash.quote(network_participation.NMCT_PRACTICE_ID,
            "2026-12-03", [{"id": "office", "code": "99204", "units": 1}])
    assert answer["amount_cents"] == 25000
    assert [call.args[0] for call in current.call_args_list] == [
        network_participation.NMCT_PRACTICE_ID,
        network_participation.NMCT_REGISTERED_PRACTICE_ID]
    with patch.object(prebooking_cash.practice_prices, "current", return_value=None) as current:
        assert prebooking_cash.quote("another-clinic", "2026-12-03", [
            {"id": "office", "code": "99204", "units": 1}]) is None
    current.assert_called_once_with("another-clinic", "2026-12-03")


def test_unresolved_emg_stays_on_hold_even_when_an_office_cash_price_exists():
    config = {"id": "synthetic", "filename": "Synthetic clinic schedule",
              "effective_from": "2026-01-01", "rows": [
                  {"code": "99204", "cash_cents": 25000, "price_kind": "per_unit"}]}
    selected = [{"id": "office", "code": "99204", "units": 1},
                {"id": "ncs", "code": "95911", "units": 1},
                {"id": "needle", "code": "95886", "units": 1}]
    result = {"coverage": {"status": "active_today"}, "original_medicare": False,
              "collection": {"amount_cents": None, "basis": "needs_review", "reason": "Missing allowance",
                             "components": None}, "benefits": {}, "issues": []}
    payer = {"stediId": "EXAMPLE", "displayName": "Example Commercial"}
    with patch.object(prebooking_cash.practice_prices, "current", return_value=config) as cash_schedule:
        answer = prebooking_cash.finalize(result, network_participation.NMCT_PRACTICE_ID, payer, "2026-11-18", selected)
    cash_schedule.assert_not_called()
    assert answer["collection"]["amount_cents"] == 0
    assert answer["collection"]["decision"] == "deferred"
    assert not answer.get("deposit_lines")
    assert answer.get("cash_reference") is None
    assert answer["next_steps"][0]["value_to_check"] == "Missing allowance"


def test_refundable_deposit_preserves_supported_zero_and_medicare_protection():
    config = {"id": "synthetic", "filename": "Synthetic clinic schedule",
              "effective_from": "2026-01-01", "rows": [
                  {"code": "99204", "cash_cents": 25000, "price_kind": "per_unit"}]}
    selected = [{"id": "office", "code": "99204", "units": 1}]
    payer = {"stediId": "EXAMPLE", "displayName": "Example Commercial"}
    base = {"coverage": {"status": "active_today"}, "collection": {"amount_cents": None},
            "benefits": {}, "original_medicare": False}
    with patch.object(prebooking_cash.practice_prices, "current", return_value=config):
        assert prebooking_cash.finalize({**base, "collection": {"amount_cents": 0}},
            network_participation.NMCT_PRACTICE_ID, payer, "2026-11-18", selected)["collection"]["amount_cents"] == 0
        assert prebooking_cash.finalize({**base, "original_medicare": True},
            network_participation.NMCT_PRACTICE_ID, payer, "2026-11-18", selected)["collection"]["decision"] == "deferred"
        assert prebooking_cash.finalize({**base, "benefits": {"qmb_status": "protected"}},
            network_participation.NMCT_PRACTICE_ID, payer, "2026-11-18", selected)["collection"]["amount_cents"] == 0
        assert prebooking_cash.finalize({**base, "deposit_protected": True},
            network_participation.NMCT_PRACTICE_ID, payer, "2026-11-18", selected)["collection"]["decision"] == "deferred"
        assert prebooking_cash.finalize({**base, "coverage": {"status": "inactive_today"}},
            network_participation.NMCT_PRACTICE_ID, payer, "2026-11-18", selected)["collection"]["amount_cents"] == 0
        assert prebooking_cash.finalize(dict(base), "another-clinic", payer,
            "2026-11-18", selected)["collection"]["amount_cents"] == 0


def test_met_in_network_oop_prevents_generic_cash_deposit():
    config = {"id": "synthetic", "filename": "Synthetic clinic schedule",
              "effective_from": "2026-01-01", "rows": [
                  {"code": "99204", "cash_cents": 25000, "price_kind": "per_unit"}]}
    result = {"coverage": {"status": "active_today"}, "network_status": "in_network",
              "benefits": {"oop_remaining_cents": 0}, "issues": [],
              "lines": [{"code": "99204", "role": "visit", "benefits": {}, "conditions": [], "issues": []}],
              "collection": {"amount_cents": None, "basis": "needs_review",
                             "reason": "Missing CPT allowance", "components": None}}
    payer = {"stediId": "EXAMPLE", "displayName": "Example Commercial"}
    selected = [{"id": "office", "code": "99204", "units": 1}]
    with patch.object(prebooking_cash.practice_prices, "current", return_value=config):
        answer = prebooking_cash.finalize(result, network_participation.NMCT_PRACTICE_ID,
            payer, "2026-11-18", selected)
    assert answer["collection"]["amount_cents"] == 0
    assert answer["collection"]["basis"] == "clinic_claim_deferral"
    assert answer.get("cash_reference") is None
    for changes in ({"network_status": "unknown"},
                    {"benefits": {"oop_remaining_cents": 1000}},
                    {"issues": ["Conflicting out-of-pocket rows"]},
                    {"lines": [{"code": "99204", "role": "visit",
                                "benefits": {"oop_remaining_cents": 1000}}]}):
        with patch.object(prebooking_cash.practice_prices, "current", return_value=config):
            other = prebooking_cash.finalize({**result, **changes,
                "collection": {"amount_cents": None}}, network_participation.NMCT_PRACTICE_ID,
                payer, "2026-11-18", selected)
        assert other["collection"].get("basis") != "clinic_zero_oop_deferral"


def test_prebooking_unknown_amount_names_exact_values_to_resolve():
    base = {"coverage": {"status": "active_today"}, "collection": {"amount_cents": None},
            "plan_name": "Example PPO", "network_status": "in_network", "issues": [],
            "lines": [{"code": "99204", "service_type": "98", "allowed_cents": None,
                       "patient_cents": None}]}
    steps = prebooking_resolution.steps(base)
    assert any("CPT 99204" in step["value_to_check"] and "Allowed amount" in step["value_to_check"]
               for step in steps)
    assert any("deductible remaining" in step["value_to_check"]
               and "out-of-pocket remaining" in step["value_to_check"] for step in steps)

    outside = {**base, "network_status": "out_of_network", "lines": [
        {"code": code, "service_type": "73", "allowed_cents": None, "patient_cents": None}
        for code in ("95911", "95886")]}
    steps = prebooking_resolution.steps(outside)
    assert any("out-of-network" in step["why"] and "95911, 95886" in step["value_to_check"]
               for step in steps)
    assert not any("clinic contract fee" in step["action"] for step in steps)

    rejected = {**base, "coverage": {"status": "payer_rejected"}}
    assert "Active medical coverage" in prebooking_resolution.steps(rejected)[0]["value_to_check"]
    assert prebooking_resolution.steps({**base, "collection": {"amount_cents": 0}}) == []


def test_ai_reason_uses_only_structured_evidence_and_labels_inference():
    reply = {"output": {"message": {"content": [{"toolUse": {
        "name": "choose_prebooking_cause", "input": {"reason_code": "eligibility_terms_omitted"}}}]}}}
    with patch.object(prebooking_reason.boto3, "client") as client:
        client.return_value.converse.return_value = reply
        reason = prebooking_reason.infer("missing_benefits", {
            "coverage": "active", "payer_status": "MEM123",
            "missing_terms": ["office copay", "coinsurance", "Pat"]})
    assert reason.startswith("The insurer's response did not include these visit-specific items: office copay and coinsurance. ")
    assert "Likely explanation (AI inference): " in reason
    assert "cost-sharing terms" in reason
    sent = client.return_value.converse.call_args.kwargs["messages"]
    assert "MEM123" not in str(sent) and "Pat" not in str(sent)


def test_ai_reason_failure_still_explains_what_the_evidence_suggests():
    with patch.object(prebooking_reason.boto3, "client", side_effect=RuntimeError("offline")):
        reason = prebooking_reason.infer("payer_rejected", {"payer_status": "REJECTED"})
    assert reason.startswith("Likely explanation")
    assert "member" in reason.lower()
    assert "did not identify" in reason


def test_ai_reason_discards_unstructured_model_text():
    with patch.object(prebooking_reason.boto3, "client") as client:
        client.return_value.converse.return_value = {"output": {"message": {"content": [
            {"text": "The payer omitted a $50 copay."}]}}}
        reason = prebooking_reason.infer("missing_benefits", {
            "coverage": "active", "missing_terms": ["office copay"]})
    assert "$50" not in reason
    assert "Likely explanation (inference)" in reason


def test_ai_reason_can_name_a_nonapplicable_benefit_without_assuming_zero_cost():
    with patch.object(prebooking_reason.boto3, "client") as client:
        client.return_value.converse.return_value = {"output": {"message": {"content": [
            {"toolUse": {"name": "choose_prebooking_cause",
                         "input": {"reason_code": "category_not_applicable"}}}]}}}
        reason = prebooking_reason.infer("missing_benefits", {
            "coverage": "active", "missing_terms": ["office copay"]})
    assert "does not apply to this plan" in reason
    assert "did not say the visit costs $0" in reason


def test_ai_reason_does_not_call_present_office_rows_omitted():
    payload = {"plans": [{"benefits": {"coInsurance": [{
        "service": {"system": "STC", "value": "98"}, "percent": 0,
        "messages": ["synthetic office condition"]}]}}]}
    assert prebooking_reason.cost_share_rows_present(payload, ["98"])
    assert not prebooking_reason.cost_share_rows_present(payload, ["73"])
    reply = {"output": {"message": {"content": [{"toolUse": {
        "name": "choose_prebooking_cause", "input": {"reason_code": "visit_conditions_unclear"}}}]}}}
    with patch.object(prebooking_reason.boto3, "client") as client:
        client.return_value.converse.return_value = reply
        reason = prebooking_reason.infer("missing_benefits", {
            "coverage": "active", "missing_terms": ["office copay or coinsurance"],
            "service_types": ["98"], "cost_share_rows_present": True})
    assert "returned cost-sharing rows" in reason
    assert "different type of visit or location" in reason
    choices = client.return_value.converse.call_args.kwargs["toolConfig"]["tools"][0]["toolSpec"]["inputSchema"]["json"]["properties"]["reason_code"]["enum"]
    assert "eligibility_terms_omitted" not in choices


def test_conflicting_payer_coinsurance_rows_explain_why_no_term_was_selected():
    from app.insurance.commercial import normalize_stedi_271

    payload = response(status="ACTIVE_COVERAGE", service="98")
    payload["benefitsInformation"] = [{"code": "A", "benefitPercent": 0,
        "coverageLevelCode": "IND", "inPlanNetworkIndicatorCode": "Y",
        "serviceTypeCodes": ["98"], "messages": [label]}
        for label in ("Specialist", "Other office condition")]
    terms = normalize_stedi_271(payload, "98", True, office_visit=True,
                                 place_of_service="11")
    assert terms["coinsurance_percent"] is None
    assert any("different coinsurance rows" in reason for reason in terms["review_reasons"])


def test_prebooking_uses_verified_office_copay_when_rate_is_missing():
    from copy import deepcopy
    from app.api.routers import commercial_estimator
    from test_collection_guidance import scenario
    from testing.synthetic_policy import COPAY_POLICY

    case = scenario(1500)
    comparison = {"status": "matched", "binding": "synthetic-binding", "match_version": 2}
    case["identity"] = comparison
    case["benefits"].update(identity=comparison, service_date_matches=True,
                            oop_remaining_cents=331000, coinsurance_percent="0")
    case["price_range"].update(complete=False, patient_min_cents=None, patient_max_cents=None)
    line = case["price_range"]["lines"][0]
    line.update(allowed_cents=None, allowed_basis="clinic_contract", calculation=None,
                rate_resolution={"status": "RATE_UNAVAILABLE"})
    line["benefits"].update(copay_cents=1500, coinsurance_percent="0",
        oop_remaining_cents=331000, copay_period="VISIT", copay_id="synthetic-office-copay",
        reported_options=[{"id": "synthetic-office-copay", "kind": "copay",
            "service_type_code": "98", "amount_cents": 1500, "network": "IN_NETWORK",
            "time_period": "VISIT", "coverage_level": "INDIVIDUAL",
            "payer_note": "PHYSICIAN OFFICE VISIT SPECIALIST"}])
    selected = [{"id": "office", "code": "99203", "units": 1}]
    with patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[
            {"stedi_payer_id": "EXAMPLE", "rules": {"collection_policy": COPAY_POLICY}}]):
        result = staff_prebooking._prospective_collection(network_participation.NMCT_PRACTICE_ID,
            "EXAMPLE", case["benefits"], comparison, case["price_range"], selected, None, False)
    assert result["amount_cents"] == 1500
    assert result["basis"] == "office_copay"
    assert result["components"] is None

    with patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[]):
        no_rule = staff_prebooking._prospective_collection(network_participation.NMCT_PRACTICE_ID,
            "EXAMPLE", case["benefits"], comparison, case["price_range"], selected, None, False)
    assert no_rule["amount_cents"] is None
    assert "no approved policy" in no_rule["reason"]

    details = {**PERSON, "reason": "New patient office consultation", "visit_type": "new"}
    selected = prebooking.validate_services([{"code": "99203", "units": 1}], "new", details["reason"])
    payload = response()
    payload["plans"][0]["name"] = "Example PPO"
    context = {"billing_npi": PROVIDER["npi"], "rendering_npi": PROVIDER["npi"],
               "location_id": "office-1", "place_of_service": "11"}

    def office_copay_without_rate(result, practice_id, inputs, source, payer_id, benefits, **kwargs):
        benefits.update({key: value for key, value in case["benefits"].items() if key != "identity"})
        result["network_evidence"] = {"source": "clinic_library_contract",
                                      "decision": "confirmed_participating"}
        price = deepcopy(case["price_range"])
        price["lines"][0]["id"] = selected[0]["id"]
        result["price_range"] = price

    with patch.object(commercial_estimator, "_attach_previsit_pricing",
                      side_effect=office_copay_without_rate), \
         patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[
             {"stedi_payer_id": "EXAMPLE", "rules": {"collection_policy": COPAY_POLICY}}]):
        quote = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
            details, context, PAYER, PROVIDER, payload, "2026-10-27", selected)
    assert quote["collection"]["amount_cents"] == 1500
    assert quote["allowed_total_cents"] is None
    assert quote["patient_max_cents"] is None

    # A retained reference can be present while the calculator has withheld
    # the entire line with no classified issue (observed in historical replay).
    line.update(allowed_cents=11156, allowed_basis="bcbstx_rate_fallback", calculation=None,
                rate_resolution={"status": "RESOLVED"}, issues=[])
    with patch.object(commercial_estimator, "_attach_previsit_pricing",
                      side_effect=office_copay_without_rate), \
         patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[]):
        unresolved = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
            details, context, PAYER, PROVIDER, payload, "2026-10-27", selected)
    assert unresolved["patient_max_cents"] is None
    assert unresolved["collection"]["amount_cents"] == 1500
    assert "clinic_rate" in unresolved["financial_gaps"]


@pytest.mark.parametrize("service_type", ["98", "BY", "BQ"])
@pytest.mark.parametrize("basis,allowed,protection,remaining,expected", [
    ("bcbstx_rate_fallback", 7615, "not_qmb", 732810, 5500),
    ("bcbstx_rate_fallback", 4000, "not_qmb", 732810, 5500),
    ("clinic_contract", 4000, "not_qmb", 732810, 5500),
    ("clinic_contract", 7615, "not_qmb", 732810, 5500),
    ("bcbstx_rate_fallback", 7615, "unknown", 732810, None),
    ("bcbstx_rate_fallback", 7615, "qmb", 732810, None),
    ("bcbstx_rate_fallback", 7615, "not_qmb", None, None),
])
def test_prebooking_exact_office_copay_is_independent_of_unrelated_reference_and_annual_disclosure(
        service_type, basis, allowed, protection, remaining, expected):
    from test_collection_guidance import scenario

    case = scenario(5500)
    comparison = {"status": "matched", "binding": "synthetic-binding", "match_version": 2}
    case["benefits"].update(identity=comparison, service_date_matches=True, oop_remaining_cents=remaining,
        coinsurance_percent="0", plan_details={"names": ["Example Medicare Advantage PPO"]})
    case["price_range"].update(complete=False, patient_min_cents=None, patient_max_cents=None)
    line = case["price_range"]["lines"][0]
    annual = "The payer returned a conflicting annual individual out-of-pocket maximum across benefit network tiers, effective periods. Match the applicable plan and effective dates with the payer."
    case["benefits"].update(oop_remaining_cents=None, oop_annual_conflict_ids=["annual-one", "annual-two"], review_reasons=[annual])
    line.update(code="99213", allowed_cents=allowed, allowed_basis=basis, calculation=None,
                rate_resolution={"status": "RESOLVED"}, issues=[annual])
    line["benefits"].update(copay_cents=5500, coinsurance_percent="0", deductible_applies=False,
        network_status="in_network", oop_remaining_cents=remaining, copay_period="VISIT", copay_id="synthetic-office-copay",
        oop_annual_conflict_ids=["annual-one", "annual-two", "annual-three"], review_reasons=[annual],
        reported_options=[{"id": "synthetic-office-copay", "kind": "copay", "service_type_code": service_type,
            "amount_cents": 5500, "network": "IN_NETWORK", "time_period": "VISIT", "coverage_level": "INDIVIDUAL",
            "payer_note": "PHYSICIAN OFFICE VISIT SPECIALIST"},
            *[{"id": key, "kind": "out_of_pocket", "service_type_code": "30", "coverage_level": "INDIVIDUAL",
               "network": network, "time_period": "CALENDAR_YEAR", "amount_cents": amount}
              for key, network, amount in [("annual-one", "IN_NETWORK", 850000),
                   ("annual-two", "IN_AND_OUT_OF_NETWORK", 0), ("annual-three", "IN_AND_OUT_OF_NETWORK", 1390000)]]])
    selected = [{"id": "office", "code": "99213", "units": 1}]
    billing_protection = {"status": protection, "reference": "synthetic-hets", "verified_at": "2026-12-22T12:00:00Z",
                          "identity_binding": comparison["binding"]}
    with patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[]):
        result = staff_prebooking._prospective_collection(network_participation.NMCT_PRACTICE_ID,
            "KMQTZ", case["benefits"], comparison, case["price_range"], selected, None, False,
            payer_name="UnitedHealthcare", billing_protection=billing_protection, place_of_service="11")
        if service_type in {"BY", "BQ"} and expected:
            remote = staff_prebooking._prospective_collection(network_participation.NMCT_PRACTICE_ID,
                "KMQTZ", case["benefits"], comparison, case["price_range"], selected, None, False,
                payer_name="UnitedHealthcare", billing_protection=billing_protection, place_of_service="10")
            assert remote["amount_cents"] is None
    assert result["amount_cents"] == expected
    if expected:
        assert result["basis"] == "office_copay"
        assert result["components"] is None
    assert line["issues"] == [annual]
    assert line["allowed_cents"] == allowed
    if expected:
        from app.insurance import prebooking_benefit_review, prebooking_cash
        disclosure, = prebooking_benefit_review.display_line_issues(line, result)
        assert "in-network $8,500.00" in disclosure
        assert "combined in/out-of-network $0.00 vs $13,900.00" in disclosure
        assert "remaining $7,328.10 supports the office copay" in disclosure
        finalized = prebooking_cash.finalize({"coverage": {"status": "active_today"}, "collection": result,
            "network_status": "in_network", "financial_gaps": ["clinic_rate"]},
            network_participation.NMCT_PRACTICE_ID, {"stediId": "KMQTZ", "displayName": "UnitedHealthcare"},
            "2026-12-22", selected)
        assert finalized["collection"]["amount_cents"] == expected
        assert finalized["payer_call"] is None and finalized["next_steps"] == []


@pytest.mark.parametrize("active,matched,route,expected", [
    (True, True, "87726", False), (False, True, "87726", True),
    (True, False, "87726", True), (True, True, "EXAMPLE", True),
])
def test_prospective_verified_payer_route_removes_unrelated_ecw_mapping_issue(active, matched, route, expected):
    from app.insurance.prebooking_benefit_review import prospective_pricing_issues
    issue = "This practice has no approved Stedi payer mapping for this appointment's eCW coverage."
    benefits = {"active": active, "service_date_matches": True, "network_status": "in_network",
                "network_source": "clinic_library_contract"}
    comparison = {"status": "matched" if matched else "review", "binding": "synthetic", "match_version": 2}
    remaining = prospective_pricing_issues([issue, "Contracted allowance is missing"], {"payerId": route},
        {"stediId": "KMQTZ", "primaryPayerId": "87726"}, benefits, comparison)
    assert (issue in remaining) is expected
    assert "Contracted allowance is missing" in remaining


def test_raw_office_271_copay_reaches_arrival_collection_without_a_clinic_rate():
    from testing.synthetic_policy import COPAY_POLICY

    payload = response()
    payload["plans"][0]["name"] = "Example PPO"
    rows = payload["plans"][0]["benefits"]
    rows["statuses"].append({"status": "ACTIVE_COVERAGE",
                             "service": {"system": "STC", "value": "98"}})
    office = {"service": {"system": "STC", "value": "98"},
              "coverageLevel": "INDIVIDUAL", "network": {"indicator": "IN_NETWORK"},
              "messages": ["PHYSICIAN OFFICE VISIT SPECIALIST"]}
    rows["coPayment"] = [{**office, "amount": "15", "timePeriod": "VISIT"}]
    rows["coInsurance"] = [{**office, "percent": "0"}]
    rows["outOfPocket"] = [{"service": {"system": "STC", "value": "30"},
                            "coverageLevel": "INDIVIDUAL", "network": {"indicator": "IN_NETWORK"},
                            "amount": "3000", "timePeriod": "REMAINING"}]
    benefits = commercial.normalize_stedi_271(payload, "30", True,
        service_date="2026-10-27", place_of_service="11", provider_npi=PROVIDER["npi"])
    comparison = {"status": "matched", "binding": "synthetic", "match_version": 2}
    benefits.update(identity=comparison, network_status="in_network",
                    network_source="clinic_library_contract")
    selected = prebooking.validate_services([{"code": "99203", "units": 1}], "new", "Office visit")
    price = visit_estimate.price_lines(selected, [], benefits,
        {"cost_share": "payer_returned", "place_of_service": "11", "provider_npi": PROVIDER["npi"]},
        payload=payload, service_date="2026-10-27")
    assert benefits["copay_cents"] is None
    assert price["lines"][0]["benefits"]["copay_cents"] == 1500
    with patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[
            {"stedi_payer_id": "EXAMPLE", "rules": {"collection_policy": COPAY_POLICY}}]):
        amount = staff_prebooking._prospective_collection(network_participation.NMCT_PRACTICE_ID,
            "EXAMPLE", benefits, comparison, price, selected,
            {"decision": "confirmed_participating", "source": "clinic_library_contract"}, False)
    assert amount["amount_cents"] == 1500
    assert amount["basis"] == "office_copay"
    with patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[]):
        automatic = staff_prebooking._prospective_collection(network_participation.NMCT_PRACTICE_ID,
            "EXAMPLE", benefits, comparison, price, selected,
            {"decision": "confirmed_participating", "source": "clinic_library_contract"}, False)
    assert automatic["amount_cents"] == 1500

    del rows["coPayment"]
    without_copay = visit_estimate.price_lines(selected, [], benefits,
        {"cost_share": "payer_returned", "place_of_service": "11", "provider_npi": PROVIDER["npi"]},
        payload=payload, service_date="2026-10-27")
    with patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[
            {"stedi_payer_id": "EXAMPLE", "rules": {"collection_policy": COPAY_POLICY}}]):
        no_amount = staff_prebooking._prospective_collection(network_participation.NMCT_PRACTICE_ID,
            "EXAMPLE", benefits, comparison, without_copay, selected,
            {"decision": "confirmed_participating", "source": "clinic_library_contract"}, False)
    assert no_amount["amount_cents"] is None
    assert staff_prebooking._unresolved_collection()["amount_cents"] is None

    from app.api.routers import commercial_estimator

    def price_office_only(result, practice_id, inputs, source, payer_id, payer_benefits, **kwargs):
        payer_benefits.update(network_status="in_network", network_source="clinic_library_contract")
        result["network_evidence"] = {"decision": "confirmed_participating",
                                      "source": "clinic_library_contract"}
        result["price_range"] = visit_estimate.price_lines(result["codes"], [], payer_benefits,
            {"cost_share": "payer_returned", "place_of_service": "11", "provider_npi": PROVIDER["npi"]},
            payload=payload, service_date="2026-10-27")

    context = {"billing_npi": PROVIDER["npi"], "rendering_npi": PROVIDER["npi"],
               "location_id": "office-1", "place_of_service": "11"}
    details = {**PERSON, "reason": "Office visit", "visit_type": "new"}
    with patch.object(commercial_estimator, "_attach_previsit_pricing", side_effect=price_office_only), \
         patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[]):
        quote = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
            details, context, PAYER, PROVIDER, payload, "2026-10-27", selected)
    assert quote["collection"]["amount_cents"] is None
    assert "does not say whether the office visit is subject to the deductible" in quote["collection"]["reason"]

    rows["deductible"] = [{**office, "amount": "0", "timePeriod": "CALENDAR_YEAR"}]
    with patch.object(commercial_estimator, "_attach_previsit_pricing", side_effect=price_office_only), \
         patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[]):
        waived = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
            details, context, PAYER, PROVIDER, payload, "2026-10-27", selected)
    assert "does not say whether the office visit is subject to the deductible" not in waived["collection"]["reason"]


def test_prebooking_collects_priced_coinsurance_after_family_deductible_is_met_without_policy():
    from test_visit_estimate import payload as medical_271

    raw = medical_271()
    raw['benefitsInformation'].append({**raw['benefitsInformation'][1],
        'coverageLevelCode': 'FAM', 'benefitAmount': '0'})
    benefits = commercial.normalize_stedi_271(raw, '98', True,
        service_date='2026-11-17')
    comparison = {'status': 'matched', 'binding': 'synthetic-member', 'match_version': 2}
    benefits.update(identity=comparison, network_status='in_network',
                    network_source='clinic_library_contract')
    selected = prebooking.validate_services([{'code': '99204', 'units': 1}],
        'new', 'Office consultation')
    price = visit_estimate.price_lines(selected,
        [{'code': '99204', 'allowed_cents': 10000, 'basis': 'clinic_contract',
          'source_reference': 'synthetic-contract'}], benefits,
        {'cost_share': 'payer_returned'}, payload=raw, service_date='2026-11-17')
    assert price['patient_max_cents'] == 2000
    with patch.object(staff_prebooking.commercial_store, 'list_connections', return_value=[]):
        amount = staff_prebooking._prospective_collection(
            network_participation.NMCT_PRACTICE_ID, 'EXAMPLE', benefits,
            comparison, price, selected, {'decision': 'confirmed_participating'}, True)
    assert amount['amount_cents'] == 2000
    assert amount['basis'] == 'anticipated_services'

    # The approved UHC 99204 fee follows the same family-deductible and
    # coinsurance path before any eCW patient or appointment exists.
    import sqlite3
    from pathlib import Path
    imported = sqlite3.connect(':memory:')
    imported.executescript((Path(__file__).resolve().parents[1] /
        'scripts/sql/2026-11-13-payer-fee-schedules.sql').read_text())
    allowed = imported.execute("SELECT allowed_cents FROM payer_fee_schedule WHERE payer_key='uhc' "
        "AND category='commercial' AND code='99204'").fetchone()[0]
    fee_price = visit_estimate.price_lines(selected,
        [{'code': '99204', 'allowed_cents': allowed, 'basis': 'payer_fee_schedule',
          'source_reference': 'synthetic-import'}], benefits,
        {'cost_share': 'payer_returned'}, payload=raw, service_date='2026-11-17')
    assert fee_price['patient_max_cents'] == 3008
    with patch.object(staff_prebooking.commercial_store, 'list_connections', return_value=[]):
        fee_amount = staff_prebooking._prospective_collection(
            network_participation.NMCT_PRACTICE_ID, 'EXAMPLE', benefits,
            comparison, fee_price, selected, {'decision': 'confirmed_participating'}, True)
    assert fee_amount['amount_cents'] == 3008


def test_prebooking_binds_unique_uhc_choice_plus_product_from_member_network():
    from app.api.routers import commercial_estimator

    payload = response()
    payload['subscriber']['additionalInformation'] = {
        'group': {'number': 'SYNTHETIC', 'name': 'Synthetic employer benefit plan'},
        'planNetwork': {'name': 'UNITEDHEALTHCARE CHOICE PLUS'}}
    details = {**PERSON, 'reason': 'Office consultation', 'visit_type': 'new'}
    context = {'billing_npi': PROVIDER['npi'], 'rendering_npi': PROVIDER['npi'],
               'location_id': 'office-1', 'place_of_service': '11'}
    payer = {**PAYER, 'displayName': 'UnitedHealthcare'}
    lines = prebooking.validate_services([{'code': '99204', 'units': 1}], 'new', details['reason'])
    sources = []

    def capture(result, practice_id, inputs, source, payer_id, benefits, **kwargs):
        sources.append(source)
        result['price_range'] = {}

    with patch.object(commercial_estimator, '_attach_previsit_pricing', side_effect=capture):
        staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
            details, context, payer, PROVIDER, payload, '2026-11-17', lines)
        payload['subscriber']['additionalInformation']['group']['name'] = 'Synthetic Medicare plan'
        staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
            details, context, payer, PROVIDER, payload, '2026-11-17', lines)
    assert sources[0]['plan'] == 'UnitedHealthcare Choice Plus'
    assert sources[0]['payer_plan_bound'] is True
    assert sources[1]['plan'] == ''
    assert sources[1]['payer_plan_bound'] is False

def test_prebooking_pdf_pattern_gives_zero_arrival_and_names_missing_clinic_rates():
    from app.api.routers import commercial_estimator

    details = {**PERSON, "reason": "Office visit and possible two-extremity needle EMG",
               "visit_type": "new"}
    lines = prebooking.validate_services([{"code": "99203", "units": 1},
        {"code": "95861", "units": 1}], "new", details["reason"])
    payload = response()
    payload["plans"][0]["name"] = "Example PPO"
    context = {"billing_npi": PROVIDER["npi"], "rendering_npi": PROVIDER["npi"],
               "location_id": "office-1", "place_of_service": "11"}

    def no_rates(result, practice_id, inputs, source, payer_id, benefits, **kwargs):
        benefits.update(network_status="in_network", network_source="clinic_library_contract")
        result["network_evidence"] = {"decision": "confirmed_participating",
                                      "source": "clinic_library_contract"}
        result["price_range"] = {"complete": False, "mode": "services", "lines": [
            {"id": row["id"], "code": row["code"], "units": 1, "allowed_cents": None,
             "rate_resolution": {"status": "RATE_UNAVAILABLE"}, "benefits": {},
             "issues": [], "conditions": []} for row in lines]}

    with patch.object(commercial_estimator, "_attach_previsit_pricing", side_effect=no_rates), \
         patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[]):
        result = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
            details, context, PAYER, PROVIDER, payload, "2026-10-27", lines)
    assert result["collection"]["amount_cents"] is None
    assert result["collection"]["basis"] == "needs_review"
    assert result["patient_max_cents"] is None
    assert result["allowed_total_cents"] is None
    assert any("no matching NMCT contract or approved payer fee" in issue for issue in result["issues"])


def test_prebooking_keeps_sourced_out_of_network_allowance_and_reconciled_share():
    from app.api.routers import commercial_estimator

    details = {**PERSON, "reason": "Office consultation", "visit_type": "new"}
    selected = prebooking.validate_services([{"code": "99204", "units": 1}], "new", details["reason"])
    context = {"billing_npi": PROVIDER["npi"], "rendering_npi": PROVIDER["npi"],
               "location_id": "office-1", "place_of_service": "11"}
    payload = response()
    payload["plans"][0]["name"] = "Synthetic PPO"
    basis = {"value": "payer_out_of_network"}

    def sourced_allowance(result, practice_id, inputs, source, payer_id, benefits, **kwargs):
        benefits.update(network_status="out_of_network", network_source="clinic_no_insurer_contract")
        result["price_range"] = {"complete": True, "conditional": False, "mode": "services",
            "lines": [{"id": selected[0]["id"], "code": "99204", "units": 1,
                       "allowed_cents": 10000, "allowed_basis": basis["value"],
                       "rate_source": "Synthetic member-bound payer quote",
                       "rate_resolution": {"status": "RESOLVED"},
                       "calculation": {"patient_cents": 3000, "plan_cents": 7000},
                       "benefits": {}, "issues": [], "conditions": []}],
            "allowed_min_cents": 10000, "allowed_max_cents": 10000,
            "plan_min_cents": 7000, "plan_max_cents": 7000,
            "patient_min_cents": 3000, "patient_max_cents": 3000}

    with patch.object(commercial_estimator, "_attach_previsit_pricing", side_effect=sourced_allowance), \
         patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[]):
        quote = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
            details, context, PAYER, PROVIDER, payload, "2026-11-18", selected)
    assert quote["network_status"] == "out_of_network"
    assert quote["allowed_total_cents"] == 10000
    assert quote["patient_max_cents"] == 3000
    assert quote["lines"][0]["rate_source"] == "Synthetic member-bound payer quote"
    assert quote["collection"]["amount_cents"] is None  # No OON advance policy was approved.
    basis["value"] = "payer_fee_schedule"
    with patch.object(commercial_estimator, "_attach_previsit_pricing", side_effect=sourced_allowance), \
         patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[]):
        wrong_basis = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
            details, context, PAYER, PROVIDER, payload, "2026-11-18", selected)
    assert wrong_basis["allowed_total_cents"] is None
    assert wrong_basis["patient_max_cents"] is None


def test_out_of_network_office_pdf_pattern_names_returned_deductible():
    from app.api.routers import commercial_estimator

    office = {"service": {"system": "STC", "value": "98"},
              "coverageLevel": "INDIVIDUAL", "network": {"indicator": "OUT_OF_NETWORK"},
              "messages": ["OFFICE VISIT - PROFESSIONAL"]}
    payload = {"subscriber": {"memberId": "SYNTHETIC123", "name": {"person": {
        "firstName": "Sam", "lastName": "Example"}}, "dateOfBirth": "1970-01-01"},
        "dependent": {"name": {"person": {"firstName": "Pat", "lastName": "Example"}},
                      "dateOfBirth": "2000-01-01", "relationToSubscriber": "Child"},
        "plans": [{"name": "Synthetic PPO", "benefits": {
            "statuses": [{"status": "ACTIVE_COVERAGE", "service": {"system": "STC", "value": "30"},
                          "insuranceType": "PREFERRED_PROVIDER_ORGANIZATION_PPO"}],
            "coInsurance": [{**office, "percent": "0", "timePeriod": "VISIT"}],
            "deductible": [{**office, "amount": "4200", "timePeriod": "CALENDAR_YEAR"},
                           {**office, "amount": "4200", "timePeriod": "REMAINING"}]}}]}
    details = {"payer_id": "EXAMPLE", "given_name": "Pat", "family_name": "Example",
               "birth_date": "2000-01-01", "member_id": "SYNTHETIC123",
               "reason": "Office visit", "visit_type": "new", "relationship": "self"}
    selected = prebooking.validate_services([{"code": "99203", "units": 1}], "new", "Office visit")
    context = {"billing_npi": PROVIDER["npi"], "rendering_npi": PROVIDER["npi"],
               "location_id": "office-1", "place_of_service": "11"}

    def price_office_only(result, practice_id, inputs, source, payer_id, benefits, **kwargs):
        result["price_range"] = visit_estimate.price_lines(result["codes"], [], benefits,
            {"cost_share": "payer_returned", "place_of_service": "11", "provider_npi": PROVIDER["npi"]},
            payload=payload, service_date="2026-11-18")

    with patch.object(commercial_estimator, "_attach_previsit_pricing", side_effect=price_office_only), \
         patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[]):
        quote = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
            details, context, PAYER, PROVIDER, payload, "2026-11-18", selected)
    assert quote["collection"]["amount_cents"] is None
    assert quote["plan_type"] == "PPO"
    assert quote["network_status"] == "unknown"
    assert "out-of-network office cost-sharing rows" in quote["issues"][0]
    assert "$4,200.00 remaining individual deductible" in quote["issues"][0]
    assert "did not confirm whether this NMCT provider is out of network" in quote["issues"][0]

    office["network"]["indicator"] = "IN_NETWORK"
    with patch.object(commercial_estimator, "_attach_previsit_pricing", side_effect=price_office_only), \
         patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[]):
        in_network_rows = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
            details, context, PAYER, PROVIDER, payload, "2026-11-18", selected)
    assert not any("out-of-network office cost-sharing rows" in reason for reason in in_network_rows["issues"])


def test_prebooking_plan_type_requires_one_active_medical_type():
    status = {"status": "ACTIVE_COVERAGE", "service": {"system": "STC", "value": "30"},
              "insuranceType": "HEALTH_MAINTENANCE_ORGANIZATION_HMO_MEDICARE_RISK"}
    payload = {"plans": [{"benefits": {"statuses": [status]}}]}
    assert prebooking.plan_type(payload) == "HMO"
    for insurance_type, expected in (("PREFERRED_PROVIDER_ORGANIZATION_PPO", "PPO"),
            ("PREFERRED_PROVIDER_ORGANIZATION", "PPO"), ("EXCLUSIVE_PROVIDER_ORGANIZATION", "EPO"),
            ("POINT_OF_SERVICE", "POS"), ("HEALTH_MAINTENANCE_ORGANIZATION", "HMO")):
        status["insuranceType"] = insurance_type
        assert prebooking.plan_type(payload) == expected
    status["insuranceType"] = "EXCLUSIVE_PROVIDER_ORGANIZATION"
    payload["plans"][0]["benefits"]["statuses"].append({**status, "insuranceType": "HEALTH_MAINTENANCE_ORGANIZATION_HMO"})
    assert prebooking.plan_type(payload) is None
    payload["plans"][0]["benefits"]["statuses"] = [{**status, "status": "INACTIVE_COVERAGE"}]
    assert prebooking.plan_type(payload) is None


def test_medical_program_in_stedi_status_blocks_generic_cash_deposit():
    from app.api.routers import commercial_estimator

    payload = response()
    payload["plans"][0]["name"] = "Humana Honor"
    payload["plans"][0]["benefits"]["statuses"][0]["insuranceType"] = (
        "HEALTH_MAINTENANCE_ORGANIZATION_HMO_MEDICARE_RISK")
    context = {"billing_npi": PROVIDER["npi"], "rendering_npi": PROVIDER["npi"],
               "location_id": "office-1", "place_of_service": "11"}
    details = {**PERSON, "reason": "New office visit", "visit_type": "new"}
    selected = prebooking.validate_services([{"code": "99204", "units": 1}], "new", details["reason"])
    with patch.object(commercial_estimator, "_attach_previsit_pricing", return_value=None):
        result = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
            details, context, {"stediId": "SYNTHETIC", "displayName": "Humana"},
            PROVIDER, payload, "2026-11-18", selected)
    assert result["deposit_protected"] is True
    assert prebooking_cash.public_program_reported(
        {"plans": [{"name": "UHC Dual Special Needs PPO"}]},
        {"names": ["UHC Dual Special Needs PPO"]})
    assert prebooking_cash.public_program_reported(
        {"benefitsInformation": [{"code": "1", "insuranceType": "MEDICARE_RISK"}]},
        {"names": []})
    assert not prebooking_cash.public_program_reported(
        {"plans": [{"name": "Example Commercial PPO"}]},
        {"names": ["Example Commercial PPO"]})


def test_prospective_public_program_protection_blocks_even_a_positive_cost_share(monkeypatch):
    from app.api.routers import commercial_estimator
    from app.api.routers.staff_flow import staff_prebooking_pricing as pricing

    payload = response()
    payload["plans"][0]["name"] = "Example Medicare Advantage HMO"
    payload["plans"][0]["benefits"]["statuses"][0]["insuranceType"] = "HEALTH_MAINTENANCE_ORGANIZATION_HMO_MEDICARE_RISK"
    details = {**PERSON, "reason": "Office visit", "visit_type": "new"}
    selected = prebooking.validate_services([{"code": "99204", "units": 1}], "new", details["reason"])
    context = {"billing_npi": PROVIDER["npi"], "rendering_npi": PROVIDER["npi"],
               "location_id": "office-1", "place_of_service": "11"}
    monkeypatch.setattr(commercial_estimator, "_attach_previsit_pricing", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pricing, "_prospective_collection", lambda *_args, **_kwargs: {
        "amount_cents": 3000, "basis": "office_copay", "reason": "Fixed reported office copay", "components": None})
    result = pricing._estimate_from_payer(network_participation.NMCT_PRACTICE_ID, details, context,
        {"stediId": "SYNTHETIC", "displayName": "Example Medical"}, PROVIDER, payload, "2026-11-18", selected)
    assert result["collection"]["amount_cents"] is None
    assert "billing_protection" in result["financial_gaps"]


def test_prebooking_passes_verified_rendering_specialty_to_office_benefits():
    from app.api.routers import commercial_estimator

    payload = response()
    payload["plans"][0]["name"] = "Synthetic Humana Essentials"
    context = {"billing_npi": PROVIDER["npi"], "rendering_npi": PROVIDER["npi"],
               "location_id": "office-1", "place_of_service": "11"}
    details = {**PERSON, "reason": "New patient visit", "visit_type": "new"}
    selected = prebooking.validate_services([{"code": "99204", "units": 1}], "new", details["reason"])
    seen = {}

    def capture(result, practice_id, inputs, source, payer_id, benefits, **kwargs):
        seen.update(source["rendering_provider"])
        result["price_range"] = {"mode": "services", "lines": []}

    provider = {**PROVIDER, "roles": ["Psychiatry & Neurology, Neurology"]}
    with patch.object(commercial_estimator, "_attach_previsit_pricing", side_effect=capture):
        staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
            details, context, {"stediId": "UYORK", "displayName": "Humana"},
            provider, payload, "2026-12-04", selected)
    assert seen["roles"] == provider["roles"]


@pytest.mark.parametrize("clearance_source", ["staff", "dated_hets", "raw_mbi", "chart_hets", "state"])
def test_humana_specialist_office_prebooking_collects_sourced_99204_copay(clearance_source):
    from app.api.routers import commercial_estimator

    def row(service, **values):
        return {"service": {"system": "STC", "value": service}, **values}

    def office(label, **values):
        return row("98", coverageLevel="INDIVIDUAL", network={"indicator": "IN_NETWORK"},
                   messages=[label], **values)

    payload = response()
    payload["payerId"] = "UYORK"
    plan = payload["plans"][0]
    plan["name"] = "Synthetic Humana Essentials"
    plan["benefits"]["statuses"][0].update(
        messages=["Medicare PPO"], insuranceType="PREFERRED_PROVIDER_ORGANIZATION_PPO")
    plan["benefits"]["statuses"].append(row("98", status="ACTIVE_COVERAGE"))
    labels = ["PHYSICIAN OFFICE VISIT PCP", "PHYSICIAN OFFICE VISIT SPECIALIST",
              "PHYSICIAN OFFICE VISIT FREESTANDING RAD CTR"]
    plan["benefits"]["coPayment"] = [office(label, amount=40 if "SPECIALIST" in label else 0,
        timePeriod="VISIT" if "SPECIALIST" in label else "CALENDAR_YEAR") for label in labels]
    plan["benefits"]["coInsurance"] = [office(label, percent=0) for label in labels]
    plan["benefits"]["deductible"] = [office(labels[1], amount=0)]
    plan["benefits"]["outOfPocket"] = [row("30", amount=7901.36,
        timePeriod="REMAINING", coverageLevel="INDIVIDUAL",
        network={"indicator": "IN_NETWORK"})]
    details = {**PERSON, "reason": "New patient office visit", "visit_type": "new"}
    selected = prebooking.validate_services([{"code": "99204", "units": 1}], "new", details["reason"])
    context = {"billing_npi": PROVIDER["npi"], "rendering_npi": PROVIDER["npi"],
               "location_id": "office-1", "place_of_service": "11"}

    def price(result, practice_id, inputs, source, payer_id, benefits, **kwargs):
        benefits.update(network_status="in_network", network_source="clinic_library_contract")
        result["network_evidence"] = {"source": "clinic_library_contract",
                                      "decision": "confirmed_participating"}
        result["price_range"] = visit_estimate.price_lines(result["codes"],
            [{"code": "99204", "allowed_cents": 17147}], benefits,
            {"cost_share": "payer_returned", "place_of_service": "11",
             "office_service_types": ["98", "BQ", "BY", "1"],
             "provider_specialties": source["rendering_provider"]["roles"]},
            payload=payload, service_date="2026-12-04")

    provider = {**PROVIDER, "roles": ["Psychiatry & Neurology, Neurology"]}
    assert prebooking.explicit_service_benefits(payload, "98", "2026-12-04",
        selected, provider, context)
    with patch.object(commercial_estimator, "_attach_previsit_pricing", side_effect=price), \
         patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[]):
        result = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
            details, context, {"stediId": "UYORK", "displayName": "Humana"},
            provider, payload, "2026-12-04", selected)
    assert result["benefits"]["copay_cents"] == 4000
    assert result["benefits"]["coinsurance_percent"] == "0"
    assert result["patient_max_cents"] == 4000
    assert result["collection"]["amount_cents"] is None
    assert result["deposit_protected"] is True
    assert result["benefits"]["oop_remaining_cents"] is not None
    if clearance_source == "staff":
        details["billing_protection"] = {"status": "not_qmb", "reference": "synthetic-payer-ref",
                                         "notes": "Synthetic payer confirms member is not QMB"}
    else:
        from app.insurance import (prebooking_protection_identity, prebooking_protection_recovery,
                                   prebooking_recovery, prebooking_transaction_lookup)

        mbi = "1EG4TE5MK72"
        if clearance_source == "dated_hets":
            payload["subscriber"]["additionalInformation"] = {"mbi": mbi}
        if clearance_source == "raw_mbi":
            payload["provider"] = {"npi": PROVIDER["npi"]}
            payload["x12"] = ("ST*271*0001~HL*1**20*1~NM1*PR*2*HUMANA*****PI*UYORK~"
                              f"HL*2*1*21*1~NM1*1P*2*EXAMPLE CLINIC*****XX*{PROVIDER['npi']}~"
                              f"HL*3*2*22*0~NM1*IL*1*EXAMPLE*PAT****MI*{details['member_id']}~DMG*D8*19800101~"
                              f"REF*F6*{mbi}~EB*1**30*MA~SE*11*0001~")
        hets = response()
        hets.update(payerId="CMS", payer={"identification": "CMS"}, provider={"npi": PROVIDER["npi"]})
        hets["subscriber"]["memberId"] = mbi
        hets["plans"][0]["benefits"]["statuses"][0]["insuranceTypeCode"] = "MB"
        hets["x12"] = ("ST*271*0001~HL*1**20*1~NM1*PR*2*CMS*****PI*CMS~"
                       f"HL*2*1*21*1~NM1*1P*2*EXAMPLE CLINIC*****XX*{PROVIDER['npi']}~"
                       f"HL*3*2*22*0~NM1*IL*1*EXAMPLE*PAT****MI*{mbi}~DMG*D8*19800101~"
                       "EB*1**30*MB~SE*10*0001~")
        route = {"stediId": "CMS", "primaryPayerId": "CMS", "displayName": "Medicare"}
        registered = {}
        if clearance_source in {"chart_hets", "state"}:
            policy = {**details, "relationship": "self", "subscriber_given_name": details["given_name"],
                      "subscriber_family_name": details["family_name"], "subscriber_birth_date": details["birth_date"],
                      "source": {"_patient_id": "synthetic-chart"}}
            registered = {**policy, "service_date": "2026-12-04", "insurer_text": "Humana",
                          "other_policies": [{**policy, "insurer_text": "Medicare", "member_id": mbi}]}
        if clearance_source == "state":
            pcn = "123456789"
            registered["other_policies"] = [{**registered["other_policies"][0], "insurer_text": "Texas Medicaid - Acute", "member_id": pcn}]
            payload["subscriber"]["address"] = {"state": "TX"}
            route = {**prebooking_protection_identity.STATE_PAYER, "transactionSupport": {"eligibilityCheck": "SUPPORTED"}}
            hets["payerId"] = route["stediId"]
            hets["payer"] = {"identification": "86916"}
            hets["subscriber"]["memberId"] = pcn
            hets["x12"] = ("ST*271*0001~HL*1**20*1~NM1*PR*2*TEXAS MEDICAID*****PI*86916~"
                           f"HL*2*1*21*1~NM1*1P*2*EXAMPLE CLINIC*****XX*{PROVIDER['npi']}~"
                           f"HL*3*2*22*0~NM1*IL*1*EXAMPLE*PAT****MI*{pcn}~DMG*D8*19800101~"
                           "EB*1*IND*30*MC*QMB STATUS: NO~DTP*356*D8*20260101~DTP*357*D8*20261231~SE*12*0001~")
        with patch.object(stedi_payers, "search_payer", AsyncMock(return_value=route)), \
             patch.object(prebooking_transaction_lookup, "retained_exact", AsyncMock(return_value=[hets])), \
             patch.object(prebooking_protection_identity, "retained_identifiers", return_value=(set(), set())), \
             patch.object(prebooking_protection_identity, "manager_mbis", AsyncMock(return_value=set())), \
             patch.object(prebooking_recovery, "general_check", AsyncMock()) as submit:
            proof, _ = asyncio.run(prebooking_protection_recovery.verify(
                stedi.Client(stedi.Settings("production", "example")), "synthetic", {"stediId": "UYORK", "displayName": "Humana"},
                payload, details, registered, context, "2026-12-04", "2026-12-04", [], {}, portal=False))
        submit.assert_not_awaited()
        assert proof["status"] == "not_qmb"
        payload["_prebooking_medicare_protection"] = proof
    with patch.object(commercial_estimator, "_attach_previsit_pricing", side_effect=price), \
         patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[]):
        verified = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
            details, context, {"stediId": "UYORK", "displayName": "Humana"},
            provider, payload, "2026-12-04", selected)
    assert verified["collection"]["amount_cents"] == 4000
    assert verified["collection"]["basis"] == "office_copay"


def test_prebooking_qmb_verification_requires_admin_and_cannot_override_payer_protection():
    from app.api.routers.staff_flow.staff_prebooking_protection import bound_protection

    matched = {'status': 'matched', 'binding': 'synthetic-member-binding', 'match_version': 2}
    submitted = {'billing_protection': {'status': 'not_qmb',
        'reference': 'synthetic-payer-reference', 'notes': 'Synthetic current payer verification'}}
    with pytest.raises(HTTPException) as conflict:
        bound_protection(submitted, ['Humana Medicare Advantage PPO'], matched,
                         {'active': True, 'qmb_status': 'protected'})
    assert conflict.value.status_code == 409
    with pytest.raises(HTTPException) as wrong_date:
        bound_protection(submitted, ['Humana Medicare Advantage PPO'], matched,
                         {'active': True, 'service_date_matches': False})
    assert wrong_date.value.status_code == 422

    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        body = {**PERSON, 'reason': 'Office visit', 'visit_type': 'new',
                'selected_services': [{'code': '99204', 'units': 1}], **submitted}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url='http://test', headers={'Origin': 'http://test'}) as client:
            with patch.object(staff, 'require_staff', AsyncMock(return_value={
                    'practice_id': 'clinic-1', 'practice_name': 'Example Clinic', 'role': 'staff'})), \
                 patch.object(stedi.Client, 'check', AsyncMock()) as check:
                reply = await client.post('/api/staff/prebooking-estimate/check', json=body)
        assert reply.status_code == 403
        check.assert_not_called()
    asyncio.run(run())


def test_general_medical_reply_with_explicit_office_terms_needs_no_second_check():
    payload = response()
    benefits = payload["plans"][0]["benefits"]
    benefits["statuses"].append({"status": "ACTIVE_COVERAGE",
        "service": {"system": "STC", "value": "98"}})
    benefits["coPayment"] = [{"service": {"system": "STC", "value": "98"},
        "coverageLevel": "INDIVIDUAL", "network": {"indicator": "IN_NETWORK"},
        "amount": 40, "timePeriod": "VISIT", "messages": ["PHYSICIAN OFFICE VISIT SPECIALIST"]}]
    benefits["coInsurance"] = [{"service": {"system": "STC", "value": "98"},
        "coverageLevel": "INDIVIDUAL", "network": {"indicator": "IN_NETWORK"},
        "percent": 0, "messages": ["PHYSICIAN OFFICE VISIT SPECIALIST"]}]
    selected = prebooking.validate_services([{"code": "99204", "units": 1}], "new", "Office visit")
    provider = {**PROVIDER, "roles": ["Neurology"]}
    context = {"place_of_service": "11"}
    assert prebooking.explicit_service_benefits(payload, "98", "2026-12-04", selected, provider, context)
    assert not prebooking.explicit_service_benefits(payload, "73", "2026-12-04", selected, provider, context)
    assert not prebooking.explicit_service_benefits(payload, "98", "2026-12-04",
        [{"code": "95970", "units": 1}], provider, context)
    benefits["coPayment"][0]["messages"] = ["PHYSICIAN OFFICE VISIT PCP"]
    assert not prebooking.explicit_service_benefits(payload, "98", "2026-12-04", selected, provider, context)
    benefits["coPayment"][0]["messages"] = ["PHYSICIAN OFFICE VISIT SPECIALIST"]
    del benefits["coPayment"]
    assert not prebooking.explicit_service_benefits(payload, "98", "2026-12-04", selected, provider, context)
    benefits["statuses"][-1]["status"] = "INACTIVE_COVERAGE"
    benefits["coPayment"] = [{"service": {"system": "STC", "value": "98"},
        "coverageLevel": "INDIVIDUAL", "network": {"indicator": "IN_NETWORK"}, "amount": 40}]
    assert not prebooking.explicit_service_benefits(payload, "98", "2026-12-04", selected, provider, context)


def test_family_level_specialist_office_terms_are_selected_for_dependent():
    payload = response()
    payload["plans"][0]["name"] = "Synthetic Commercial Family Plan"
    payload["dependent"] = {"name": {"person": {"firstName": "Pat", "lastName": "Example"}},
                            "dateOfBirth": "19800101", "relationToSubscriberCode": "SPOUSE"}
    rows = payload["plans"][0]["benefits"]
    rows["statuses"].append({"status": "ACTIVE_COVERAGE",
        "service": {"system": "STC", "value": "98"}})
    office = {"service": {"system": "STC", "value": "98"},
              "coverageLevel": "FAMILY", "network": {"indicator": "IN_NETWORK"},
              "messages": ["SPECIALIST"]}
    rows["coPayment"] = [{**office, "amount": 0, "timePeriod": "VISIT"}]
    rows["coInsurance"] = [{**office, "percent": 0.1}]
    medical = {"service": {"system": "STC", "value": "30"}}
    rows["deductible"] = [{**medical, "coverageLevel": "FAMILY",
        "network": {"indicator": "IN_NETWORK"}, "timePeriod": "REMAINING", "amount": 0},
        {**medical, "coverageLevel": "INDIVIDUAL", "network": {"indicator": "IN_NETWORK"},
         "timePeriod": "REMAINING", "amount": 0}]
    rows["outOfPocket"] = [
        {**medical, "coverageLevel": "INDIVIDUAL", "network": {"indicator": "IN_AND_OUT_OF_NETWORK"},
         "timePeriod": period, "amount": 0} for period in ("CALENDAR_YEAR", "REMAINING")]
    rows["outOfPocket"] += [
        {**medical, "coverageLevel": "FAMILY", "network": {"indicator": "IN_NETWORK"},
         "timePeriod": "CALENDAR_YEAR", "amount": 6800},
        {**medical, "coverageLevel": "FAMILY", "network": {"indicator": "IN_NETWORK"},
         "timePeriod": "REMAINING", "amount": 3424.36}]
    selected = prebooking.validate_services([{"code": "99204", "units": 1}], "new", "Office visit")
    provider = {**PROVIDER, "roles": ["Neurology"]}
    context = {"place_of_service": "11"}

    benefits = commercial.normalize_stedi_271(payload, "98", True,
        procedure_code="99204", office_visit=True, service_date="2026-12-04",
        place_of_service="11", provider_specialties=provider["roles"])
    assert benefits["copay_cents"] == 0
    assert benefits["coinsurance_percent"] == "10.0"
    assert benefits["oop_remaining_cents"] is None
    assert benefits["family_oop_remaining_cents"] == 342436
    assert benefits["individual_oop_limit_not_applicable"] is True
    assert prebooking.explicit_service_benefits(payload, "98", "2026-12-04",
        selected, provider, context)
    benefits["identity"] = {"status": "matched", "binding": "synthetic-member", "match_version": 2}
    benefits["network_status"] = "in_network"
    benefits["network_source"] = "payer_participation_message"
    price = visit_estimate.price_lines(selected, [{"code": "99204", "allowed_cents": 13895,
        "basis": "aetna_fee_schedule", "source_reference": "synthetic-approved-fee"}], benefits,
        {"cost_share": "payer_returned", "place_of_service": "11",
         "provider_specialties": provider["roles"]}, payload=payload, service_date="2026-12-04")
    assert price["complete"] is True
    assert price["patient_max_cents"] == 1390
    assert price["lines"][0]["benefits"]["individual_oop_limit_not_applicable"] is True
    assert price["lines"][0]["benefits"].get("deductible_balance_scope") != "family_fallback"
    with patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[]):
        collection = staff_prebooking._prospective_collection(
            network_participation.NMCT_PRACTICE_ID, "HPQRS", benefits,
            benefits["identity"], price, selected,
            {"decision": "confirmed_participating"}, True)
    assert collection["amount_cents"] == 1390, collection

    from copy import deepcopy
    incomplete = deepcopy(payload)
    incomplete_rows = incomplete["plans"][0]["benefits"]["outOfPocket"]
    incomplete_rows[:] = [row for row in incomplete_rows if not (
        row["coverageLevel"] == "FAMILY" and row["timePeriod"] == "CALENDAR_YEAR")]
    incomplete_terms = commercial.normalize_stedi_271(incomplete, "98", True,
        procedure_code="99204", office_visit=True, service_date="2026-12-04",
        place_of_service="11", provider_specialties=provider["roles"])
    assert incomplete_terms["individual_oop_limit_not_applicable"] is False
    assert any("individual limit" in reason for reason in incomplete_terms["review_reasons"])

    member_specific = deepcopy(payload)
    member_rows = member_specific["plans"][0]["benefits"]
    member_rows["coPayment"].append({**office, "coverageLevel": "INDIVIDUAL", "amount": 20})
    member_rows["coInsurance"].append({**office, "coverageLevel": "INDIVIDUAL", "percent": 0.2})
    member_terms = commercial.normalize_stedi_271(member_specific, "98", True,
        procedure_code="99204", office_visit=True, service_date="2026-12-04",
        place_of_service="11", provider_specialties=provider["roles"])
    assert member_terms["copay_cents"] == 2000
    assert member_terms["coinsurance_percent"] == "20.0"

    broad_member = deepcopy(payload)
    broad_rows = broad_member["plans"][0]["benefits"]
    broad_rows["coPayment"].append({**office, "coverageLevel": "INDIVIDUAL",
        "network": {"indicator": "IN_AND_OUT_OF_NETWORK"}, "amount": 20})
    broad_rows["coInsurance"].append({**office, "coverageLevel": "INDIVIDUAL",
        "network": {"indicator": "IN_AND_OUT_OF_NETWORK"}, "percent": 0.2})
    broad_terms = commercial.normalize_stedi_271(broad_member, "98", True,
        procedure_code="99204", office_visit=True, service_date="2026-12-04",
        place_of_service="11", provider_specialties=provider["roles"])
    assert broad_terms["copay_cents"] == 0
    assert broad_terms["coinsurance_percent"] == "10.0"


@pytest.mark.parametrize("fee_basis,decision", [
    ("aetna_fee_schedule", "insured"), ("prior_contract_reference", "deposit"),
])
def test_aetna_fee_basis_can_complete_unsaved_office_collection(fee_basis, decision):
    from app.api.routers import commercial_estimator

    payload = response()
    payload["plans"][0]["name"] = "Synthetic Aetna Commercial"
    rows = payload["plans"][0]["benefits"]
    rows["statuses"][0]["messages"] = [
        "Our records indicate the provider ID you entered is participating in this patient's network."]
    rows["statuses"].append({"status": "ACTIVE_COVERAGE",
        "service": {"system": "STC", "value": "98"}})
    office = {"service": {"system": "STC", "value": "98"},
              "coverageLevel": "INDIVIDUAL", "network": {"indicator": "IN_NETWORK"},
              "messages": ["SPECIALIST"]}
    rows["coPayment"] = [{**office, "amount": 0, "timePeriod": "VISIT"}]
    rows["coInsurance"] = [{**office, "percent": 0.1}]
    rows["deductible"] = [{"service": {"system": "STC", "value": "30"},
        "coverageLevel": "INDIVIDUAL", "network": {"indicator": "IN_NETWORK"},
        "timePeriod": "REMAINING", "amount": 0}]
    rows["outOfPocket"] = [{"service": {"system": "STC", "value": "30"},
        "coverageLevel": "INDIVIDUAL", "network": {"indicator": "IN_NETWORK"},
        "timePeriod": "REMAINING", "amount": 3000}]
    details = {**PERSON, "reason": "New patient office visit", "visit_type": "new"}
    selected = prebooking.validate_services([{"code": "99204", "units": 1}], "new", details["reason"])
    context = {"billing_npi": PROVIDER["npi"], "rendering_npi": PROVIDER["npi"],
               "location_id": "office-1", "place_of_service": "11"}
    provider = {**PROVIDER, "roles": ["Neurology"]}

    def attach(result, practice_id, inputs, source, payer_id, benefits, **kwargs):
        result["price_range"] = visit_estimate.price_lines(result["codes"],
            [{"code": "99204", "allowed_cents": 13895, "basis": fee_basis,
              "source_reference": "synthetic-approved-fee"}], benefits,
            {"cost_share": "payer_returned", "place_of_service": "11",
             "provider_specialties": provider["roles"]},
            payload=payload, service_date="2026-12-04")

    with patch.object(commercial_estimator, "_attach_previsit_pricing", side_effect=attach), \
         patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[]):
        result = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
            details, context, {"stediId": "HPQRS", "displayName": "Aetna"},
            provider, payload, "2026-12-04", selected)
    assert result["network_status"] == "in_network"
    assert result["allowed_total_cents"] == 13895
    assert result["collection"]["amount_cents"] == 1390
    assert result["lines"][0]["rate_basis"] == fee_basis
    completed = prebooking_cash.finalize({**result, "coverage": {"status": "active_today"}},
        network_participation.NMCT_PRACTICE_ID, {"stediId": "HPQRS", "displayName": "Aetna"}, "2026-12-04", selected)
    assert completed["collection"]["decision"] == decision
    assert completed["collection"]["amount_cents"] == 1390
    assert completed["collection"]["estimated_patient_responsibility_cents"] == 1390


@pytest.mark.parametrize("authorized,expected", [(True, 3200), (False, 0)])
def test_out_of_network_fixed_copay_without_allowance(authorized, expected):
    from test_collection_guidance import scenario
    from testing.synthetic_policy import COPAY_POLICY

    case = scenario(3200)
    comparison = {"status": "matched", "binding": "synthetic", "match_version": 2}
    benefits = case["benefits"]
    benefits.update(identity=comparison, active=True, service_date_matches=True,
        network_status="out_of_network", network_source="payer_participation_message",
        deductible_remaining_cents=0, deductible_applies=False, oop_remaining_cents=15200,
        coinsurance_percent="0")
    price = case["price_range"]
    price.update(complete=False, patient_min_cents=None, patient_max_cents=None)
    line = price["lines"][0]
    line.update(allowed_cents=None, calculation=None, allowed_basis=None, rate_resolution={"status": "RATE_UNAVAILABLE"})
    line["benefits"].update(benefits, copay_cents=3200, copay_period="VISIT", copay_id="exact-oop-office",
        reported_options=[{"id": "exact-oop-office", "kind": "copay", "service_type_code": "98",
            "amount_cents": 3200, "network": "OUT_OF_NETWORK", "time_period": "VISIT"}])
    selected = [{"id": line["id"], "code": line["code"], "units": 1}]
    policy = {**COPAY_POLICY, "allow_supported_oon_advance": authorized}
    with patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[
            {"stedi_payer_id": "EXAMPLE", "rules": {"collection_policy": policy}}]):
        collection = staff_prebooking._prospective_collection(network_participation.NMCT_PRACTICE_ID,
            "EXAMPLE", benefits, comparison, price, selected, None, False)
    result = prebooking_cash.finalize({"collection": collection, "network_status": "out_of_network",
        "coverage": {"status": "active_today"}}, network_participation.NMCT_PRACTICE_ID, PAYER,
        "2026-12-17", selected)
    assert result["collection"]["amount_cents"] == expected
    assert result["collection"]["basis"] == ("office_copay" if authorized else "clinic_claim_deferral")
    assert result["collection"]["decision"] == ("partial" if authorized else "deferred")
    assert result["collection"]["estimated_patient_responsibility_cents"] is None


def test_estimate_route_reuses_explicit_office_terms_from_general_check():
    async def run():
        payload = response()
        rows = payload["plans"][0]["benefits"]
        rows["statuses"].append({"status": "ACTIVE_COVERAGE",
            "service": {"system": "STC", "value": "98"}})
        rows["coPayment"] = [{"service": {"system": "STC", "value": "98"},
            "coverageLevel": "INDIVIDUAL", "network": {"indicator": "IN_NETWORK"},
            "amount": 40, "timePeriod": "VISIT", "messages": ["PHYSICIAN OFFICE VISIT SPECIALIST"]}]
        rows["coInsurance"] = [{"service": {"system": "STC", "value": "98"},
            "coverageLevel": "INDIVIDUAL", "network": {"indicator": "IN_NETWORK"},
            "percent": 0, "messages": ["PHYSICIAN OFFICE VISIT SPECIALIST"]}]
        context = {"id": "office-1", "status": "verified", "billing_npi": PROVIDER["npi"],
                   "rendering_npi": PROVIDER["npi"], "location_id": "office-1",
                   "place_of_service": "11"}
        app = FastAPI()
        app.include_router(staff.router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://test", headers={"Origin": "http://test"}) as client:
            with patch.object(staff, "require_staff", AsyncMock(return_value={
                     "practice_id": "clinic-1", "practice_name": "Example Clinic"})), \
                 patch.object(staff_prebooking.clinic_store, "get_for_practice", return_value=PROVIDER), \
                 patch.object(staff_prebooking.commercial_store, "list_networks", return_value=[context]), \
                 patch.object(staff_prebooking, "_today", return_value="2026-12-04"), \
                 patch.object(staff_prebooking.stedi_financial, "credentials", return_value="synthetic-key"), \
                 patch.object(staff_prebooking.stedi_payers, "search_payer", AsyncMock(return_value=PAYER)), \
                 patch.object(stedi.Client, "check", AsyncMock(return_value={
                     "outcome": "complete", "payload": payload})) as check, \
                 patch.object(staff_prebooking.provider_specialty, "lookup", AsyncMock(return_value={
                     "npi": PROVIDER["npi"], "roles": ["Neurology"]})), \
                 patch.object(staff_prebooking, "_estimate_from_payer", return_value={
                     "collection": {"amount_cents": 4000}, "lines": [], "issues": []}) as estimate, \
                 patch.object(staff_prebooking.prebooking_cash, "finalize", side_effect=lambda result, *_: result), \
                 patch.dict(os.environ, {"STEDI_EXECUTION_MODE": "commercial_pilot",
                                      "STEDI_LIVE_ELIGIBILITY_ENABLED": "true"}):
                reply = await client.post("/api/staff/prebooking-estimate/check", json={
                    **PERSON, "reason": "New office visit", "visit_type": "new",
                    "network_context_id": context["id"],
                    "selected_services": [{"code": "99204", "units": 1}]})
                assert reply.status_code == 200, reply.text
                assert reply.json()["collection"]["amount_cents"] == 4000
                assert check.await_count == 1
                estimate.assert_called_once()
    asyncio.run(run())


def test_estimate_route_accepts_planned_95886_and_95911_together():
    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://test", headers={"Origin": "http://test"}) as client:
            with patch.object(staff, "require_staff", AsyncMock(return_value={
                     "practice_id": "clinic-1", "practice_name": "Example Clinic"})), \
                 patch.object(staff_prebooking.clinic_store, "get_for_practice", return_value=PROVIDER), \
                 patch.object(staff_prebooking.commercial_store, "list_networks", return_value=[]), \
                 patch.object(staff_prebooking, "_today", return_value="2026-12-04"), \
                 patch.object(staff_prebooking.stedi_financial, "credentials", return_value="synthetic-key"), \
                 patch.object(staff_prebooking.stedi_payers, "search_payer", AsyncMock(return_value=PAYER)), \
                 patch.object(stedi.Client, "check", AsyncMock(side_effect=[
                     {"outcome": "complete", "payload": response()},
                     {"outcome": "complete", "payload": response(service="73")},
                 ])) as check, \
                 patch.object(staff_prebooking.provider_specialty, "lookup", AsyncMock(return_value={})), \
                 patch.object(staff_prebooking, "_estimate_from_payer", return_value={
                     "collection": {"amount_cents": 0}, "lines": [], "issues": []}) as estimate, \
                 patch.object(staff_prebooking.prebooking_cash, "finalize", side_effect=lambda result, *_: result), \
                 patch.dict(os.environ, {"STEDI_EXECUTION_MODE": "commercial_pilot",
                                      "STEDI_LIVE_ELIGIBILITY_ENABLED": "true"}):
                planned = prebooking.plan("95886 & 95911", "new", {"groups": []})
                chosen = [candidate["code"] for group in planned["groups"]
                          for candidate in group["codes"] if candidate["selected_by_default"]]
                reply = await client.post("/api/staff/prebooking-estimate/check", json={
                    **PERSON, "reason": "95886 & 95911", "visit_type": "new",
                    "selected_services": [{"code": code, "units": 1} for code in chosen]})
                assert reply.status_code == 200, reply.text
                assert {line["code"] for line in estimate.call_args.args[-1]} == {
                    "95886", "95911"}
                assert [call.args[0]["encounter"]["services"][0]["value"]
                        for call in check.await_args_list] == ["30", "73"]
    asyncio.run(run())


def test_generic_emg_plan_checks_stedi_diagnostic_category_without_office_visit():
    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://test", headers={"Origin": "http://test"}) as client:
            with patch.object(staff, "require_staff", AsyncMock(return_value={
                     "practice_id": "clinic-1", "practice_name": "Example Clinic"})), \
                 patch.object(staff_prebooking.clinic_store, "get_for_practice", return_value=PROVIDER), \
                 patch.object(staff_prebooking.commercial_store, "list_networks", return_value=[]), \
                 patch.object(staff_prebooking, "_today", return_value="2026-12-04"), \
                 patch.object(staff_prebooking.stedi_financial, "credentials", return_value="synthetic-key"), \
                 patch.object(staff_prebooking.stedi_payers, "search_payer", AsyncMock(return_value=PAYER)), \
                 patch.object(stedi.Client, "check", AsyncMock(side_effect=[
                     {"outcome": "complete", "payload": response()},
                     {"outcome": "complete", "payload": response(service="73")},
                 ])) as check, \
                 patch.object(staff_prebooking.provider_specialty, "lookup", AsyncMock(return_value={})), \
                 patch.object(staff_prebooking, "_estimate_from_payer", return_value={
                     "collection": {"amount_cents": 7500}, "lines": [], "issues": []}) as estimate, \
                 patch.object(staff_prebooking.prebooking_cash, "finalize", side_effect=lambda result, *_: result), \
                 patch.dict(os.environ, {"STEDI_EXECUTION_MODE": "commercial_pilot",
                                      "STEDI_LIVE_ELIGIBILITY_ENABLED": "true"}):
                reply = await client.post("/api/staff/prebooking-estimate/check", json={
                    **PERSON, "reason": "EMG", "visit_type": "new",
                    "planning_source": "bedrock_provisional",
                    "selected_services": [{"code": "95907", "units": 1},
                                          {"code": "95886", "units": 1}]})
                assert reply.status_code == 200, reply.text
                assert reply.json()["planning_provisional"] is True
                assert {line["code"] for line in estimate.call_args.args[-1]} == {"95907", "95886"}
                assert [call.args[0]["encounter"]["services"][0]["value"]
                        for call in check.await_args_list] == ["30", "73"]
    asyncio.run(run())


def test_payer_suggestions_keep_stedi_ranked_medical_matches():
    def respond(request):
        assert request.url.params["query"] == "Example Health"
        assert request.headers["Authorization"] == "synthetic-key"
        payers = [
            {"stediId": "EXACT", "displayName": "Example Health", "coverageTypes": ["medical"],
             "transactionSupport": {"eligibilityCheck": "SUPPORTED"}},
            {"stediId": "CLOSE", "displayName": "Example Health East", "coverageTypes": ["medical"],
             "transactionSupport": {"eligibilityCheck": "ENROLLMENT_REQUIRED"}},
            {"stediId": "DENTAL", "displayName": "Example Dental", "coverageTypes": ["dental"],
             "transactionSupport": {"eligibilityCheck": "SUPPORTED"}},
            {"stediId": "UNSUPPORTED", "displayName": "Example Unsupported", "coverageTypes": ["medical"],
             "transactionSupport": {"eligibilityCheck": "NOT_SUPPORTED"}},
        ]
        return httpx.Response(200, json={"items": [{"payer": payer} for payer in [*payers, payers[0]]]})

    found = asyncio.run(stedi_payers.payer_suggestions(
        "Example Health", "synthetic-key", transport=httpx.MockTransport(respond)))
    assert found == [{"id": "EXACT", "name": "Example Health"},
                     {"id": "CLOSE", "name": "Example Health East"},
                     {"id": "UNSUPPORTED", "name": "Example Unsupported",
                      "eligibility_support": "NOT_SUPPORTED"}]


def test_prebooking_directory_verifies_exact_unsupported_medical_route():
    def respond(request):
        assert request.url.params["query"] in {"FKZCT", "OTHER"}
        assert request.headers["Authorization"] == "synthetic-key"
        return httpx.Response(200, json={"items": [{"payer": payer} for payer in (
            {"stediId": "FKZCT", "displayName": "Synthetic SBMA",
             "coverageTypes": ["medical"],
             "transactionSupport": {"eligibilityCheck": "NOT_SUPPORTED"}},
            {"stediId": "OTHER", "displayName": "Other",
             "coverageTypes": ["medical"],
             "transactionSupport": {"eligibilityCheck": "SUPPORTED"}})]})
    transport = httpx.MockTransport(respond)
    payer = asyncio.run(stedi_payers.unsupported_payer("FKZCT", "synthetic-key", transport=transport))
    assert payer and payer["stediId"] == "FKZCT"
    assert asyncio.run(stedi_payers.unsupported_payer("OTHER", "synthetic-key", transport=transport)) is None


def test_prebooking_unsupported_stedi_payer_holds_collection_without_270():
    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        payer = {"stediId": "FKZCT", "displayName": "Example Administrator",
                 "transactionSupport": {"eligibilityCheck": "NOT_SUPPORTED"}}
        schedule = {"id": "synthetic", "filename": "Synthetic clinic schedule",
                    "effective_from": "2026-01-01", "rows": [
                        {"code": "99204", "cash_cents": 25000, "price_kind": "per_unit"}]}
        body = {**PERSON, "payer_id": "FKZCT", "reason": "New patient office visit",
                "visit_type": "new", "payer_eligibility_support": "NOT_SUPPORTED",
                "selected_services": [{"code": "99204", "units": 1}]}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Origin": "http://test"}) as client:
            with patch.object(staff, "require_staff", AsyncMock(return_value={
                    "practice_id": network_participation.NMCT_PRACTICE_ID,
                    "practice_name": "Example Clinic"})), \
                 patch.object(staff_prebooking.clinic_store, "get_for_practice", return_value=PROVIDER), \
                 patch.object(staff_prebooking.commercial_store, "list_networks", return_value=[]), \
                 patch.object(staff_prebooking, "_today", return_value="2026-11-18"), \
                 patch.object(staff_prebooking.stedi_financial, "credentials", return_value="synthetic-key"), \
                 patch.object(staff_prebooking.stedi_payers, "search_payer", AsyncMock(return_value=None)), \
                 patch.object(staff_prebooking.stedi_payers, "unsupported_payer", AsyncMock(return_value=payer)), \
                 patch.object(prebooking_cash.practice_prices, "current", return_value=schedule), \
                 patch.object(stedi.Client, "check", AsyncMock(side_effect=AssertionError("No 270 route"))) as check, \
                 patch.dict(os.environ, {"STEDI_EXECUTION_MODE": "commercial_pilot",
                                        "STEDI_LIVE_ELIGIBILITY_ENABLED": "true"}):
                reply = await client.post("/api/staff/prebooking-estimate/check", json=body)
        assert reply.status_code == 200, reply.text
        result = reply.json()
        assert result["coverage"]["status"] == "needs_review"
        assert result["cash_reference"] is None
        assert result["collection"]["amount_cents"] == 0
        assert result["collection"]["basis"] == "eligibility_unresolved"
        assert result["check_ids"] == []
        assert result["next_steps"][0]["why"] == "payer_contact"
        assert result["payer_call"]["missing_information"] == ["payer_unsupported"]
        check.assert_not_awaited()
        PrebookingEstimateResponse.model_validate(result)
    asyncio.run(run())


def test_member_and_birth_date_only_do_not_quote_an_unidentified_person():
    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        schedule = {"id": "synthetic", "filename": "Synthetic clinic schedule",
                    "effective_from": "2026-01-01", "rows": [
                        {"code": "99204", "cash_cents": 25000, "price_kind": "per_unit"}]}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Origin": "http://test"}) as client:
            with patch.object(staff, "require_staff", AsyncMock(return_value={
                    "practice_id": network_participation.NMCT_PRACTICE_ID,
                    "practice_name": "Example Clinic"})), \
                 patch.object(staff_prebooking.clinic_store, "get_for_practice", return_value=PROVIDER), \
                 patch.object(staff_prebooking.commercial_store, "list_networks", return_value=[]), \
                 patch.object(staff_prebooking, "_today", return_value="2026-11-18"), \
                 patch.object(prebooking_cash.practice_prices, "current", return_value=schedule), \
                 patch.object(stedi.Client, "check", AsyncMock()) as check, \
                 patch.dict(os.environ, {"STEDI_EXECUTION_MODE": "off"}):
                reply = await client.post("/api/staff/prebooking-estimate/check", json={
                    "birth_date": "1980-01-01", "member_id": "MEM123",
                    "reason": "New patient evaluation", "visit_type": "new",
                    "selected_services": [{"code": "99204", "units": 1}]})
        assert reply.status_code == 200, reply.text
        assert reply.json()["collection"]["amount_cents"] == 0
        assert reply.json()["collection"]["basis"] == "eligibility_unresolved"
        assert not reply.json()["patient_given_name"]
        assert not reply.json().get("patient_question")
        check.assert_not_awaited()
    asyncio.run(run())


def test_blank_insurer_explains_why_names_and_insured_share_are_unavailable():
    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        schedule = {"id": "synthetic", "filename": "Synthetic clinic schedule",
                    "effective_from": "2026-01-01", "rows": [
                        {"code": "99204", "cash_cents": 25000, "price_kind": "per_unit"}]}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Origin": "http://test"}) as client:
            with patch.object(staff, "require_staff", AsyncMock(return_value={
                    "practice_id": network_participation.NMCT_PRACTICE_ID,
                    "practice_name": "Example Clinic"})), \
                 patch.object(staff_prebooking, "_today", return_value="2026-12-10"), \
                 patch.object(staff_prebooking.stedi_financial, "credentials", return_value="synthetic-key"), \
                 patch.object(prebooking_cash.practice_prices, "current", return_value=schedule), \
                 patch.object(stedi.Client, "check", AsyncMock()) as check, \
                 patch.dict(os.environ, {"STEDI_EXECUTION_MODE": "commercial_pilot",
                                        "STEDI_LIVE_ELIGIBILITY_ENABLED": "true"}):
                reply = await client.post("/api/staff/prebooking-estimate/check", json={
                    "birth_date": "1980-01-01", "member_id": "SYNTHETIC123",
                    "given_name": "Pat", "family_name": "Example",
                    "reason": "New patient evaluation", "visit_type": "new",
                    "selected_services": [{"code": "99204", "units": 1}]})
        assert reply.status_code == 200, reply.text
        assert reply.json()["collection"]["amount_cents"] == 0
        assert reply.json()["collection"]["basis"] == "eligibility_unresolved"
        assert reply.json()["network_status"] == "unknown"
        check.assert_not_awaited()
    asyncio.run(run())


def test_prebooking_clinic_lookup_failure_holds_collection():
    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        schedule = {"id": "synthetic", "filename": "Synthetic clinic schedule",
                    "effective_from": "2026-01-01", "rows": [
                        {"code": "99204", "cash_cents": 25000, "price_kind": "per_unit"}]}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                                     base_url="http://test", headers={"Origin": "http://test"}) as client:
            with patch.object(staff, "require_staff", AsyncMock(return_value={
                    "practice_id": network_participation.NMCT_PRACTICE_ID,
                    "practice_name": "Example Clinic"})), \
                 patch.object(staff_prebooking.clinic_store, "get_for_practice", side_effect=RuntimeError("store down")), \
                 patch.object(staff_prebooking.commercial_store, "list_networks", return_value=[]), \
                 patch.object(staff_prebooking, "_today", return_value="2026-11-18"), \
                 patch.object(prebooking_cash.practice_prices, "current", return_value=schedule), \
                 patch.dict(os.environ, {"STEDI_EXECUTION_MODE": "off"}):
                reply = await client.post("/api/staff/prebooking-estimate/check", json={
                    "birth_date": "1980-01-01", "member_id": "MEM123",
                    "given_name": "Pat", "family_name": "Example", "insurer_text": "Example Health",
                    "reason": "New patient evaluation", "visit_type": "new",
                    "selected_services": [{"code": "99204", "units": 1}]})
        assert reply.status_code == 200, reply.text
        assert reply.json()["collection"]["amount_cents"] == 0
        PrebookingEstimateResponse.model_validate(reply.json())
    asyncio.run(run())


def test_prebooking_credential_lookup_failure_holds_collection():
    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        schedule = {"id": "synthetic", "filename": "Synthetic clinic schedule",
                    "effective_from": "2026-01-01", "rows": [
                        {"code": "99204", "cash_cents": 25000, "price_kind": "per_unit"}]}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                                     base_url="http://test", headers={"Origin": "http://test"}) as client:
            with patch.object(staff, "require_staff", AsyncMock(return_value={
                    "practice_id": network_participation.NMCT_PRACTICE_ID,
                    "practice_name": "Example Clinic"})), \
                 patch.object(staff_prebooking.clinic_store, "get_for_practice", return_value=PROVIDER), \
                 patch.object(staff_prebooking.commercial_store, "list_networks", return_value=[]), \
                 patch.object(staff_prebooking, "_today", return_value="2026-11-18"), \
                 patch.object(staff_prebooking.stedi_financial, "credentials", side_effect=RuntimeError("secret down")), \
                 patch.object(prebooking_cash.practice_prices, "current", return_value=schedule), \
                 patch.dict(os.environ, {"STEDI_EXECUTION_MODE": "commercial_pilot",
                                        "STEDI_LIVE_ELIGIBILITY_ENABLED": "true"}):
                reply = await client.post("/api/staff/prebooking-estimate/check", json={
                    "birth_date": "1980-01-01", "member_id": "MEM123",
                    "given_name": "Pat", "family_name": "Example", "insurer_text": "Example Health",
                    "reason": "New patient evaluation", "visit_type": "new",
                    "selected_services": [{"code": "99204", "units": 1}]})
        assert reply.status_code == 200, reply.text
        assert reply.json()["collection"]["amount_cents"] == 0
        PrebookingEstimateResponse.model_validate(reply.json())
    asyncio.run(run())


def test_invalid_insured_amount_stays_on_hold():
    schedule = {"id": "synthetic", "filename": "Synthetic clinic schedule",
                "effective_from": "2026-01-01", "rows": [
                    {"code": "99204", "cash_cents": 25000, "price_kind": "per_unit"}]}
    with patch.object(prebooking_cash.practice_prices, "current", return_value=schedule):
        answer = prebooking_cash.finalize({
            "coverage": {"status": "active_today"}, "collection": {
                "amount_cents": -1, "basis": "anticipated_services", "reason": "bad calculator"}},
            network_participation.NMCT_PRACTICE_ID, PAYER, "2026-11-18",
            [{"id": "office", "code": "99204", "units": 1}])
    assert answer["collection"]["amount_cents"] == 0
    assert answer["collection"]["basis"] == "clinic_claim_deferral"


def test_prebooking_planner_failure_keeps_office_baseline():
    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                                     base_url="http://test", headers={"Origin": "http://test"}) as client:
            with patch.object(staff, "require_staff", AsyncMock(return_value={
                    "practice_id": network_participation.NMCT_PRACTICE_ID,
                    "practice_name": "Example Clinic"})), \
                 patch.object(prebooking_bootstrap.cpt_suggester, "suggest_preliminary_cpt_codes",
                              side_effect=RuntimeError("AI unavailable")):
                reply = await client.post("/api/staff/prebooking-estimate/plan", json={
                    "reason": "New patient evaluation", "visit_type": "new"})
        assert reply.status_code == 200, reply.text
        office = reply.json()["groups"][0]
        assert [row["code"] for row in office["codes"] if row["selected_by_default"]] == ["99204"]
    asyncio.run(run())


def test_medicare_qmb_protection_overrides_a_positive_unverified_collection():
    answer = prebooking_cash.finalize({
        "coverage": {"status": "active_today"}, "benefits": {}, "qmb_protected": True,
        "collection": {"amount_cents": 4000, "basis": "anticipated_services", "reason": "Synthetic share"}},
        network_participation.NMCT_PRACTICE_ID,
        {"stediId": "CMS", "displayName": "Original Medicare"}, "2026-11-18",
        [{"id": "office", "code": "99204", "units": 1}])
    assert answer["collection"]["amount_cents"] == 0
    assert answer["collection"]["basis"] == "qmb_protection"
    assert answer["collection"]["decision"] == "protected"


def test_prebooking_active_out_of_network_emg_defers_without_procedure_price():
    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        payer = {"stediId": "EXAMPLE", "displayName": "Example Commercial",
                 "transactionSupport": {"eligibilityCheck": "SUPPORTED"}}
        schedule = {"id": "synthetic", "filename": "Synthetic clinic schedule",
                    "effective_from": "2026-01-01", "rows": [
                        {"code": "99204", "cash_cents": 25000, "price_kind": "per_unit"}]}
        body = {**PERSON, "reason": "New patient EMG with 95911 and 95886",
                "visit_type": "new", "selected_services": [
                    {"code": "99204", "units": 1}, {"code": "95911", "units": 1},
                    {"code": "95886", "units": 1}]}
        unresolved = {"network_status": "out_of_network", "network_evidence": None,
                      "plan_name": "Example PPO", "plan_type": "PPO", "benefits": None,
                      "lines": [], "allowed_total_cents": None, "plan_total_cents": None,
                      "patient_min_cents": None, "patient_max_cents": None,
                      "collection": {"amount_cents": None, "basis": "needs_review",
                                     "reason": "No out-of-network allowance.", "components": None},
                      "estimate_status": "needs_review", "issues": ["No out-of-network allowance."]}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Origin": "http://test"}) as client:
            with patch.object(staff, "require_staff", AsyncMock(return_value={
                    "practice_id": network_participation.NMCT_PRACTICE_ID,
                    "practice_name": "Example Clinic"})), \
                 patch.object(staff_prebooking.clinic_store, "get_for_practice", return_value=PROVIDER), \
                 patch.object(staff_prebooking.commercial_store, "list_networks", return_value=[]), \
                 patch.object(staff_prebooking, "_today", return_value="2026-11-18"), \
                 patch.object(staff_prebooking.stedi_financial, "credentials", return_value="synthetic-key"), \
                 patch.object(staff_prebooking.stedi_payers, "search_payer", AsyncMock(return_value=payer)), \
                 patch.object(staff_prebooking, "_estimate_from_payer", return_value=unresolved), \
                 patch.object(prebooking_cash.practice_prices, "current", return_value=schedule), \
                 patch.object(stedi.Client, "check", AsyncMock(side_effect=[
                     {"outcome": "complete", "payload": response(service=service)}
                     for service in ("30", "98", "73")])), \
                 patch.dict(os.environ, {"STEDI_EXECUTION_MODE": "commercial_pilot",
                                        "STEDI_LIVE_ELIGIBILITY_ENABLED": "true"}):
                reply = await client.post("/api/staff/prebooking-estimate/check", json=body)
        assert reply.status_code == 200, reply.text
        result = reply.json()
        assert result["coverage"]["status"] == "active_today", result["coverage"]
        assert result["collection"]["amount_cents"] == 0
        assert result["collection"]["basis"] == "clinic_claim_deferral"
        assert result.get("cash_reference") is None
        assert result.get("deposit_lines", []) == []
        assert result["payer_call"] is None
        assert result["patient_max_cents"] is None
        PrebookingEstimateResponse.model_validate(result)
    asyncio.run(run())


def response(status="ACTIVE_COVERAGE", service="30"):
    return {"id": "ec_synthetic-123", "subscriber": {"memberId": "MEM123",
            "name": {"person": {"firstName": "Pat", "lastName": "Example"}}, "dateOfBirth": "1980-01-01"},
            "plans": [{"benefits": {"statuses": [{"status": status,
                "service": {"system": "STC", "value": service}}]}}]}


def test_aetna_esa_in_person_specialist_copay_ignores_teladoc_office_row():
    """A POS 11 virtual copay cannot conflict with the in-person specialist visit."""
    payload = response(service="30")
    payload["payerId"] = "60054"
    payload["plans"][0]["name"] = "Medicare (C04) ESA PPO"
    benefits = payload["plans"][0]["benefits"]
    benefits["statuses"].append({"status": "ACTIVE_COVERAGE",
                                 "service": {"system": "STC", "value": "98"}})
    office = {"service": {"system": "STC", "value": "98"},
              "coverageLevel": "INDIVIDUAL",
              "network": {"indicator": "IN_AND_OUT_OF_NETWORK"},
              "placesOfService": [{"code": "11"}]}
    specialist = ["Minute Clinic Visit", "GYN Visit", "Specialist Visit or Evaluation",
                  "Primary Care Visit or Evaluation"]
    benefits["coPayment"] = [
        {**office, "amount": "0", "messages": ["Teladoc Telemedicine Visit"]},
        {**office, "amount": "5", "messages": specialist},
    ]
    benefits["coInsurance"] = [{**office, "percent": "0", "messages": specialist}]
    medical = {"service": {"system": "STC", "value": "30"},
               "coverageLevel": "INDIVIDUAL",
               "network": {"indicator": "IN_AND_OUT_OF_NETWORK"}}
    benefits["deductible"] = [{**medical, "amount": "0", "timePeriod": "CALENDAR_YEAR"},
                               {**medical, "amount": "0", "timePeriod": "REMAINING"}]
    benefits["outOfPocket"] = [{**medical, "amount": "2279.23", "timePeriod": "REMAINING"}]
    terms = commercial.normalize_stedi_271(payload, "98", True,
        service_date="2026-12-16", procedure_code="99204", office_visit=True,
        place_of_service="11", provider_specialties=["Neurology"])
    selected = prebooking.validate_services([{"code": "99204", "units": 1}], "new", "Office visit")
    price = visit_estimate.price_lines(selected,
        [{"code": "99204", "allowed_cents": 18049, "source": "Synthetic clinic fee"}],
        terms, {"cost_share": "payer_returned", "place_of_service": "11"},
        payload=payload, service_date="2026-12-16")
    assert terms["copay_cents"] == 500
    assert price["lines"][0]["calculation"]["patient_cents"] == 500
    assert price["complete"] is True

    from app.api.routers import commercial_estimator

    def attach(result, _practice_id, _inputs, _source, _payer_id, payer_benefits, **_kwargs):
        payer_benefits.update(network_status="in_network", network_source="clinic_library_contract")
        result["network_evidence"] = {"decision": "confirmed_participating",
                                      "source": "clinic_library_contract"}
        result["price_range"] = visit_estimate.price_lines(selected,
            [{"code": "99204", "allowed_cents": 18049, "source": "Synthetic clinic fee"}],
            payer_benefits, {"cost_share": "payer_returned", "place_of_service": "11",
                             "provider_specialties": ["Neurology"]},
            payload=payload, service_date="2026-12-16")

    payer = {"stediId": "60054", "displayName": "Aetna"}
    context = {"billing_npi": PROVIDER["npi"], "rendering_npi": PROVIDER["npi"],
               "location_id": "synthetic-office", "place_of_service": "11"}
    with patch.object(commercial_estimator, "_attach_previsit_pricing", side_effect=attach), \
         patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[]):
        quote = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
            {**PERSON, "reason": "Office visit", "visit_type": "new"}, context,
            payer, {**PROVIDER, "roles": ["Neurology"]}, payload, "2026-12-16", selected)
    assert quote["patient_max_cents"] == 500
    assert quote["collection"]["amount_cents"] is None
    finalized = prebooking_cash.finalize(quote, network_participation.NMCT_PRACTICE_ID,
        payer, "2026-12-16", selected)
    assert finalized["patient_max_cents"] == 500
    assert finalized["collection"]["amount_cents"] == 0
    assert finalized["collection"]["decision"] == "deferred"
    assert "Stedi did not report this Medicare Advantage member's QMB status" in finalized["collection"]["reason"]

    benefits["coPayment"] = benefits["coPayment"][:1]
    virtual_only = commercial.normalize_stedi_271(payload, "98", True,
        service_date="2026-12-16", procedure_code="99204", office_visit=True,
        place_of_service="11", provider_specialties=["Neurology"])
    assert virtual_only["copay_cents"] is None


def test_prebooking_office_status_ignores_separate_virtual_care_exclusion():
    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        medical = response(service="30")
        office = response(service="98")
        office["payerId"] = "60054"
        office["plans"][0]["benefits"]["nonCovered"] = [{
            "service": {"system": "STC", "value": "98"},
            "messages": ["Teladoc Virtual Primary Care General Medicine/EXCLUSION"]}]
        estimate = {"network_status": "in_network", "network_evidence": None,
                    "plan_name": "Example POS", "plan_type": "POS", "benefits": {},
                    "lines": [], "allowed_total_cents": None, "plan_total_cents": None,
                    "patient_min_cents": None, "patient_max_cents": None,
                    "collection": {"amount_cents": 5000, "basis": "office_copay",
                                   "reason": "Synthetic sourced office copay", "components": None},
                    "estimate_status": "needs_review", "issues": []}
        payer = {"stediId": "60054", "displayName": "Example Commercial",
                 "transactionSupport": {"eligibilityCheck": "SUPPORTED"}}
        with patch.object(staff, "require_staff", AsyncMock(return_value={
                 "practice_id": network_participation.NMCT_PRACTICE_ID,
                 "practice_name": "Example Clinic", "role": "staff"})), \
             patch.object(staff_prebooking, "_configuration", return_value=(PROVIDER, [])), \
             patch.object(staff_prebooking, "_today", return_value="2026-12-15"), \
             patch.object(staff_prebooking.stedi_financial, "credentials", return_value="synthetic-key"), \
             patch.object(staff_prebooking.prebooking_payer_selection, "resolve", AsyncMock(return_value=payer)), \
             patch.object(staff_prebooking.provider_specialty, "lookup", AsyncMock(return_value={
                 "npi": PROVIDER["npi"], "roles": ["Neurology"]})), \
             patch.object(staff_prebooking, "_estimate_from_payer", return_value=estimate) as estimator, \
             patch.object(stedi.Client, "check", AsyncMock(side_effect=[
                 {"outcome": "complete", "payload": medical},
                 {"outcome": "complete", "payload": office}])) as check, \
             patch.dict(os.environ, {"STEDI_EXECUTION_MODE": "commercial_pilot",
                                  "STEDI_LIVE_ELIGIBILITY_ENABLED": "true"}):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://test", headers={"Origin": "http://test"}) as client:
                reply = await client.post("/api/staff/prebooking-estimate/check", json={
                    "payer_id": "60054", "birth_date": "1980-01-01", "member_id": "MEM123",
                    "reason": "New patient evaluation", "visit_type": "new",
                    "selected_services": [{"code": "99204", "units": 1}]})
        assert reply.status_code == 200, reply.text
        result = reply.json()
        assert check.await_count == 2
        enriched = estimator.call_args.args[5]["_service_payloads"]["98"]
        assert {key: enriched[key] for key in office} == office
        assert enriched["provider"]["npi"] == PROVIDER["npi"]
        assert enriched["_prebooking_provider_binding"] == "original_request"
        assert result["issues"] == []
        assert result["collection"]["amount_cents"] == 5000
    asyncio.run(run())


def test_aetna_open_access_office_copay_without_contract_rate_or_collection_policy():
    raw = response()
    raw.update(payerId="60054", provider={"npi": PROVIDER["npi"]})
    raw["plans"][0]["name"] = "Open Access MC"
    rows = raw["plans"][0]["benefits"]
    rows["statuses"].append({"status": "ACTIVE_COVERAGE",
                             "service": {"system": "STC", "value": "98"}})
    office = {"service": {"system": "STC", "value": "98"},
              "coverageLevel": "FAMILY", "network": {"indicator": "IN_NETWORK"},
              "placesOfService": [{"code": "11"}],
              "messages": ["All Other In-Network Providers",
                           "Specialist Visit or Evaluation,COPAY INCLUDED IN OOP"]}
    rows["coPayment"] = [{**office, "amount": "5"},
                          {**office, "amount": "0", "placesOfService": [{"code": "02"}],
                           "messages": ["Virtual specialist visit"]},
                          {**office, "amount": "25",
                           "messages": ["Primary Care Visit or Evaluation"]}]
    rows["coInsurance"] = [{**office, "percent": "0"}]
    rows["deductible"] = [{"service": {"system": "STC", "value": "30"},
                           "coverageLevel": "INDIVIDUAL", "network": {"indicator": "IN_NETWORK"},
                           "amount": "0", "timePeriod": "REMAINING"}]
    rows["outOfPocket"] = [{"service": {"system": "STC", "value": "30"},
                            "coverageLevel": "INDIVIDUAL", "network": {"indicator": "IN_NETWORK"},
                            "amount": "3700", "timePeriod": "REMAINING"}]
    rows["nonCovered"] = [{"service": {"system": "STC", "value": "98"},
                           "messages": ["Teladoc Virtual Primary Care General Medicine/EXCLUSION"]}]
    rows["limitations"] = [{"service": {"system": "STC", "value": "30"},
                            "messages": ["Our records indicate the provider ID you entered is participating in this patient's network."]}]
    comparison = {"status": "matched", "binding": "synthetic-binding", "match_version": 2}
    selected = prebooking.validate_services([{"code": "99204", "units": 1}],
                                            "new", "New patient evaluation")
    rules = {"cost_share": "payer_returned", "place_of_service": "11",
             "provider_npi": PROVIDER["npi"], "provider_specialties": ["Neurology"]}

    def quote(payload):
        benefits = commercial.normalize_stedi_271(payload, "30", False,
            service_date="2026-12-15", place_of_service="11", provider_npi=PROVIDER["npi"])
        benefits["identity"] = comparison
        price = visit_estimate.price_lines(selected, [], benefits, rules,
            payload=payload, service_date="2026-12-15")
        with patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[]):
            return staff_prebooking._prospective_collection(
                network_participation.NMCT_PRACTICE_ID, "60054", benefits, comparison,
                price, selected, None, False, payer_name="Aetna")

    amount = quote(raw)
    assert amount["amount_cents"] == 500
    assert amount["basis"] == "office_copay"

    from copy import deepcopy
    no_provider_proof = deepcopy(raw)
    no_provider_proof["plans"][0]["benefits"]["limitations"] = []
    assert quote(no_provider_proof)["amount_cents"] is None
    other_product = deepcopy(raw)
    other_product["plans"][0]["name"] = "Different POS"
    assert quote(other_product)["amount_cents"] is None


def test_request_uses_only_five_fields_and_omits_missing_member_id():
    own = prebooking.request_body(PERSON, PAYER, PROVIDER)
    assert own["encounter"] == {"services": [{"system": "STC", "value": "30"}]}
    assert own["provider"]["npi"] == PROVIDER["npi"]
    assert own["subscriber"]["memberId"] == "MEM123"
    assert "memberId" not in prebooking.request_body({**PERSON, "member_id": ""}, PAYER, PROVIDER)["subscriber"]
    assert "dependent" not in own


def test_member_id_and_birth_date_can_fill_one_payer_returned_name():
    details = {**PERSON, "given_name": "", "family_name": ""}
    body = prebooking.request_body(details, PAYER, PROVIDER)
    assert body["subscriber"] == {"dateOfBirth": details["birth_date"], "memberId": "MEM123"}
    found = prebooking.fill_payer_name(response(), details)
    assert (found["given_name"], found["family_name"]) == ("Pat", "Example")
    assert prebooking.evaluate(response(), found, "2026-10-27")["status"] == "active_today"
    assert prebooking.fill_payer_name({**response(), "subscriber": {
        **response()["subscriber"], "memberId": "OTHER"}}, details) is details
    assert prebooking.fill_payer_name({**response(), "subscriber": {
        **response()["subscriber"], "dateOfBirth": "1981-01-01"}}, details) is details
    ambiguous = {**response(), "dependent": {"name": {"person": {
        "firstName": "Another", "lastName": "Example"}}, "dateOfBirth": "1980-01-01"}}
    assert prebooking.fill_payer_name(ambiguous, details) is details
    rejected = {**response(), "errors": [{"code": "73"}]}
    assert prebooking.fill_payer_name(rejected, details) is details

    request = {**details, "reason": "Office consultation", "visit_type": "new",
               "selected_services": [{"code": "99204", "units": 1}]}
    assert PrebookingEstimateRequest.model_validate(request).given_name == ""
    try:
        PrebookingEstimateRequest.model_validate({**request, "given_name": "Pat"})
    except ValueError:
        pass
    else:
        raise AssertionError("A partial patient name must not be submitted")


def test_member_only_prebooking_recovers_dependent_for_service_inquiry(monkeypatch):
    async def run():
        def payer_response(service):
            answer = response(service=service)
            answer["subscriber"].update(dateOfBirth="1950-01-01",
                name={"person": {"firstName": "Sam", "lastName": "Example"}})
            answer["dependent"] = {"name": {"person": {"firstName": "Pat", "lastName": "Example"}},
                                   "dateOfBirth": "1980-01-01", "relationToSubscriber": "Child"}
            return {"outcome": "complete", "payload": answer}

        app = FastAPI()
        app.include_router(staff.router)
        inquiry = AsyncMock(side_effect=[payer_response("30"), payer_response("98")])
        monkeypatch.setattr(staff, "require_staff", AsyncMock(return_value={
            "practice_id": "clinic", "practice_name": "Example Clinic"}))
        monkeypatch.setattr(staff_prebooking, "_today", lambda: "2026-10-27")
        monkeypatch.setattr(staff_prebooking, "_configuration", lambda *_: (PROVIDER, []))
        monkeypatch.setattr(staff_prebooking.prebooking_ecw, "policy", AsyncMock(return_value=None))
        monkeypatch.setattr(staff_prebooking.stedi_financial, "credentials", lambda _: "synthetic-key")
        monkeypatch.setattr(staff_prebooking.prebooking_payer_selection, "resolve", AsyncMock(return_value=PAYER))
        monkeypatch.setattr(staff_prebooking.provider_specialty, "lookup", AsyncMock(return_value={}))
        monkeypatch.setattr(staff_prebooking.prebooking_recovery, "benefits_administrator", AsyncMock(return_value=None))
        monkeypatch.setattr(stedi.Client, "check", inquiry)
        monkeypatch.setenv("STEDI_EXECUTION_MODE", "commercial_pilot")
        monkeypatch.setenv("STEDI_LIVE_ELIGIBILITY_ENABLED", "true")
        monkeypatch.setattr(prebooking_cash.practice_prices, "current", lambda *_: None)
        monkeypatch.setattr(staff_prebooking, "_estimate_from_payer", lambda *_: {
            "collection": {"amount_cents": 500, "basis": "office_copay"}, "issues": [], "lines": []})

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Origin": "http://test"}) as client:
            reply = await client.post("/api/staff/prebooking-estimate/check", json={
                "payer_id": "EXAMPLE", "member_id": "MEM123", "birth_date": "1980-01-01",
                "reason": "Office consultation", "selected_services": [{"code": "99204", "units": 1}],
            })
        assert reply.status_code == 200, reply.text
        result = reply.json()
        assert result["checked_on"] == "2026-10-27"
        assert result["patient_given_name"] == "Pat" and result["patient_registration"]["relationship"] == "Child"
        assert result["collection"]["amount_cents"] == 500 and not result.get("patient_question")
        first, scoped = [call.args[0] for call in inquiry.await_args_list]
        assert first["subscriber"] == {"dateOfBirth": "1980-01-01", "memberId": "MEM123"}
        assert "dependent" not in first and "dates" not in first["encounter"]
        assert scoped["subscriber"]["name"]["person"]["firstName"] == "Sam"
        assert scoped["dependent"]["name"]["person"]["firstName"] == "Pat"
        assert "dates" not in scoped["encounter"]

    asyncio.run(run())


def test_registration_details_require_bound_payer_identity_and_do_not_invent_email():
    details = prebooking.fill_payer_name(response(), {**PERSON, "given_name": "", "family_name": ""})
    payload = response()
    payload["subscriber"].update({"gender": "FEMALE", "address": {"addressLine1": "100 Example Ave"},
                                  "contacts": [{"emailAddresses": ["pat@example.invalid"]}]})
    assert prebooking.registration_details(payload, details) == {
        "member_id": "MEM123", "gender": "FEMALE", "relationship": "Self",
        "email": "pat@example.invalid"}
    assert prebooking.patient_address(payload, details)["line1"] == "100 Example Ave"
    assert prebooking.registration_details(payload, {**details, "birth_date": "1981-01-01"}) is None
    assert prebooking.registration_details({**payload, "subscriber": {
        **payload["subscriber"], "memberId": "OTHER"}}, details) is None
    payload["subscriber"].pop("contacts")
    assert prebooking.registration_details(payload, details)["email"] is None


@pytest.mark.parametrize("reason,visit_type,expected", [
    ("", "new", "99204"), ("new patient", "new", "99204"),
    ("", "established", "99213"), ("returning patient", "established", "99213"),
])
def test_prebooking_nmct_explicit_visit_type_supplies_an_office_baseline(reason, visit_type, expected):
    request = PrebookingEstimateRequest.model_validate({**PERSON, "visit_type": visit_type})
    assert request.reason == ""
    with patch.object(prebooking_bootstrap.cpt_suggester, "suggest_preliminary_cpt_codes") as suggest, \
         patch('app.insurance.prebooking_emg_plan._missing_reason_question') as clarify:
        plan = prebooking_bootstrap.plan(reason, visit_type, network_participation.NMCT_PRACTICE_ID)
    assert [code["code"] for group in plan["groups"] for code in group["codes"]
            if code["selected_by_default"]] == [expected]
    assert plan["planning"]["source"] == "office_baseline"
    assert not plan["planning"]["question"]
    suggest.assert_not_called()
    clarify.assert_not_called()


def test_prebooking_blank_reason_with_unknown_visit_type_asks_for_service():
    with patch('app.insurance.prebooking_emg_plan._missing_reason_question',
               return_value='What service is planned for this visit?'):
        plan = prebooking_bootstrap.plan("", "unknown", network_participation.NMCT_PRACTICE_ID)
    assert plan["planning"]["kind"] == "unknown"
    assert plan["planning"]["question"] == "What service is planned for this visit?"


def test_estimate_request_uses_rendering_npi_without_an_organization_name():
    body = prebooking.request_body(PERSON, PAYER, {"npi": "1720615453"})
    assert body["provider"] == {"npi": "1720615453"}


def test_generic_blue_product_uses_signed_scoped_contract_plan_for_prebooking():
    from app.insurance.group_contract_support import prebooking_pricing_source, pricing_agreement_matches

    source = {"prebooking": True, "plan": "PREFERRED PROVIDER OPTION MEDICAL",
              "payer_plan_names": ["PREFERRED PROVIDER OPTION MEDICAL"], "payer_plan_bound": True}
    evidence = {"decision": "in_network_contract_supported", "document_id": "synthetic-contract",
                "product": "PREFERRED PROVIDER OPTION MEDICAL", "contract_plan_matcher": "CI"}
    assert prebooking_pricing_source(source, evidence)["plan"] == "CI"
    assert prebooking_pricing_source(source, evidence)["payer_plan_names"] == []
    assert prebooking_pricing_source({**source, "prebooking": False}, evidence)["plan"] == source["plan"]
    assert prebooking_pricing_source({**source, "plan": "Specific PPO",
        "payer_plan_names": ["Specific PPO"]}, evidence)["plan"] == "Specific PPO"
    assert prebooking_pricing_source(source, {**evidence, "document_id": None})["plan"] == source["plan"]
    network = {"network_name": "Blue Choice PPO", "plan_matcher": "CI",
               "billing_npi": "1234567893", "rendering_npi": "1720615453",
               "tin": "123456789", "location_id": "office-1", "place_of_service": "11"}
    scoped = {**evidence, "document_sha256": "synthetic-hash", "network_name": network["network_name"],
              "billing_npi": network["billing_npi"], "rendering_npi": network["rendering_npi"],
              "tin": network["tin"], "location_id": network["location_id"],
              "place_of_service": network["place_of_service"], "service_date": "2026-10-27"}
    inputs = {"service_date": "2026-10-27", "rendering_provider": {"npi": network["rendering_npi"]}}
    assert pricing_agreement_matches(scoped, network, inputs)
    assert not pricing_agreement_matches({**scoped, "document_sha256": None}, network, inputs)
    assert not pricing_agreement_matches(scoped, {**network, "location_id": "other-office"}, inputs)
    assert not pricing_agreement_matches(scoped, network, {**inputs, "service_date": "2026-10-28"})


def test_signed_prebooking_agreement_unlocks_exact_rate_lookup_without_profile_document_link():
    from app.api.routers import commercial_estimator as api
    from app.insurance.group_contract_support import prebooking_pricing_source

    network = {"network_name": "Blue Choice PPO", "plan_matcher": "CI",
               "billing_npi": "1234567893", "rendering_npi": "1720615453",
               "tin": "123456789", "location_id": "office-1", "place_of_service": "11"}
    evidence = {"decision": "in_network_contract_supported", "document_id": "synthetic-contract",
                "document_sha256": "synthetic-hash", "product": "PREFERRED PROVIDER OPTION MEDICAL",
                "contract_plan_matcher": "CI", "service_date": "2026-10-27",
                **{key: network[key] for key in ("network_name", "billing_npi", "rendering_npi",
                                               "tin", "location_id", "place_of_service")}}
    source = prebooking_pricing_source({"prebooking": True, "plan": evidence["product"],
        "payer_plan_names": [evidence["product"]], "payer_plan_bound": True,
        "rendering_provider": {"npi": network["rendering_npi"]}}, evidence)
    inputs = {"service_date": "2026-10-27", "place_of_service": "11", "reason": "Office visit",
              "rendering_provider": {"npi": network["rendering_npi"]}}
    lines = [{"id": "prospective:99213", "code": "99213", "units": 1, "source": "Prospective planning scenario"}]
    benefits = {"network_status": "in_network", "active": True}
    with patch.object(api, "_previsit_practice_path", return_value=({}, network, {"rules": {}})), \
         patch.object(api, "_network_contract_evidence", return_value={}), \
         patch.object(api.commercial_store, "matching_rates", return_value=[{"code": "99213", "allowed_cents": 7615}]) as rates, \
         patch.object(api.visit_estimate, "price_lines", return_value={"lines": []}):
        _, issues = api._previsit_range("clinic", inputs, source, "blue-route", lines, benefits,
                                       review={"selected_ids": [lines[0]["id"]]})
        assert issues == []
        rates.assert_called_once()
        _, issues = api._previsit_range("clinic", inputs, {**source, "_prebooking_contract_evidence": None},
                                       "blue-route", lines, benefits, review={"selected_ids": [lines[0]["id"]]})
        assert "no contract linked" in issues[0]


def test_only_matching_current_medical_coverage_is_active():
    assert prebooking.evaluate(response(), PERSON, "2026-10-27")["status"] == "active_today"
    assert prebooking.evaluate(response("INACTIVE"), PERSON, "2026-10-27")["status"] == "inactive_today"
    assert prebooking.evaluate(response(service="35"), PERSON, "2026-10-27")["status"] == "needs_review"
    without_id = {**PERSON, "member_id": ""}
    assert prebooking.evaluate(response(), without_id, "2026-10-27")["status"] == "active_today"
    no_returned_id = response()
    no_returned_id["subscriber"].pop("memberId")
    assert prebooking.evaluate(no_returned_id, without_id, "2026-10-27")["status"] == "needs_review"
    wrong = response()
    wrong["subscriber"]["dateOfBirth"] = "1981-01-01"
    assert prebooking.evaluate(wrong, PERSON, "2026-10-27")["status"] == "needs_review"
    expired = response()
    expired["subscriber"]["dates"] = {"plan": {"end": "2026-10-26"}}
    assert prebooking.evaluate(expired, PERSON, "2026-10-27")["status"] == "inactive_today"
    future_benefit = response()
    future_benefit["plans"][0]["benefits"]["statuses"][0]["dates"] = {"benefit": {"start": "2026-11-01"}}
    assert prebooking.evaluate(future_benefit, PERSON, "2026-10-27")["status"] == "needs_review"
    rejected = response()
    rejected["errors"] = [{"code": "72"}]
    assert prebooking.evaluate(rejected, PERSON, "2026-10-27")["status"] == "payer_rejected"
    birth_rejected = {"errors": [{"code": "71"}]}
    birth_result = prebooking.evaluate(birth_rejected, PERSON, "2026-10-27")
    assert birth_result["status"] == "payer_rejected"
    assert "patient’s birth date and member ID" in birth_result["message"]
    assert "temporarily unavailable" in prebooking.evaluate(
        {"errors": [{"code": "42"}]}, PERSON, "2026-10-27")["message"]
    assert "authorization or access restriction" in prebooking.evaluate(
        {"errors": [{"code": "41"}]}, PERSON, "2026-10-27")["message"]
    dependent = response()
    dependent["dependent"] = {"name": {"person": {"firstName": "Pat", "lastName": "Example"}},
                              "dateOfBirth": "1980-01-01"}
    assert prebooking.evaluate(dependent, PERSON, "2026-10-27")["status"] == "active_today"
    dependent["dependent"]["dateOfBirth"] = "2011-01-01"
    assert prebooking.evaluate(dependent, PERSON, "2026-10-27")["status"] == "needs_review"


def test_staff_route_checks_without_creating_a_patient_or_case():
    async def search(name, ids, key, *, candidates=None):
        return PAYER if ids == ["EXAMPLE"] else None

    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Origin": "http://test"}) as client:
            with patch.object(staff, "require_staff", AsyncMock(side_effect=HTTPException(401, "Sign in"))):
                assert (await client.post("/api/staff/prebooking-eligibility/check", json=PERSON)).status_code == 401
            with patch.object(staff, "require_staff", AsyncMock(return_value={"practice_id": "clinic-1", "practice_name": "Example Clinic"})), \
                 patch.object(staff_prebooking.clinic_store, "get_for_practice", return_value=PROVIDER), \
                 patch.object(staff_prebooking, "_today", return_value="2026-10-27"), \
                 patch.object(staff_prebooking.stedi_financial, "credentials", return_value="synthetic-key"), \
                 patch.object(staff_prebooking.stedi_payers, "payer_suggestions", AsyncMock(return_value=[{"id": "EXAMPLE", "name": "Example Health"}])), \
                 patch.object(staff_prebooking.stedi_payers, "search_payer", side_effect=search), \
                 patch.object(stedi.Client, "check", AsyncMock(return_value={"outcome": "complete", "payload": response()})) as check, \
                 patch.object(staff.staff_store, "create_intake") as create_intake, \
                 patch.dict(os.environ, {"STEDI_EXECUTION_MODE": "commercial_pilot", "STEDI_LIVE_ELIGIBILITY_ENABLED": "true"}):
                options = await client.get("/api/staff/prebooking-eligibility/options?query=Example")
                assert options.status_code == 200
                assert options.json()["payers"] == [{"id": "EXAMPLE", "name": "Example Health"}]
                result = await client.post("/api/staff/prebooking-eligibility/check", json={**PERSON, "member_id": ""})
                assert result.status_code == 200
                assert result.json()["status"] == "active_today"
                assert result.headers["cache-control"] == "no-store"
                assert "member_id" not in result.json()
                assert "memberId" not in check.await_args.args[0]["subscriber"]
                create_intake.assert_not_called()
                invalid = await client.post("/api/staff/prebooking-eligibility/check", json={**PERSON, "payer_id": "OTHER"})
                assert invalid.status_code == 422
                assert check.await_count == 1
    asyncio.run(run())


def test_prospective_plan_selects_only_office_baseline_and_never_prices_ai_ideas():
    suggestions = {"groups": [{"label": "Possible testing", "selection_mode": "multiple",
        "codes": [{"code": "95909", "reason": "Nerve studies may be considered."},
                  {"code": "invalid", "reason": "Bad code"}]}], "notes": []}
    plan = prebooking.plan("Hand numbness; testing may be considered", "established", suggestions)
    office = plan["groups"][0]["codes"]
    assert {row["code"] for row in office} == {"99212", "99213", "99214", "99215"}
    assert [row["code"] for row in office if row["selected_by_default"]] == ["99213"]
    assert plan["groups"][1]["codes"] == []
    assert "Confirm the exact planned service" in plan["groups"][1]["description"]
    assert prebooking.validate_services([{"code": "95909", "units": 1}], "established", "Hand numbness")[0]["confirmed"]
    try:
        prebooking.validate_services([{"code": "95909", "units": 1}, {"code": "95908", "units": 1}],
                                     "established", "Hand numbness")
    except ValueError:
        pass
    else:
        assert False, "Alternative nerve study levels must be rejected"


def test_prebooking_headache_reason_produces_a_usable_office_visit_baseline():
    plan = prebooking.plan("headache", "new", {"groups": [], "notes": ["No separate test is established."]})
    assert len(plan["groups"]) == 1
    assert [row["code"] for row in plan["groups"][0]["codes"]] == ["99202", "99203", "99204", "99205"]
    assert [row["code"] for row in plan["groups"][0]["codes"] if row["selected_by_default"]] == ["99204"]
    assert "No separate test" in plan["notes"][0]


def test_retired_99201_biopsy_suggestion_cannot_inflate_new_patient_deposit():
    suggestions = {"groups": [{"label": "Possible biopsy", "codes": [
        {"code": "99201", "description": "Biopsy procedure"},
        {"code": "11104", "description": "Punch biopsy"}]}]}
    plan = prebooking.plan("New patient evaluation and planned biopsy", "new", suggestions)
    offered = [row["code"] for group in plan["groups"] for row in group["codes"]]
    assert "99204" in offered and "11104" in offered
    assert "99201" not in offered
    try:
        prebooking.validate_services([{"code": "99204", "units": 1},
                                      {"code": "99201", "units": 1}],
                                     "new", "New patient evaluation and planned biopsy")
    except ValueError as exc:
        assert "99201" in str(exc) and "deleted" in str(exc)
    else:
        assert False, "A retired office CPT cannot become a refundable deposit line"


def test_explicit_emg_codes_remain_selectable_when_ai_omits_nerve_conduction():
    assert cpt_rules.documented_ncs_code("CPT 95911 with needle EMG") == "95911"
    plan = prebooking.plan("EMG planned; CPT codes: 95911 and 95886", "new", {
        "groups": [{"label": "Needle EMG", "codes": [{"code": "95886"}]}], "notes": []})
    optional = [row["code"] for group in plan["groups"] for row in group["codes"]]
    assert "95911" in optional and "95886" in optional
    assert {row["code"] for group in plan["groups"] for row in group["codes"]
            if row["selected_by_default"]} == {"95911", "95886"}
    without_ai = prebooking.plan("EMG planned; CPT codes: 95911 and 95886", "new", {"groups": []})
    assert {row["code"] for group in without_ai["groups"] for row in group["codes"]
            if row["selected_by_default"]} == {"95911", "95886"}
    assert prebooking.validate_services([{"code": "99204", "units": 1},
                                         {"code": "95911", "units": 1},
                                         {"code": "95886", "units": 1}],
                                        "new", "EMG planned; CPT codes: 95911 and 95886")
    prior = prebooking.plan("History of prior CPT codes: 95911 and 95886; possible repeat EMG",
                            "new", {"groups": [], "notes": []})
    assert "95911" not in [row["code"] for group in prior["groups"] for row in group["codes"]]


def test_plain_planned_emg_codes_start_together_without_ai_nerve_suggestion():
    plan = prebooking.plan("95886 & 95911", "new", {
        "groups": [{"label": "Needle EMG", "codes": [{"code": "95886"}]}]})
    selected = {row["code"] for group in plan["groups"] for row in group["codes"]
                if row["selected_by_default"]}
    assert selected == {"95886", "95911"}
    assert prebooking.validate_services([{"code": code, "units": 1} for code in selected],
                                        "new", "95886 & 95911")


def test_plan_api_keeps_office_baseline_when_ai_has_no_procedure_code():
    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Origin": "http://test"}) as client:
            with patch.object(staff, "require_staff", AsyncMock(return_value={"practice_id": "clinic-1"})), \
                 patch.object(prebooking_bootstrap.cpt_suggester, "suggest_preliminary_cpt_codes",
                              return_value={"groups": [], "notes": ["No separate test is established."]}) as suggest, \
                 patch.object(stedi.Client, "check", AsyncMock()) as check:
                result = await client.post("/api/staff/prebooking-estimate/plan",
                                           json={"reason": "headache", "visit_type": "new"})
                assert result.status_code == 200
                assert [row["code"] for row in result.json()["groups"][0]["codes"] if row["selected_by_default"]] == ["99204"]
                assert suggest.call_count == 1
                check.assert_not_called()
    asyncio.run(run())


def test_named_scenario_without_member_id_does_not_make_a_payer_inquiry_when_stedi_is_off():
    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Origin": "http://test"}) as client:
            with patch.object(staff, "require_staff", AsyncMock(return_value={
                    "practice_id": "clinic-1", "practice_name": "Example Clinic"})), \
                 patch.object(staff_prebooking, "_configuration", return_value=(PROVIDER, [])), \
                 patch.object(prebooking_cash.practice_prices, "current", return_value=None), \
                 patch.object(stedi.Client, "check", AsyncMock()) as check, \
                 patch.dict(os.environ, {"STEDI_EXECUTION_MODE": "off"}):
                for member_id in ("", "   "):
                    result = await client.post("/api/staff/prebooking-estimate/check", json={
                        **PERSON, "member_id": member_id, "reason": "headache", "visit_type": "new",
                        "selected_services": [{"code": "99203", "units": 1}],
                    })
                    assert result.status_code == 200, result.text
                    assert result.json()["collection"]["amount_cents"] == 0
                    assert result.json()["collection"]["decision"] == "hold"
                check.assert_not_called()
    asyncio.run(run())


def test_original_medicare_enrollment_error_names_hets_action():
    payer = {"stediId": "CMS", "primaryPayerId": "CMS"}
    assert stedi_payers.enrollment_required(payer)
    message = stedi_payers.enrollment_error(payer)
    assert "CMS HETS enrollment" in message and "billing NPI" in message and "attestation" in message
    assert "in network" not in message


def test_medicare_prebooking_stops_before_payer_when_hets_enrollment_missing():
    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        payer = {"stediId": "CMS", "primaryPayerId": "CMS", "displayName": "Original Medicare"}
        context = {"id": "medicare-office", "status": "verified",
                   "billing_npi": PROVIDER["npi"], "rendering_npi": "1720615453",
                   "location_id": "office-1", "place_of_service": "11"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Origin": "http://test"}) as client:
            with patch.object(staff, "require_staff", AsyncMock(return_value={"practice_id": "primary", "practice_name": "Clinic"})), \
                 patch.object(staff_prebooking.stedi_financial, "credentials", return_value="synthetic-key"), \
                 patch.object(staff_prebooking.clinic_store, "get_for_practice", return_value=PROVIDER), \
                 patch.object(staff_prebooking.commercial_store, "list_networks", return_value=[context]), \
                 patch.object(staff_prebooking.stedi_payers, "search_payer", AsyncMock(return_value=payer)), \
                 patch.object(staff_prebooking.stedi_payers, "eligibility_enrolled", AsyncMock(return_value=False)) as enrolled, \
                 patch.object(stedi.Client, "check", AsyncMock()) as check, \
                 patch.dict(os.environ, {"STEDI_EXECUTION_MODE": "commercial_pilot", "STEDI_LIVE_ELIGIBILITY_ENABLED": "true"}):
                result = await client.post("/api/staff/prebooking-estimate/check", json={**PERSON,
                    "payer_id": "CMS", "member_id": "1AC2DE3FG45", "reason": "Office consultation", "visit_type": "new",
                    "network_context_id": context["id"],
                    "selected_services": [{"code": "99204", "units": 1}]})
        assert result.status_code == 200
        assert "CMS HETS enrollment" in result.json()["coverage"]["message"]
        assert result.json()["collection"]["amount_cents"] == 0
        assert result.json()["collection"]["decision"] == "hold"
        enrolled.assert_awaited_once_with("CMS", context["billing_npi"], "synthetic-key")
        check.assert_not_called()
    asyncio.run(run())


def test_dependent_inquiry_requires_matching_policyholder_and_patient():
    details = {**PERSON, "relationship": "dependent", "subscriber_given_name": "Sam",
               "subscriber_family_name": "Example", "subscriber_birth_date": "1950-01-01"}
    body = prebooking.request_body(details, PAYER, PROVIDER, service_type="73", service_date="2026-11-05")
    assert body["encounter"] == {"services": [{"system": "STC", "value": "73"}],
                                  "dates": {"service": {"start": "2026-11-05"}}}
    assert body["dependent"]["name"]["person"]["firstName"] == "Pat"
    reply = response()
    reply["subscriber"]["name"]["person"]["firstName"] = "Sam"
    reply["subscriber"]["dateOfBirth"] = "1950-01-01"
    reply["dependent"] = {"name": {"person": {"firstName": "Pat", "lastName": "Example"}},
                          "dateOfBirth": "1980-01-01"}
    assert prebooking.matches_identity(reply, details)
    reply["dependent"]["dateOfBirth"] = "1981-01-01"
    assert not prebooking.matches_identity(reply, details)


def test_discovered_dependent_can_check_with_policyholder_name_and_id_without_birth_date():
    details = {**PERSON, "relationship": "dependent", "subscriber_given_name": "Sam",
               "subscriber_family_name": "Example", "subscriber_birth_date": None}
    request = PrebookingEstimateRequest.model_validate({**details, "reason": "New patient evaluation",
        "visit_type": "new", "selected_services": [{"code": "99204", "units": 1}]})
    body = prebooking.request_body(request.model_dump(mode="json"), PAYER, PROVIDER)
    assert body["subscriber"]["memberId"] == "MEM123"
    assert "dateOfBirth" not in body["subscriber"]
    assert body["dependent"]["dateOfBirth"] == "1980-01-01"
    reply = response()
    reply["subscriber"]["name"]["person"]["firstName"] = "Sam"
    reply["subscriber"].pop("dateOfBirth")
    reply["dependent"] = {"name": {"person": {"firstName": "Pat", "lastName": "Example"}},
                          "dateOfBirth": "1980-01-01"}
    assert prebooking.matches_identity(reply, details)
    reply["subscriber"]["name"]["person"]["firstName"] = "Other"
    assert not prebooking.matches_identity(reply, details)


def test_patient_address_comes_only_from_the_matching_person():
    reply = response()
    reply["subscriber"]["address"] = {"addressLine1": "100 Example Ave", "city": "Albany",
                                      "state": "NY", "postalCode": "12207"}
    assert prebooking.patient_address(reply, PERSON) == {
        "line1": "100 Example Ave", "city": "Albany", "state": "NY", "postal_code": "12207"}
    assert prebooking.patient_address(reply, {**PERSON, "birth_date": "1981-01-01"}) is None

    dependent = {**PERSON, "relationship": "dependent", "subscriber_given_name": "Sam",
                 "subscriber_family_name": "Example", "subscriber_birth_date": "1950-01-01"}
    reply["subscriber"]["name"]["person"]["firstName"] = "Sam"
    reply["subscriber"]["dateOfBirth"] = "1950-01-01"
    reply["dependent"] = {"name": {"person": {"firstName": "Pat", "lastName": "Example"}},
                          "dateOfBirth": "1980-01-01"}
    assert prebooking.patient_address(reply, dependent) is None  # policyholder address is not the patient's
    reply["dependent"]["address"] = {"addressLine1": "200 Example St", "city": "Troy"}
    assert prebooking.patient_address(reply, dependent) == {"line1": "200 Example St", "city": "Troy"}


def test_estimate_route_checks_identity_and_services_before_pricing():
    from app.api.routers import commercial_estimator
    from app.insurance import library_network_exclusions

    async def search(name, ids, key, *, candidates=None):
        return PAYER if ids == ["EXAMPLE"] else None

    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        payer_response = response()
        payer_response["subscriber"]["address"] = {"addressLine1": "100 Example Ave", "city": "Albany"}
        estimate = {**PERSON, "reason": "Planned office consultation", "visit_type": "established",
                    "selected_services": [{"code": "99213", "units": 1}]}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Origin": "http://test"}) as client:
            with patch.object(staff, "require_staff", AsyncMock(return_value={"practice_id": network_participation.NMCT_PRACTICE_ID, "practice_name": "Example Clinic"})), \
                 patch.object(staff_prebooking.clinic_store, "get_for_practice", return_value=PROVIDER), \
                 patch.object(staff_prebooking.commercial_store, "list_networks", return_value=[]), \
                 patch.object(staff_prebooking, "_today", return_value="2026-10-27"), \
                 patch.object(staff_prebooking.stedi_financial, "credentials", return_value="synthetic-key"), \
                 patch.object(staff_prebooking.stedi_payers, "search_payer", side_effect=search), \
                 patch.object(stedi.Client, "check", AsyncMock(return_value={"outcome": "complete", "payload": payer_response})) as check, \
                 patch.object(staff_prebooking.prebooking_reason, "infer", return_value=(
                     "Likely explanation (AI inference): the insurer returned general coverage without naming one plan product.")) as infer, \
                 patch.object(commercial_estimator.commercial_store, "list_connections", return_value=[]), \
                 patch.object(commercial_estimator.staff_store, "list_library", return_value=[]), \
                 patch.object(library_network_exclusions, "applicable_exclusion", return_value=None), \
                 patch.object(staff.staff_store, "create_intake") as create_intake, \
                 patch.dict(os.environ, {"STEDI_EXECUTION_MODE": "commercial_pilot", "STEDI_LIVE_ELIGIBILITY_ENABLED": "true"}):
                invalid = await client.post("/api/staff/prebooking-estimate/check", json={**estimate,
                    "selected_services": [{"code": "95909", "units": 1}, {"code": "95908", "units": 1}]})
                assert invalid.status_code == 422
                assert check.await_count == 0
                result = await client.post("/api/staff/prebooking-estimate/check", json=estimate)
                assert result.status_code == 200, result.text
                assert result.headers["cache-control"] == "no-store"
                assert result.json()["coverage"]["status"] == "active_today"
                assert result.json()["patient_given_name"] == "Pat"
                assert result.json()["patient_birth_date"] == "1980-01-01"
                assert result.json()["patient_address"]["line1"] == "100 Example Ave"
                assert result.json()["patient_max_cents"] is None
                assert result.json()["collection"]["amount_cents"] == 0
                assert result.json()["collection"]["decision"] == "deferred"
                assert result.json()["network_status"] == "unknown"
                assert result.json()["payer_call"]["questions"]
                assert {step["why"] for step in result.json()["next_steps"]} == {"clinic_rate", "payer_contact"}
                assert {"plan_product", "service_coverage"} & set(result.json()["financial_gaps"])
                infer.assert_not_called()
                PrebookingEstimateResponse.model_validate(result.json())
                assert check.await_count == 2
                assert [call.args[0]["encounter"]["services"][0]["value"] for call in check.await_args_list] == ["30", "98"]
                create_intake.assert_not_called()
    asyncio.run(run())


def test_estimate_route_requests_benefits_for_selected_rendering_clinician():
    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        context = {"id": "network-1", "status": "verified", "billing_npi": PROVIDER["npi"],
                   "rendering_npi": "1720615453", "location_id": "office-1", "place_of_service": "11"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Origin": "http://test"}) as client:
            with patch.object(staff, "require_staff", AsyncMock(return_value={"practice_id": "clinic-1", "practice_name": "Example Clinic"})), \
                 patch.object(staff_prebooking.clinic_store, "get_for_practice", return_value=PROVIDER), \
                 patch.object(staff_prebooking.commercial_store, "list_networks", return_value=[context]), \
                 patch.object(staff_prebooking, "_today", return_value="2026-10-27"), \
                 patch.object(staff_prebooking.stedi_financial, "credentials", return_value="synthetic-key"), \
                 patch.object(staff_prebooking.stedi_payers, "search_payer", AsyncMock(return_value=PAYER)), \
                 patch.object(stedi.Client, "check", AsyncMock(side_effect=[
                     {"outcome": "complete", "payload": response()},
                     {"outcome": "complete", "payload": response(service="98")},
                 ])) as check, \
                 patch.object(staff_prebooking.provider_specialty, "lookup", AsyncMock(return_value={
                     "npi": context["rendering_npi"], "roles": ["Neurology"]})) as specialty, \
                 patch.object(staff_prebooking, "_estimate_from_payer", return_value={"issues": [], "lines": [],
                     "collection": {"amount_cents": 1000, "basis": "anticipated_services", "reason": "Synthetic verified estimate"}}) as estimate, \
                 patch.dict(os.environ, {"STEDI_EXECUTION_MODE": "commercial_pilot", "STEDI_LIVE_ELIGIBILITY_ENABLED": "true"}):
                reply = await client.post("/api/staff/prebooking-estimate/check", json={**PERSON,
                    "reason": "Office consultation", "visit_type": "established",
                    "network_context_id": context["id"],
                    "selected_services": [{"code": "99213", "units": 1}]})
                assert reply.status_code == 200, reply.text
                assert check.await_count == 2
                assert all(call.args[0]["provider"] == {"npi": context["rendering_npi"]}
                           for call in check.await_args_list)
                assert estimate.call_args.args[2] == context
                assert estimate.call_args.args[4]["roles"] == ["Neurology"]
                specialty.assert_awaited_once_with(context["rendering_npi"])
    asyncio.run(run())


def test_medicare_route_uses_enrolled_billing_npi_for_every_inquiry():
    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        context = {"id": "medicare-office", "status": "verified",
                   "billing_npi": PROVIDER["npi"], "rendering_npi": "1720615453",
                   "location_id": "office-1", "place_of_service": "11"}
        payer = {"stediId": "CMS", "primaryPayerId": "CMS", "displayName": "Original Medicare"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Origin": "http://test"}) as client:
            with patch.object(staff, "require_staff", AsyncMock(return_value={
                    "practice_id": "clinic-1", "practice_name": "Example Clinic"})), \
                 patch.object(staff_prebooking.clinic_store, "get_for_practice", return_value=PROVIDER), \
                 patch.object(staff_prebooking.commercial_store, "list_networks", return_value=[context]), \
                 patch.object(staff_prebooking, "_today", return_value="2026-11-17"), \
                 patch.object(staff_prebooking.stedi_financial, "credentials", return_value="synthetic-key"), \
                 patch.object(staff_prebooking.stedi_payers, "search_payer", AsyncMock(return_value=payer)), \
                 patch.object(staff_prebooking.stedi_payers, "eligibility_enrolled", AsyncMock(return_value=True)) as enrolled, \
                 patch.object(stedi.Client, "check", AsyncMock(side_effect=[
                     {"outcome": "complete", "payload": {**response(), "payerId": "CMS", "subscriber": {**response()["subscriber"], "memberId": "1AC2DE3FG45"}}},
                     {"outcome": "complete", "payload": {**response(service="98"), "payerId": "CMS", "subscriber": {**response()["subscriber"], "memberId": "1AC2DE3FG45"}}},
                 ])) as check, \
                 patch.object(staff_prebooking, "_estimate_from_payer", return_value={"issues": [], "lines": []}), \
                 patch.dict(os.environ, {"STEDI_EXECUTION_MODE": "commercial_pilot",
                                      "STEDI_LIVE_ELIGIBILITY_ENABLED": "true"}):
                reply = await client.post("/api/staff/prebooking-estimate/check", json={
                    **PERSON, "payer_id": "CMS", "member_id": "1AC2DE3FG45", "reason": "Office consultation", "visit_type": "new",
                    "network_context_id": context["id"],
                    "selected_services": [{"code": "99204", "units": 1}]})
        assert reply.status_code == 200, reply.text
        enrolled.assert_awaited_once_with("CMS", context["billing_npi"], "synthetic-key")
        assert check.await_count == 2
        assert all(call.args[0]["provider"] == {"npi": context["billing_npi"]}
                   for call in check.await_args_list)
    asyncio.run(run())


def test_estimate_route_fills_name_after_member_dob_only_payer_check():
    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        body = {**PERSON, "given_name": "", "family_name": "",
                "reason": "Office consultation", "visit_type": "new",
                "selected_services": [{"code": "99204", "units": 1}]}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Origin": "http://test"}) as client:
            with patch.object(staff, "require_staff", AsyncMock(return_value={
                    "practice_id": "clinic-1", "practice_name": "Example Clinic"})), \
                 patch.object(staff_prebooking.clinic_store, "get_for_practice", return_value=PROVIDER), \
                 patch.object(staff_prebooking.commercial_store, "list_networks", return_value=[]), \
                 patch.object(staff_prebooking, "_today", return_value="2026-10-27"), \
                 patch.object(staff_prebooking.stedi_financial, "credentials", return_value="synthetic-key"), \
                 patch.object(staff_prebooking.stedi_payers, "search_payer", AsyncMock(return_value=PAYER)), \
                 patch.object(stedi.Client, "check", AsyncMock(side_effect=[
                     {"outcome": "complete", "payload": response()},
                     {"outcome": "complete", "payload": response(service="98")},
                 ])) as check, \
                 patch.object(staff_prebooking, "_estimate_from_payer", return_value={
                     "issues": [], "lines": []}) as estimate, \
                 patch.dict(os.environ, {"STEDI_EXECUTION_MODE": "commercial_pilot",
                                      "STEDI_LIVE_ELIGIBILITY_ENABLED": "true"}):
                reply = await client.post("/api/staff/prebooking-estimate/check", json=body)
                assert reply.status_code == 200, reply.text
                assert reply.json()["patient_given_name"] == "Pat"
                assert reply.json()["patient_family_name"] == "Example"
                assert reply.json()["patient_registration"] == {
                    "member_id": "MEM123", "gender": None, "relationship": "Self", "email": None}
                assert "name" not in check.await_args_list[0].args[0]["subscriber"]
                assert check.await_args_list[1].args[0]["subscriber"]["name"]["person"] == {
                    "firstName": "Pat", "lastName": "Example"}
                assert estimate.call_args.args[1]["given_name"] == "Pat"
    asyncio.run(run())


def test_estimate_route_withholds_registration_when_member_dob_cannot_bind_one_person():
    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        body = {**PERSON, "given_name": "", "family_name": "",
                "reason": "Office consultation", "visit_type": "new",
                "selected_services": [{"code": "99204", "units": 1}]}
        incomplete = response()
        incomplete["subscriber"]["name"] = {"person": {}}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Origin": "http://test"}) as client:
            with patch.object(staff, "require_staff", AsyncMock(return_value={
                    "practice_id": "clinic-1", "practice_name": "Example Clinic"})), \
                 patch.object(staff_prebooking.clinic_store, "get_for_practice", return_value=PROVIDER), \
                 patch.object(staff_prebooking.commercial_store, "list_networks", return_value=[]), \
                 patch.object(staff_prebooking, "_today", return_value="2026-10-27"), \
                 patch.object(staff_prebooking.stedi_financial, "credentials", return_value="synthetic-key"), \
                 patch.object(staff_prebooking.stedi_payers, "search_payer", AsyncMock(return_value=PAYER)), \
                 patch.object(stedi.Client, "check", AsyncMock(return_value={
                     "outcome": "complete", "payload": incomplete})) as check, \
                 patch.object(staff_prebooking, "_estimate_from_payer") as estimate, \
                 patch.dict(os.environ, {"STEDI_EXECUTION_MODE": "commercial_pilot",
                                      "STEDI_LIVE_ELIGIBILITY_ENABLED": "true"}):
                reply = await client.post("/api/staff/prebooking-estimate/check", json=body)
                assert reply.status_code == 200, reply.text
                assert reply.json()["coverage"]["status"] == "needs_review"
                assert "could not match the policy automatically" in reply.json()["coverage"]["message"]
                assert reply.json()["patient_registration"] is None
                assert reply.json()["patient_given_name"] == ""
                assert reply.json()["collection"]["amount_cents"] == 0
                assert check.await_count == 1
                estimate.assert_not_called()
                check.return_value = {"outcome": "payer_error", "payload": {
                    "errors": [{"code": "73", "description": "Subscriber name required"}]}}
                rejected = await client.post("/api/staff/prebooking-estimate/check", json=body)
                assert rejected.status_code == 200, rejected.text
                assert rejected.json()["coverage"]["status"] == "payer_rejected"
                assert "could not match a single patient" in rejected.json()["coverage"]["message"]
                assert rejected.json()["patient_registration"] is None
                assert rejected.json()["collection"]["amount_cents"] == 0
                estimate.assert_not_called()
    asyncio.run(run())


def test_payer_birth_date_rejection_is_explicit_and_stops_before_pricing():
    async def search(name, ids, key, *, candidates=None):
        return PAYER

    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        body = {**PERSON, "reason": "Planned office consultation", "visit_type": "new",
                "selected_services": [{"code": "99203", "units": 1}]}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Origin": "http://test"}) as client:
            with patch.object(staff, "require_staff", AsyncMock(return_value={"practice_id": "primary", "practice_name": "Example Clinic"})), \
                 patch.object(staff_prebooking.clinic_store, "get_for_practice", return_value=PROVIDER), \
                 patch.object(staff_prebooking.commercial_store, "list_networks", return_value=[]), \
                 patch.object(staff_prebooking, "_today", return_value="2026-10-27"), \
                 patch.object(staff_prebooking.stedi_financial, "credentials", return_value="synthetic-key"), \
                 patch.object(staff_prebooking.stedi_payers, "search_payer", side_effect=search), \
                 patch.object(stedi.Client, "check", AsyncMock(return_value={"outcome": "payer_error", "payload": {
                     "id": "ec_synthetic-rejected", "errors": [{"code": "71"}]}})) as check, \
                 patch.object(staff_prebooking, "_estimate_from_payer") as price, \
                 patch.object(staff.staff_store, "create_intake") as create_intake, \
                 patch.dict(os.environ, {"STEDI_EXECUTION_MODE": "commercial_pilot", "STEDI_LIVE_ELIGIBILITY_ENABLED": "true"}):
                reply = await client.post("/api/staff/prebooking-estimate/check", json=body)
                assert reply.status_code == 200, reply.text
                result = reply.json()
                assert result["coverage"]["status"] == "payer_rejected"
                assert "patient’s birth date and member ID" in result["coverage"]["message"]
                assert result["network_status"] == "unknown"
                assert result["allowed_total_cents"] is None
                assert result["patient_max_cents"] is None
                assert check.await_count == 1
                price.assert_not_called()
                create_intake.assert_not_called()
    asyncio.run(run())


def test_unknown_payer_rejection_includes_code_and_labeled_ai_hypothesis():
    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        body = {**PERSON, "reason": "Office consultation", "visit_type": "new",
                "selected_services": [{"code": "99203", "units": 1}]}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://test", headers={"Origin": "http://test"}) as client:
            with patch.object(staff, "require_staff", AsyncMock(return_value={
                    "practice_id": "primary", "practice_name": "Example Clinic"})), \
                 patch.object(staff_prebooking.clinic_store, "get_for_practice", return_value=PROVIDER), \
                 patch.object(staff_prebooking.commercial_store, "list_networks", return_value=[]), \
                 patch.object(staff_prebooking, "_today", return_value="2026-10-27"), \
                 patch.object(staff_prebooking.stedi_financial, "credentials", return_value="synthetic-key"), \
                 patch.object(staff_prebooking.stedi_payers, "search_payer", AsyncMock(return_value=PAYER)), \
                 patch.object(stedi.Client, "check", AsyncMock(return_value={"outcome": "payer_error",
                     "payload": {"errors": [{"code": "99"}]}})), \
                 patch.object(staff_prebooking.prebooking_reason, "infer", return_value=(
                     "Likely explanation (AI inference): the payer could not process the submitted policy.")) as infer, \
                 patch.dict(os.environ, {"STEDI_EXECUTION_MODE": "commercial_pilot",
                                      "STEDI_LIVE_ELIGIBILITY_ENABLED": "true"}):
                reply = await client.post("/api/staff/prebooking-estimate/check", json=body)
        assert reply.status_code == 200, reply.text
        result = reply.json()
        assert result["coverage"]["status"] == "payer_rejected"
        assert "Insurer rejection code 99" in result["coverage"]["message"]
        assert "Likely explanation (AI inference)" in result["coverage"]["message"]
        assert result["collection"]["amount_cents"] == 0
        assert result["collection"]["decision"] == "hold"
        assert result["payer_call"]["missing_information"] == ["incomplete_payer_evidence"]
        assert result["next_steps"][0]["why"] == "payer_contact"
        assert "Likely explanation (AI inference)" in result["collection"]["reason"]
        assert result["patient_max_cents"] is None
        assert infer.call_args.args[1]["error_codes"] == ["99"]
    asyncio.run(run())


@patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[])
def test_prospective_amount_requires_member_binding_and_verified_network(_connections):
    from app.api.routers import commercial_estimator

    payload = response()
    payload["plans"][0]["name"] = "Example PPO"
    details = {**PERSON, "reason": "Planned office consultation", "visit_type": "established"}
    context = {"billing_npi": PROVIDER["npi"], "rendering_npi": PROVIDER["npi"],
               "location_id": "office-1", "place_of_service": "11"}
    lines = prebooking.validate_services([{"code": "99213", "units": 1}], "established", details["reason"])

    def priced(result, practice_id, inputs, source, payer_id, benefits, **kwargs):
        benefits.update(network_status="in_network", network_source="clinic_library_contract")
        result["network_evidence"] = {"decision": "confirmed_participating", "source": "clinic_library_contract",
                                      "reason": "Synthetic contract."}
        result["price_range"] = {"complete": True, "conditional": False, "mode": "services",
            "allowed_min_cents": 10000, "allowed_max_cents": 10000,
            "plan_min_cents": 7500, "plan_max_cents": 7500,
            "patient_min_cents": 2500, "patient_max_cents": 2500,
            "lines": [{"id": "prospective:99213", "code": "99213", "units": 1, "allowed_cents": 10000,
                       "allowed_basis": "clinic_contract", "rate_source": "Synthetic signed rate",
                       "rate_resolution": {"status": "RESOLVED"},
                       "calculation": {"patient_cents": 2500, "plan_cents": 7500,
                                       "copay_cents": 2500, "deductible_cents": 0,
                                       "coinsurance_cents": 0, "oop_adjustment_cents": 0,
                                       "allowed_cap_adjustment_cents": 0}, "benefits": benefits,
                       "issues": [], "conditions": []}]}

    with patch.object(commercial_estimator, "_attach_previsit_pricing", side_effect=priced), \
         patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[]):
        result = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID, details, context, PAYER,
            PROVIDER, payload, "2026-10-27", lines)
        assert result["estimate_status"] == "priced"
        assert result["allowed_total_cents"] == 10000
        assert result["plan_total_cents"] == 7500
        assert result["patient_max_cents"] == 2500
        assert result["collection"]["amount_cents"] == 2500
        assert result["collection"]["basis"] == "anticipated_services"
        assert result["lines"][0]["rate_source"] == "Synthetic signed rate"
        assert result["lines"][0]["benefits"]["copay_cents"] is None
        dependent_details = {**details, "relationship": "dependent", "subscriber_given_name": "Sam",
                             "subscriber_family_name": "Example", "subscriber_birth_date": None}
        dependent_payload = response()
        dependent_payload["plans"][0]["name"] = "Example PPO"
        dependent_payload["subscriber"]["name"]["person"]["firstName"] = "Sam"
        dependent_payload["subscriber"].pop("dateOfBirth")
        dependent_payload["dependent"] = {"name": {"person": {"firstName": "Pat", "lastName": "Example"}},
                                          "dateOfBirth": "1980-01-01", "relationToSubscriberCode": "19"}
        dependent_estimate = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
            dependent_details, context, PAYER, PROVIDER, dependent_payload, "2026-10-27", lines)
        assert prebooking.evaluate(dependent_payload, dependent_details, "2026-10-27")["status"] == "active_today"
        assert dependent_estimate["collection"]["amount_cents"] == 2500
        assert dependent_estimate["collection"]["basis"] == "anticipated_services"
        def approved_fee(result, practice_id, inputs, source, payer_id, benefits, **kwargs):
            priced(result, practice_id, inputs, source, payer_id, benefits, **kwargs)
            result["price_range"]["lines"][0]["allowed_basis"] = "payer_fee_schedule"
            result["price_range"]["lines"][0]["rate_source"] = "Approved payer fee schedule"

        with patch.object(commercial_estimator, "_attach_previsit_pricing", side_effect=approved_fee):
            fee_estimate = staff_prebooking._estimate_from_payer(
                network_participation.NMCT_PRACTICE_ID, details, context, PAYER,
                PROVIDER, payload, "2026-10-27", lines)
        assert fee_estimate["estimate_status"] == "priced"
        assert fee_estimate["collection"]["amount_cents"] == 2500
        assert fee_estimate["lines"][0]["rate_source"] == "Approved payer fee schedule"
        policy = {"mode": "collect_supported_advance", "approved_by": "synthetic-admin",
                  "approved_at": "2026-01-01T00:00:00Z", "reference": "synthetic-policy"}
        with patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[
                {"stedi_payer_id": "EXAMPLE", "rules": {"collection_policy": policy}}]):
            approved = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
                details, context, PAYER, PROVIDER, payload, "2026-10-27", lines)
            assert approved["collection"]["amount_cents"] == 2500
            payer_dependent = response()
            payer_dependent["plans"][0]["name"] = "Example PPO"
            payer_dependent["subscriber"]["name"]["person"] = {"firstName": "Parent", "lastName": "Example"}
            payer_dependent["subscriber"]["dateOfBirth"] = "1950-01-01"
            payer_dependent["dependent"] = {"name": {"person": {"firstName": "Pat", "lastName": "Example"}},
                "dateOfBirth": "1980-01-01", "relationToSubscriberCode": "19"}
            assert prebooking.evaluate(payer_dependent, details, "2026-10-27")["status"] == "active_today"
            dependent_estimate = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
                details, context, PAYER, PROVIDER, payer_dependent, "2026-10-27", lines)
            assert dependent_estimate["collection"]["amount_cents"] == 2500
            assert dependent_estimate["network_status"] == "in_network"
            payer_dependent["dependent"]["dateOfBirth"] = "1981-01-01"
            mismatch = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
                details, context, PAYER, PROVIDER, payer_dependent, "2026-10-27", lines)
            assert mismatch["collection"]["amount_cents"] is None
            assert mismatch["patient_max_cents"] is None
            assert mismatch["collection"]["basis"] == "needs_review"
        with patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[]):
            no_policy = staff_prebooking._estimate_from_payer("clinic-1", details, context, PAYER,
                PROVIDER, payload, "2026-10-27", lines)
            assert no_policy["patient_max_cents"] is None
            assert no_policy["collection"]["amount_cents"] is None
        PrebookingEstimateResponse.model_validate({"coverage": prebooking.evaluate(payload, details, "2026-10-27"),
            "payer": PAYER["displayName"], "checked_at": "2026-10-27T12:00:00Z", "checked_on": "2026-10-27",
            "check_ids": [], "patient_given_name": "Pat", "patient_family_name": "Example",
            "patient_birth_date": "1980-01-01", "patient_address": None,
            **{key: value for key, value in result.items() if not key.startswith("_")}})

    def office_terms(result, practice_id, inputs, source, payer_id, benefits, **kwargs):
        priced(result, practice_id, inputs, source, payer_id, benefits, **kwargs)
        result["price_range"]["lines"][0]["benefits"] = {**benefits, "copay_cents": 2500,
            "coinsurance_percent": 20, "deductible_remaining_cents": 10000}

    with patch.object(commercial_estimator, "_attach_previsit_pricing", side_effect=office_terms):
        result = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID, details, context, PAYER,
            PROVIDER, payload, "2026-10-27", lines)
        assert result["benefits"]["copay_cents"] == 2500
        assert result["benefits"]["coinsurance_percent"] == 20
        assert result["benefits"]["deductible_remaining_cents"] == 10000

        no_member = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID, {**details, "member_id": ""},
            context, PAYER, PROVIDER, payload, "2026-10-27", lines)
        assert no_member["estimate_status"] == "needs_review"
        assert no_member["network_status"] == "unknown"
        assert no_member["issues"][0].startswith("Benefits did not match")
        assert no_member["patient_max_cents"] is None
        assert no_member["allowed_total_cents"] is None

        other_clinic = staff_prebooking._estimate_from_payer("clinic-1", details, context, PAYER,
            PROVIDER, payload, "2026-10-27", lines)
        assert other_clinic["allowed_total_cents"] is None
        assert other_clinic["lines"][0]["rate_source"] is None

    def unverified(result, practice_id, inputs, source, payer_id, benefits, **kwargs):
        priced(result, practice_id, inputs, source, payer_id, benefits, **kwargs)
        benefits.update(network_status="unknown", network_source=None)

    with patch.object(commercial_estimator, "_attach_previsit_pricing", side_effect=unverified):
        no_network = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID, details, context, PAYER,
            PROVIDER, payload, "2026-10-27", lines)
        assert no_network["network_status"] == "unknown"
        assert no_network["patient_max_cents"] is None
        assert no_network["network_evidence"]["reason"] == "Synthetic contract."

    def out_of_network(result, practice_id, inputs, source, payer_id, benefits, **kwargs):
        priced(result, practice_id, inputs, source, payer_id, benefits, **kwargs)
        benefits.update(network_status="out_of_network", network_source="clinic_nonparticipation_rule")

    with patch.object(commercial_estimator, "_attach_previsit_pricing", side_effect=out_of_network):
        outside = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
            details, context, PAYER, PROVIDER, payload, "2026-10-27", lines)
        assert outside["network_status"] == "out_of_network"
        assert outside["allowed_total_cents"] is None

    def conflicting(result, practice_id, inputs, source, payer_id, benefits, **kwargs):
        priced(result, practice_id, inputs, source, payer_id, benefits, **kwargs)
        benefits["network_conflict"] = True

    with patch.object(commercial_estimator, "_attach_previsit_pricing", side_effect=conflicting):
        conflict = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
            details, context, PAYER, PROVIDER, payload, "2026-10-27", lines)
        assert conflict["network_status"] == "unknown"
        assert conflict["allowed_total_cents"] is None

    def mismatched_total(result, practice_id, inputs, source, payer_id, benefits, **kwargs):
        priced(result, practice_id, inputs, source, payer_id, benefits, **kwargs)
        result["price_range"]["plan_min_cents"] = 7600
        result["price_range"]["plan_max_cents"] = 7600

    with patch.object(commercial_estimator, "_attach_previsit_pricing", side_effect=mismatched_total):
        mismatch = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
            details, context, PAYER, PROVIDER, payload, "2026-10-27", lines)
        assert mismatch["estimate_status"] == "needs_review"
        assert mismatch["plan_total_cents"] is None
        assert any("did not add up to the visit total" in issue for issue in mismatch["issues"])

    def missing_rate(result, practice_id, inputs, source, payer_id, benefits, **kwargs):
        priced(result, practice_id, inputs, source, payer_id, benefits, **kwargs)
        result["price_range"]["lines"][0]["rate_resolution"] = {"status": "RATE_UNAVAILABLE"}

    with patch.object(commercial_estimator, "_attach_previsit_pricing", side_effect=missing_rate):
        unpriced = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
            details, context, PAYER, PROVIDER, payload, "2026-10-27", lines)
        assert unpriced["allowed_total_cents"] is None

    def missing_benefit(result, practice_id, inputs, source, payer_id, benefits, **kwargs):
        priced(result, practice_id, inputs, source, payer_id, benefits, **kwargs)
        result["price_range"]["complete"] = False
        result["price_range"]["lines"][0]["calculation"] = None

    with patch.object(commercial_estimator, "_attach_previsit_pricing", side_effect=missing_benefit):
        unresolved = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
            details, context, PAYER, PROVIDER, payload, "2026-10-27", lines)
        assert unresolved["patient_max_cents"] is None
        assert unresolved["allowed_total_cents"] == 10000
        assert unresolved["lines"][0]["allowed_cents"] == 10000
        assert unresolved["lines"][0]["rate_source"] == "Synthetic signed rate"
        assert unresolved["lines"][0]["patient_cents"] is None


    def unmatched_liability_reference(result, practice_id, inputs, source, payer_id, benefits, **kwargs):
        priced(result, practice_id, inputs, source, payer_id, benefits, **kwargs)
        result["price_range"]["complete"] = False
        row = result["price_range"]["lines"][0]
        row.update(calculation=None, allowed_basis="medicare_fee_benchmark", rate_source="Dated approved reference",
                   allowed_cents=9633, unit_allowed_cents=9633)

    with patch.object(commercial_estimator, "_attach_previsit_pricing", side_effect=unmatched_liability_reference):
        partial = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
            details, context, PAYER, PROVIDER, payload, "2026-10-27", lines)
        assert partial["allowed_total_cents"] == 9633
        assert partial["patient_min_cents"] is None and partial["patient_max_cents"] is None
        assert partial["plan_total_cents"] is None
        assert partial["estimate_status"] == "needs_review"
        assert partial["lines"][0]["rate_basis"] == "medicare_fee_benchmark"


def test_original_medicare_part_b_prebooking_uses_verified_fee_and_blocks_secondary():
    from app.api.routers import commercial_estimator

    details = {**PERSON, "reason": "Planned office consultation", "visit_type": "new"}
    lines = prebooking.validate_services([{"code": "99204", "units": 1}], "new", details["reason"])
    context = {"billing_npi": PROVIDER["npi"], "rendering_npi": PROVIDER["npi"],
               "location_id": "office-1", "place_of_service": "11"}
    payload = {**response(), "payerId": "CMS"}
    payload["plans"][0]["benefits"]["statuses"][0]["insuranceType"] = "MEDICARE_PART_B"
    payer = {"stediId": "CMS", "displayName": "Original Medicare"}

    def normalized(*args, **kwargs):
        return {"active": True, "service_date_matches": True,
                "has_secondary": False, "network_status": "unknown",
                "coverage_level": "individual", "deductible_remaining_cents": 0,
                "coinsurance_percent": "20", "copay_cents": None,
                "referral_signal": "not_required", "authorization_signal": "not_required",
                "review_reasons": [], "requires_review": False}

    def priced(result, practice_id, inputs, source, payer_id, benefits, **kwargs):
        assert benefits["original_medicare"] is True
        result["price_range"] = {"complete": True, "conditional": False, "mode": "services",
            "allowed_min_cents": 10000, "allowed_max_cents": 10000,
            "plan_min_cents": 8000, "plan_max_cents": 8000,
            "patient_min_cents": 2000, "patient_max_cents": 2000,
            "lines": [{"id": lines[0]["id"], "code": "99204", "units": 1,
                       "allowed_cents": 10000, "allowed_basis": "medicare_fee_schedule",
                       "rate_source": "Synthetic approved Medicare fee",
                       "rate_resolution": {"status": "RESOLVED"},
                       "calculation": {"patient_cents": 2000, "plan_cents": 8000,
                                       "copay_cents": 0, "deductible_cents": 0,
                                       "coinsurance_cents": 2000, "coinsurance_base_cents": 10000,
                                       "coinsurance_percent": "20", "oop_adjustment_cents": 0,
                                       "allowed_cap_adjustment_cents": 0},
                       "benefits": benefits, "issues": [], "conditions": []}]}

    with patch.object(staff_prebooking.commercial, "normalize_stedi_271", side_effect=normalized), \
         patch.object(commercial_estimator, "_attach_previsit_pricing", side_effect=priced), \
         patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[]), \
         patch.object(staff_prebooking_pricing, "apply_part_b_met_deductible"), \
         patch.object(staff_prebooking_pricing, "reported_secondary_payer", return_value=None):
        result = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
            details, context, payer, PROVIDER, payload, "2026-11-23", lines)
        assert result["original_medicare"] is True
        assert result["estimate_status"] == "conditional"
        assert result["allowed_total_cents"] == 10000
        assert result["patient_max_cents"] == 2000
        assert result["collection"]["amount_cents"] == 2000
        assert result["collection"]["basis"] == "anticipated_services"
        assert result["network_status"] == "unknown"
        assert result["plan_name"] == "Original Medicare Part B"
        assert not any("in-network" in issue for issue in result["issues"])

        part_a_only = {**payload, "plans": [{"benefits": {"statuses": [
            {**payload["plans"][0]["benefits"]["statuses"][0], "insuranceType": "MEDICARE_PART_A"}]}}]}
        excluded = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
            details, context, payer, PROVIDER, part_a_only, "2026-11-23", lines)
        assert excluded["collection"]["amount_cents"] is None
        assert excluded["estimate_status"] == "needs_review"

        with patch.object(staff_prebooking_pricing, "reported_secondary_payer", return_value={
                "status": "reported", "payer": "Example Supplement"}):
            secondary = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
                details, context, payer, PROVIDER, payload, "2026-11-23", lines)
            assert secondary["collection"]["amount_cents"] is None
            assert secondary["estimate_status"] == "needs_review"


def test_part_b_status_must_cover_the_checked_date():
    status = {"status": "ACTIVE_COVERAGE", "insuranceType": "MEDICARE_PART_B",
              "service": {"system": "STC", "value": "30"},
              "dates": {"plan": {"start": "2026-01-01", "end": "2026-12-31"}}}
    payload = {"payerId": "CMS", "plans": [{"benefits": {"statuses": [status]}}]}
    assert stedi_payers.active_part_b_271(payload, "2026-11-23")
    assert not stedi_payers.active_part_b_271(payload, "2027-01-01")
    expired_plan = {**payload, "plans": [{**payload["plans"][0],
        "dates": {"plan": {"end": "2026-10-31"}}}]}
    assert not stedi_payers.active_part_b_271(expired_plan, "2026-11-23")
    assert not stedi_payers.active_part_b_271({"payerId": "CMS", "plans": [{"benefits": {
        "statuses": [{**status, "insuranceType": "MEDICARE_PART_A"}]}}]}, "2026-11-23")
    assert not stedi_payers.active_part_b_271({"payerId": "CMS", "plans": [{"benefits": {
        "statuses": [status, {**status, "status": "INACTIVE"}]}}]}, "2026-11-23")


def test_original_medicare_prebooking_real_normalizer_and_fee_engine():
    from app.api.routers import commercial_estimator as api
    from app.api.routers.commercial_flow import commercial_previsit_pricing as pricing
    from app.insurance import medicare_fees

    details = {**PERSON, "payer_id": "CMS", "member_id": "SYNTHETIC",
               "reason": "Office consultation", "visit_type": "new"}
    service = {"system": "STC", "value": "30"}
    payload = {"payerId": "CMS", "subscriber": {"memberId": "SYNTHETIC",
        "name": {"person": {"firstName": "Pat", "lastName": "Example"}},
        "dateOfBirth": "1980-01-01"}, "plans": [{"name": "Original Medicare Part B",
        "benefits": {"statuses": [{"status": "ACTIVE_COVERAGE",
            "insuranceType": "MEDICARE_PART_B", "service": service}],
            "deductible": [{"amount": "0", "insuranceType": "MEDICARE_PART_B",
                "coverageLevel": "INDIVIDUAL", "timePeriod": "REMAINING", "service": service}],
            "coInsurance": [{"percent": "0.2", "insuranceType": "MEDICARE_PART_B",
                "coverageLevel": "INDIVIDUAL", "timePeriod": "VISIT", "service": service}]}}]}
    context = {"billing_npi": PROVIDER["npi"], "rendering_npi": PROVIDER["npi"],
               "location_id": "office-1", "place_of_service": "11"}
    lines = prebooking.validate_services([{"code": "99204", "units": 1}], "new", details["reason"])

    def fee(code, modifiers, units, **scope):
        assert (code, modifiers, units) == ("99204", [], 1)
        return {"id": "synthetic-medicare-fee", "code": code, "modifier": "",
                "allowed_cents": 10000, "basis": "medicare_fee_schedule",
                "source_reference": "Synthetic approved fee", "effective_from": "2026-11-01", **scope}

    with patch.object(staff_prebooking.commercial_store, "list_connections", return_value=[]), \
         patch.object(api.staff_store, "list_library", return_value=[]), \
         patch.object(api.network_participation, "nmct_library_contract", return_value=None), \
         patch.object(pricing.library_network_exclusions, "applicable_exclusion", return_value=None), \
         patch.object(pricing, "apply_nmct_product_attestation", return_value=False), \
         patch.object(medicare_fees, "estimate_rate", side_effect=fee):
        result = staff_prebooking._estimate_from_payer(network_participation.NMCT_PRACTICE_ID,
            details, context, {"stediId": "CMS", "displayName": "Original Medicare"},
            PROVIDER, payload, "2026-11-23", lines)
    assert result["estimate_status"] == "conditional"
    assert result["collection"]["amount_cents"] == 2000
    assert result["allowed_total_cents"] == 10000
    assert result["patient_max_cents"] == 2000
    assert result["issues"] == []


def test_uncertain_service_response_stops_further_inquiries_and_withholds_amount():
    async def search(name, ids, key, *, candidates=None):
        return PAYER

    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        body = {**PERSON, "reason": "Planned office and nerve testing", "visit_type": "established",
                "selected_services": [{"code": "99213", "units": 1}, {"code": "95909", "units": 1}]}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Origin": "http://test"}) as client:
            with patch.object(staff, "require_staff", AsyncMock(return_value={"practice_id": "clinic-1", "practice_name": "Example Clinic"})), \
                 patch.object(staff_prebooking.clinic_store, "get_for_practice", return_value=PROVIDER), \
                 patch.object(staff_prebooking.commercial_store, "list_networks", return_value=[]), \
                 patch.object(staff_prebooking, "_today", return_value="2026-10-27"), \
                 patch.object(staff_prebooking.stedi_financial, "credentials", return_value="synthetic-key"), \
                 patch.object(staff_prebooking.stedi_payers, "search_payer", side_effect=search), \
                 patch.object(stedi.Client, "check", AsyncMock(side_effect=[
                     {"outcome": "complete", "payload": response()},
                     {"outcome": "unavailable", "payload": {"id": "ec_synthetic-uncertain"}},
                 ])) as check, \
                 patch.object(staff_prebooking, "_estimate_from_payer", return_value={
                     "network_status": "in_network", "network_evidence": None, "plan_name": "Example PPO",
                     "benefits": None, "lines": [{"code": "99213", "units": 1, "role": "visit",
                         "service_type": "98", "allowed_cents": 10000, "patient_cents": 2500,
                         "benefits": staff_prebooking._terms({}), "issues": [], "conditions": []}],
                     "patient_min_cents": 2500, "patient_max_cents": 2500,
                     "collection": {"amount_cents": 2500, "basis": "anticipated_services",
                                    "reason": "Synthetic advance.", "components": None},
                     "estimate_status": "priced", "issues": []}), \
                 patch.dict(os.environ, {"STEDI_EXECUTION_MODE": "commercial_pilot", "STEDI_LIVE_ELIGIBILITY_ENABLED": "true"}):
                result = await client.post("/api/staff/prebooking-estimate/check", json=body)
                assert result.status_code == 200, result.text
                assert check.await_count == 2
                assert result.json()["check_ids"] == ["ec_synthetic-123", "ec_synthetic-uncertain"]
                assert result.json()["patient_max_cents"] is None
                assert result.json()["collection"]["amount_cents"] == 0
                assert result.json()["collection"]["decision"] == "deferred"
                assert result.json()["lines"][0]["patient_cents"] is None
                assert result.json()["lines"][0]["allowed_cents"] is None
                assert result.json()["estimate_status"] == "needs_review"
    asyncio.run(run())


def test_future_date_rejection_never_substitutes_today_or_creates_a_record():
    async def search(name, ids, key, *, candidates=None):
        return PAYER

    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        body = {**PERSON, "reason": "Planned office consultation", "visit_type": "established",
                "service_date": "2026-11-05", "selected_services": [{"code": "99213", "units": 1}]}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Origin": "http://test"}) as client:
            with patch.object(staff, "require_staff", AsyncMock(return_value={"practice_id": "primary", "practice_name": "Example Clinic"})), \
                 patch.object(staff_prebooking.clinic_store, "get_for_practice", return_value=PROVIDER), \
                 patch.object(staff_prebooking.commercial_store, "list_networks", return_value=[]), \
                 patch.object(staff_prebooking, "_today", return_value="2026-10-27"), \
                 patch.object(staff_prebooking.stedi_financial, "credentials", return_value="synthetic-key"), \
                 patch.object(staff_prebooking.stedi_payers, "search_payer", side_effect=search), \
                 patch.object(stedi.Client, "check", AsyncMock(return_value={"outcome": "payer_error", "payload": {"id": "ec_synthetic-future"}})) as check, \
                 patch.object(staff.staff_store, "create_intake") as create_intake, \
                 patch.dict(os.environ, {"STEDI_EXECUTION_MODE": "commercial_pilot", "STEDI_LIVE_ELIGIBILITY_ENABLED": "true"}):
                response = await client.post("/api/staff/prebooking-estimate/check", json=body)
                assert response.status_code == 200, response.text
                result = response.json()
                assert result["checked_on"] == "2026-11-05"
                assert result["coverage"]["status"] == "needs_review"
                assert "No check for today was substituted" in result["coverage"]["message"]
                assert result["allowed_total_cents"] is None
                assert result["plan_total_cents"] is None
                assert result["patient_max_cents"] is None
                assert check.await_count == 1
                assert check.await_args.args[0]["encounter"]["dates"]["service"]["start"] == "2026-11-05"
                create_intake.assert_not_called()
    asyncio.run(run())


@pytest.mark.parametrize("case", [
    "recovered", "surname", "new", "conflict", "corrupt", "qmb", "secondary", "unassigned",
    "expired_secondary", "standard_f", "standard_g",
])
def test_original_medicare_resolves_retained_identity_before_fresh_pricing(monkeypatch, case):
    """The synthetic CMS route rejects the old 270 and prices a fresh, enriched 270."""
    import hashlib
    import json

    from app.api.routers import commercial_estimator as api
    from app.api.routers.commercial_flow import commercial_previsit_pricing as pricing
    from app.core import object_store
    from app.insurance import medicare_fees, prebooking_identity, prebooking_requirements

    payer = {"stediId": "JDNSN", "primaryPayerId": "CMS", "displayName": "Original Medicare"}
    mbi, dob = "1AC2DE3FG45", "1980-01-01"
    day, older = "2026-12-17", "2026-11-23"
    practice_id = network_participation.NMCT_REGISTERED_PRACTICE_ID
    legacy = network_participation.NMCT_PRACTICE_ID
    context = {"id": "office", "status": "verified", "billing_npi": PROVIDER["npi"],
               "rendering_npi": "1720615453", "location_id": "office-1", "place_of_service": "11",
               "evidence_reference": "CMS-460: synthetic approved agreement"}
    if case == "unassigned":
        context.pop("evidence_reference")
    member = {"memberId": mbi, "dateOfBirth": dob,
              "name": {"person": {"firstName": "Pat", "lastName": "Example"}}}
    calls = []

    def medicare_271(service, remaining, day_for_payload, subscriber=member):
        stc = {"system": "STC", "value": service}
        return {"payerId": "CMS", "subscriber": subscriber, "effectiveDate": day_for_payload,
                "plans": [{"name": "Original Medicare Part B", "benefits": {
                    "statuses": [{"status": "ACTIVE_COVERAGE", "insuranceType": "MEDICARE_PART_B", "service": stc}],
                    "deductible": [{"amount": remaining, "insuranceType": "MEDICARE_PART_B",
                        "coverageLevel": "INDIVIDUAL", "timePeriod": "REMAINING", "service": stc}],
                    "coInsurance": [{"percent": "0.2", "insuranceType": "MEDICARE_PART_B",
                        "coverageLevel": "INDIVIDUAL", "timePeriod": "VISIT", "service": stc}],
                }}]}

    rejection = {"outcome": "payer_error", "payload": {"payerId": "CMS", "errors": [
        {"code": "73", "location": "SUBSCRIBER", "followupAction": "Please Correct and Resubmit"}]}}

    supplement = {"stediId": "12345", "displayName": "Example Supplement"}
    supplement_scenario = case in {"standard_f", "standard_g"}

    async def cms(body):
        calls.append(body)
        if body["payerId"] == supplement["stediId"]:
            assert body["subscriber"]["memberId"] == "SUPPLEMENT123"
            return {"outcome": "complete", "payload": {
                "id": "ec_synthetic-secondary", "payerId": supplement["stediId"], "provider": {"npi": context["rendering_npi"]},
                "subscriber": {**member, "memberId": "SUPPLEMENT123"},
                "plans": [{"name": f"Standard Medigap Plan {case[-1].upper()}", "benefits": {"statuses": [
                    {"status": "ACTIVE_COVERAGE", "service": {"system": "STC", "value": "30"}}]}}]}}

        if not body["subscriber"].get("name"):
            return rejection
        assert body["payerId"] == payer["stediId"]
        assert body["provider"]["npi"] == context["billing_npi"]
        name = body["subscriber"]["name"]["person"]
        assert body["subscriber"]["memberId"] == mbi and name["lastName"] == "Example"
        if case == "surname" and name.get("firstName") == "Pat":
            return rejection
        category = body["encounter"]["services"][0]["value"]
        fresh = {**member, "name": {"person": {"firstName": "Patrick", "lastName": "Example"}}} if case == "surname" else member
        payload = medicare_271(category, "25", day, fresh)
        if case == "qmb":
            payload["plans"][0]["benefits"]["statuses"].append({
                "status": "ACTIVE_COVERAGE", "insuranceType": "QUALIFIED_MEDICARE_BENEFICIARY",
                "service": {"system": "STC", "value": "30"}})
        if case in {"secondary", "expired_secondary"} or supplement_scenario:
            payload["plans"][0]["benefits"]["otherOrAdditionalPayer"] = [{
                "insuranceType": "MEDICARE_PART_B", "service": {"system": "STC", "value": "30"},
                "relatedEntities": [{"type": "SECONDARY_PAYER", "name": {"organization": "Example Supplement"}}]}]
            if case == "expired_secondary":
                payload["plans"][0]["benefits"]["otherOrAdditionalPayer"][0]["dates"] = {
                    "coordinationOfBenefits": {"start": "2025-01-01", "end": "2025-12-31"}}
        return {"outcome": "complete", "payload": payload}

    documents = {}
    records = []
    if case != "new":
        for index, subscriber in enumerate([member, {**member, "name": {"person": {
                "firstName": "Different", "lastName": "Example"}}}] if case == "conflict" else [member]):
            case_id = f"synthetic-case-{index}"
            key = f"{object_store.S3_PREFIX}/staff-insurance/{hashlib.sha256(legacy.encode()).hexdigest()}/{case_id}/source.bin"
            raw = json.dumps(medicare_271("30", "500", older, subscriber)).encode()
            documents[key] = raw
            records.append({"practice_id": legacy, "id": case_id, "object_key": key,
                            "digest": "bad-digest" if case == "corrupt" else hashlib.sha256(raw).hexdigest()})

    def stored(scope, member_id, patient_dob):
        assert scope == [legacy, practice_id] and member_id == mbi.lower() and patient_dob == dob
        return records

    ecw = prebooking_identity.prebooking_ecw
    monkeypatch.setattr(ecw, "_linked_patient", lambda *_: None)
    monkeypatch.setattr(ecw.ecw_backend, "configured", lambda: True)
    monkeypatch.setattr(ecw.ecw_backend, "settings", lambda: ("synthetic", "https://ecw.invalid"))
    monkeypatch.setattr(ecw.ecw_backend, "_access_token", AsyncMock(return_value="token"))

    async def ecw_search(client, issuer, token, resource, params, **options):
        if resource == "Encounter":
            assert ("patient", "synthetic-chart") in params and ("date", f"lt{day}") in params
            return []  # verified chart has no prior completed office encounter in scope
        if resource == "Patient" and options.get("max_rows"):
            assert params["birthdate"] == dob
            return []
        if resource == "Patient":
            assert params["birthdate"] == dob and params["family"] == "Example"
            if params["given"] != "Pat":
                return []
            return [{"id": "synthetic-chart", "birthDate": dob, "name": [{"given": ["Pat"], "family": "Example"}]}]
        assert resource == "Coverage" and params == {"patient": "synthetic-chart"}
        rows = [{"id": "synthetic-coverage", "status": "active", "subscriberId": mbi, "order": 1,
                 "beneficiary": {"reference": "Patient/synthetic-chart"},
                 "subscriber": {"reference": "Patient/synthetic-chart"},
                 "relationship": {"coding": [{"code": "self"}]}, "payor": [{"display": "Medicare of Texas"}]}]
        if supplement_scenario:
            rows.append({**rows[0], "id": "synthetic-supplement", "subscriberId": "SUPPLEMENT123",
                         "order": 2, "payor": [{"display": supplement["displayName"]}]})
        return rows

    monkeypatch.setattr(ecw.ecw_backend, "_search", AsyncMock(side_effect=ecw_search))
    monkeypatch.setattr(prebooking_identity.store, "historical_responses", stored)
    monkeypatch.setattr(prebooking_identity.store, "intake_candidates", lambda *_: [])
    monkeypatch.setattr(prebooking_identity.store, "chart_candidates", lambda *_: [])
    from app.insurance import prebooking_card_evidence
    monkeypatch.setattr(prebooking_card_evidence, "_stored_card_patients", lambda *_: [])
    monkeypatch.setattr(object_store, "get_object_bytes", documents.__getitem__)
    monkeypatch.setattr(staff, "require_staff", AsyncMock(return_value={
        "practice_id": practice_id, "practice_name": PROVIDER["name"]}))
    monkeypatch.setattr(staff_prebooking.clinic_store, "get_for_practice", lambda *_: PROVIDER)
    monkeypatch.setattr(staff_prebooking.commercial_store, "list_networks", lambda *_: [context])
    monkeypatch.setattr(staff_prebooking.commercial_store, "list_connections", lambda *_: [])
    monkeypatch.setattr(api.staff_store, "list_library", lambda *_: [])
    monkeypatch.setattr(api.network_participation, "nmct_library_contract", lambda *_: None)
    monkeypatch.setattr(pricing.library_network_exclusions, "applicable_exclusion", lambda *_: None)
    monkeypatch.setattr(pricing, "apply_nmct_product_attestation", lambda *_: False)
    monkeypatch.setattr(staff_prebooking.provider_specialty, "lookup", AsyncMock(return_value={}))
    monkeypatch.setattr(staff_prebooking, "_today", lambda: day)
    monkeypatch.setattr(staff_prebooking.stedi_financial, "credentials", lambda *_: "synthetic-key")
    monkeypatch.setattr(stedi_payers, "search_payer", AsyncMock(
        side_effect=lambda name, *_args, **_kwargs: supplement if name == supplement["displayName"] else payer))
    monkeypatch.setattr(staff_prebooking.prebooking_recovery, "discover", AsyncMock(return_value=None))
    monkeypatch.setattr(staff_prebooking.prebooking_recovery.prebooking_agent, "_choose", lambda *_: "medicare_surname_inquiry")
    from app.insurance import prebooking_runtime
    def choose_historical_first(messages, names):
        selected = names[0]
        choices = prebooking_runtime._tool_options(messages).get(selected, {})
        return {"stopReason": "tool_use", "output": {"message": {"content": [{"toolUse": {
            "toolUseId": "synthetic_choice", "name": selected,
            "input": {key: values[0] for key, values in choices.items()}}}]}}}
    monkeypatch.setattr(prebooking_runtime, "_converse", choose_historical_first)

    monkeypatch.setattr(stedi_payers, "eligibility_enrolled", AsyncMock(return_value=True))
    monkeypatch.setattr(stedi.Client, "check", AsyncMock(side_effect=cms))
    monkeypatch.setenv("STEDI_EXECUTION_MODE", "commercial_pilot")
    monkeypatch.setenv("STEDI_LIVE_ELIGIBILITY_ENABLED", "true")
    monkeypatch.setattr(medicare_fees, "estimate_rate", lambda code, modifiers, units, **scope: {
        "id": "synthetic-fee", "code": code, "modifier": "", "allowed_cents": 10000, "basis": "medicare_fee_schedule",
        "source_reference": "Synthetic approved fee", "effective_from": "2026-11-01", **scope})

    async def run():
        old = {**PERSON, "member_id": mbi, "birth_date": dob, "given_name": "", "family_name": ""}
        legacy_reply = await cms(prebooking.request_body(old, payer, PROVIDER))
        assert legacy_reply == rejection and prebooking.evaluate(rejection["payload"], old, day)["status"] == "payer_rejected"
        assert prebooking_requirements.missing(old, payer) == ("given_name", "family_name")
        calls.clear()
        app = FastAPI()
        app.include_router(staff.router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/api/staff/prebooking-estimate/check", headers={
                "Accept": "application/x-ndjson"}, json={"payer_id": "JDNSN", "birth_date": dob,
                    "member_id": "1ac2-de3-fg45", "visit_type": "new"})
            assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
            events = [json.loads(line) for line in response.text.splitlines()]
        assert events[0] == {"phase": "starting_agent"}
        assert {"phase": "searching_records"} in events
        assert {"phase": "retrieving_identity"} in events
        result = PrebookingEstimateResponse.model_validate(events[-1]["result"])
        if case in {"new", "conflict", "corrupt"}:
            assert not calls and result.patient_given_name == "" and result.offer_patient_card
            assert result.eligibility_verification == "unverified"
            assert result.collection.decision == "hold" and result.collection.amount_cents == 0
            assert result.collection.estimated_patient_responsibility_cents is None
        else:
            assert calls and all(body["subscriber"].get("name") for body in calls)
            assert result.patient_registration.member_id == mbi
            assert result.eligibility_verification == "verified_active"
            assert [call.args[3] for call in ecw.ecw_backend._search.await_args_list if call.args[3] != "Encounter"] == ["Patient", "Coverage"]
            if case == "qmb":
                assert result.collection.amount_cents == 0 and result.collection.decision == "protected"
            elif case in {"secondary", "unassigned"}:
                assert result.collection.amount_cents == 0 and result.collection.decision == "deferred"
                assert result.collection.estimated_patient_responsibility_cents == (4000 if case == "unassigned" else None)
            elif supplement_scenario:
                residual = 2500 if case == "standard_g" else 0
                assert result.coordination_status == "secondary_terms_verified"
                assert result.secondary_evidence["check_id"] == "ec_synthetic-secondary"
                assert result.secondary_evidence["evidence_ids"] == ["plans[0].benefits.statuses[0]"]
                assert result.collection.amount_cents == residual
                assert result.collection.estimated_patient_responsibility_cents == residual
                assert result.collection.secondary_share_cents == 4000 - residual
                assert result.allowed_total_cents == result.plan_total_cents + residual == 10000
                assert any(request["payerId"] == supplement["stediId"] for request in calls)
            else:
                assert result.collection.amount_cents == 4000, (result.collection, result.patient_max_cents, result.benefits)
                assert result.collection.estimated_patient_responsibility_cents == 4000
                if case == "surname":
                    assert result.patient_given_name == "Patrick"
                    assert [body["subscriber"]["name"]["person"].get("firstName") for body in calls] == [
                        "Pat", None, "Patrick",
                    ]

    asyncio.run(run())


def test_named_bluecard_home_product_uses_exact_local_fee_only_with_bound_card_and_agreement():
    from app.insurance.group_contract_support import prebooking_pricing_source
    source = {"prebooking": True, "payer_plan_bound": True, "plan": "Employer Heritage HDHP",
              "payer_plan_names": ["Employer Heritage HDHP"]}
    evidence = {"decision": "in_network_contract_supported", "document_id": "signed-document",
                "document_sha256": "verified-digest", "product": source["plan"],
                "network_name": "Local PPO Network", "contract_plan_matcher": "Local PPO rate",
                "product_network_source": "signed_bluecard_agreement", "bluecard_clause_source": "Page 2",
                "home_plan_evidence_path": "plans[0].relatedEntities[0]", "verified_card_network": "BlueCard PPO"}
    assert prebooking_pricing_source(source, evidence)["plan"] == "Local PPO rate"
    for missing in ("verified_card_network", "document_sha256", "bluecard_clause_source", "home_plan_evidence_path"):
        assert prebooking_pricing_source(source, {**evidence, missing: None})["plan"] == source["plan"]
    assert prebooking_pricing_source({**source, "payer_plan_bound": False}, evidence)["plan"] == source["plan"]
    assert prebooking_pricing_source({**source, "payer_plan_names": ["Other plan"]}, evidence)["plan"] == source["plan"]


def test_annual_limit_disclosure_names_actual_conflicting_scope_and_confirmed_balance():
    from app.insurance import prebooking_benefit_review

    def option(identifier, tier, amount, level="INDIVIDUAL"):
        return {"id": identifier, "kind": "out_of_pocket", "service_type_code": "30",
                "coverage_level": level, "network": tier, "time_period": "CALENDAR_YEAR", "amount_cents": amount}

    terms = {"oop_annual_conflict_ids": ["combined", "network", "primary:zero"],
             "oop_remaining_cents": 732810, "network_status": "in_network",
             "reported_options": [option("combined", "IN_AND_OUT_OF_NETWORK", 1390000),
                                  option("network", "IN_NETWORK", 850000),
                                  option("primary:zero", "IN_AND_OUT_OF_NETWORK", 0),
                                  option("family", "IN_AND_OUT_OF_NETWORK", 12345, "FAMILY")]}
    issue = "The payer returned a conflicting annual individual out-of-pocket maximum across benefit network tiers, effective periods. Match the applicable dates with the payer."
    explanation = prebooking_benefit_review.annual_limit_disclosure(issue, terms)
    assert "combined in/out-of-network $0.00 (general check) vs $13,900.00 (service check)" in explanation
    assert "in-network $8,500.00" in explanation
    assert "$7,328.10 supports the office copay" in explanation
    assert "$123.45" not in explanation
    generic = "The insurer did not return enough applicable benefit terms to calculate the patient share."
    assert prebooking_benefit_review.display_estimate_issues([generic, explanation], ["clinic_rate"]) == [explanation]
    assert prebooking_benefit_review.display_estimate_issues([generic, explanation], ["deductible"]) == [generic, explanation]
