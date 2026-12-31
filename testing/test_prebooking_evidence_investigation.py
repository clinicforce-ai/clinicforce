"""Regressions for precise recovery arguments and scoped benefit evidence."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from unittest.mock import patch

import pytest

from app.insurance import prebooking, prebooking_271, prebooking_agent, prebooking_evidence, prebooking_runtime
from app.insurance import prebooking_public_plans, prebooking_plan_identity
from app.insurance.stedi_benefits.accumulator_evidence import balance


def test_raw_reconciliation_distinguishes_facility_and_repeated_services(monkeypatch):
    def structured(amount, message):
        return {"coverageLevel": "INDIVIDUAL", "network": {"indicator": "IN_NETWORK"},
                "service": {"system": "STC", "value": "73"}, "amount": amount,
                "timePeriod": "VISIT", "messages": [message]}

    office, hospital = "PHYSICIAN OFFICE RADIOLOGY SPECIALIST", "OUTPATIENT HOSPITAL RADIOLOGY"
    payload = {"plans": [{"name": "Example Medical", "benefits": {
        "coPayment": [structured("40", office), structured("130", hospital)]}}]}
    raw = [{"code": "B", "coverageLevelCode": "IND", "inPlanNetworkIndicatorCode": "Y",
            "serviceTypeCodes": ["73"], "timeQualifierCode": "27", "benefitAmount": amount,
            "messages": [message], "evidence_path": f"x12:EB:{index}"}
           for index, (amount, message) in enumerate([("40", office), ("130", hospital)])]
    monkeypatch.setattr(prebooking_271, "_raw_rows", lambda *_: raw)
    assert prebooking_271.recover(payload, {}, "1234567893") is None
    conflicting = deepcopy(payload)
    conflicting["plans"][0]["benefits"]["coPayment"][0]["amount"] = "35"
    result = prebooking_271.recover(conflicting, {}, "1234567893")
    assert len(result["_prebooking_raw_conflicts"]) == 1
    assert result["_prebooking_raw_conflicts"][0]["messages"] == [office]


@pytest.mark.parametrize("reason, expected", [
    ("CPT 95886 and CPT 95911", {"95886", "95911"}),
    ("95886, 95911 plus separate office visit", {"95886", "95911", "99204"}),
    ("CPT 70551", {"70551"}),
    ("new patient", {"99204"}),
])
def test_explicit_procedure_planning(reason, expected):
    result = prebooking.plan(reason, "new", {"groups": []})
    assert {row["code"] for group in result["groups"] for row in group["codes"]
            if row["selected_by_default"]} == expected


def test_agent_validates_structured_tool_arguments_and_records_actual_choice(monkeypatch):
    execution = prebooking_runtime.Execution({})
    def converse(messages, names):
        assert names == ["targeted_service_inquiry"]
        assert prebooking_runtime._tool_options(messages)["targeted_service_inquiry"] == {
            "line": ["95886:0", "95911:0"]}
        return {"stopReason": "tool_use", "output": {"message": {"content": [
            {"toolUse": {"toolUseId": "choice1", "name": names[0], "input": {"line": "95911:0"}}}]}}}
    monkeypatch.setattr(prebooking_runtime, "_converse", converse)
    options = {"targeted_service_inquiry": {"line": ["95886:0", "95911:0"]}}
    assert asyncio.run(execution.select(["targeted_service_inquiry"], {"tool_inputs": options})) == (
        "targeted_service_inquiry", "choice1")
    assert execution.arguments == {"line": "95911:0"}
    assert not prebooking_runtime.valid_input("targeted_service_inquiry", {"line": "99204:0"}, options)
    assert not prebooking_runtime.valid_input("targeted_service_inquiry", {"member_id": "untrusted"}, options)


@pytest.mark.parametrize("oop, deductible, period, expected", [
    (100000, 0, "SERVICE", True),
    (1000, 0, "SERVICE", False),
    (100000, 10000, "SERVICE", False),
    (100000, 0, "VISIT", False),
    (0, 50000, "VISIT", True),
])
def test_independent_partial_line_requires_proven_balance_bound(oop, deductible, period, expected):
    preceding = [{"allowed_cents": 20000, "calculation": None, "benefits": {}}]
    line = {"allowed_cents": 10000}
    terms = {"network_status": "in_network", "oop_remaining_cents": oop,
             "deductible_remaining_cents": deductible, "deductible_applies": True,
             "cost_share_sequence": "deductible_first", "copay_cents": 500,
             "copay_period": period}
    assert prebooking_evidence.independent_after_unresolved(line, terms, preceding, 0, 0) is expected


def test_public_lookup_does_not_accept_an_arbitrary_url_or_query():
    assert prebooking_public_plans._allowed("https://www.cms.gov/files/zip/pbp-benefits-2026.zip", ("cms.gov",))
    assert not prebooking_public_plans._allowed("https://cms.gov.attacker.invalid/file", ("cms.gov",))
    assert not prebooking_public_plans._allowed("https://www.cms.gov/?member=unsafe", ("cms.gov",))
    assert not prebooking_public_plans._allowed("https://127.0.0.1/", ("cms.gov",))
    assert prebooking_plan_identity.cms_plan_id("H1234-012") == "H1234-012"
    assert prebooking_plan_identity.cms_plan_id("H1234-012-001") == "H1234-012-001"


def test_plan_document_diagnostic_setting_extraction():
    pages = ["Outpatient diagnostic tests and therapeutic services\nIn-Network:\n"
             "Diagnostic Procedures and Tests\n$0 copayment\n– PCP's Office\n"
             "$40 copayment\n– Specialist's Office\n$175 copayment\n– Outpatient Hospital\n"
             "Advanced Imaging Services\n$200 copayment\n– Specialist's Office"]
    assert prebooking_public_plans._diagnostic_office_copay(pages) == (4000, 1)
    assert prebooking_public_plans._diagnostic_office_copay([*pages, pages[0].replace("$40", "$35")]) is None


def test_parallel_tool_proposals_are_reassessed_after_first_valid_action(monkeypatch):
    execution = prebooking_runtime.Execution({})
    monkeypatch.setattr(prebooking_runtime, "_converse", lambda *_: {
        "stopReason": "tool_use", "output": {"message": {"content": [
            {"toolUse": {"toolUseId": "chosen", "name": "discover_plan_identity", "input": {}}},
            {"toolUse": {"toolUseId": "later", "name": "targeted_service_inquiry", "input": {"line": "95886:0"}}},
        ]}}})
    selected, ref = asyncio.run(execution.select(
        ["targeted_service_inquiry", "discover_plan_identity"],
        {"tool_inputs": {"targeted_service_inquiry": {"line": ["95886:0"]}}}))
    assert selected == "discover_plan_identity"
    execution.record(ref, "matched", {"plan_identifier_available": True})
    results = [block["toolResult"] for block in execution.history[-1]["content"]]
    assert results[0]["content"][0]["json"]["outcome"] == "matched"
    assert results[1]["content"][0]["json"]["outcome"] == "deferred_pending_reassessment"


def test_card_plan_discovery_requires_two_visible_exact_matches(monkeypatch):
    from app.insurance import v1_sources
    text = "Example Health\nTest A Patient\nMember ID: X1Y2Z3A4\nCMS H1234001\n"
    monkeypatch.setattr(v1_sources, "read_pages", lambda *_args, **_kwargs: [(1, text)])
    details = {"given_name": "Test", "family_name": "Patient", "member_id": "X1Y2Z3A4", "birth_date": "1980-01-01"}
    result = prebooking_plan_identity._visible_plan([b"example"], details, {"displayName": "Example Health"})
    assert result["cms_plan_id"] == "H1234-001"
    details["member_id"] = "X1Y2Z3A5"
    assert prebooking_plan_identity._visible_plan([b"example"], details, {"displayName": "Example Health"})["status"] == "card_visible_plan_unverified"


def test_bound_document_rule_is_source_scoped():
    from app.insurance import prebooking_document_rules
    document = {"status": "read", "sha256": "a" * 64, "cover": "2026 Example Medical Plan Group GR123 1/1/2026 - 12/31/2026",
                "passages": [{"page": 2, "text": "In-network specialist office visits $35 copay per visit, deductible does not apply."}]}
    payload = {"plans": [{"name": "Example Medical Plan", "groupNumber": "GR123"}]}
    # The exact product identifier is a separate guard from the passage's financial terms.
    assert prebooking_document_rules._bound(document, {"names": ["Example Medical Plan"], "group_number": "GR123"}, None, "2026-12-17")
    rule = prebooking_document_rules._explicit_rule(document["passages"][0]["text"])
    assert rule["copay_cents"] == 3500 and rule["deductible_applies"] is False
    assert rule["network"] == "in_network" and rule["period"] == "VISIT"
    assert not prebooking_document_rules._bound(document, {"names": ["Example Medical Plan"], "group_number": "OTHER"}, None, "2026-12-17")
    assert prebooking_document_rules._explicit_rule("In-network specialist visits $35 copay or $50 copay per visit, deductible waived.") is None


def test_public_program_sbc_resolves_family_deductible_without_inventing_individual_balance():
    from app.insurance import commercial, prebooking_document_rules, prebooking_public_programs, visit_estimate
    from app.insurance.prebooking_document_recovery import DocumentRecovery

    day = "2026-12-17"
    payer = {"stediId": "84980", "displayName": "Blue Cross Blue Shield of Texas"}

    def row(kind, stc, amount, period, level="IND"):
        return {"code": kind, "serviceTypeCodes": [stc], "coverageLevelCode": level,
                "inPlanNetworkIndicatorCode": "Y", "benefitAmount" if kind != "A" else "benefitPercent": amount,
                "timeQualifierCode": period, "placesOfService": [{"code": "11"}]}

    payload = {"payerId": "84980", "subscriber": {"memberId": "T3XSYNTHETIC000", "groupNumber": "485000"},
               "plans": [{"name": "Generic Eligible Medical Plan"}],
               "benefitsInformation": [row("1", "30", "", ""), row("1", "73", "", ""),
                   row("C", "30", "3400", "23", "FAM"), row("C", "30", "0", "29", "FAM"),
                   row("G", "30", "5650", "23"), row("G", "30", "5441.75", "29"),
                   row("G", "30", "11300", "23", "FAM"), row("G", "30", "5441.75", "29", "FAM"),
                   row("A", "73", "0.20", "27")]}
    catalog = prebooking_public_programs.documents(payload, payer, day)
    document, = catalog.values()
    cover = ("Summary of Benefits and Coverage: Coverage Period: 01/01/2026 – 12/31/2026 TRS Care: Standard Plan. "
             "What is the overall deductible? In-Network: $1,700 Individual / $3,400 Family "
             "Out-of-Network: $3,400 Individual / $6,800 Family. The overall family deductible must be met before the plan begins to pay. "
             "Are there services covered before you meet your deductible? Yes. "
             "Are there other deductibles for specific services? No. "
             "What is the out-of-pocket limit for this plan? In-Network: $5,650 Individual / $11,300 Family. "
             "They have to meet their own out-of-pocket limits until the overall family out-of-pocket limit has been met. "
             "What is not included in the out-of-pocket limit?")
    document = {**document, "status": "read", "sha256": "a" * 64, "cover": cover, "first_page": cover}
    lines = [{"code": code, "id": code, "units": 1, "modifiers": []} for code in ("95908", "95885")]
    rates = [{"code": code, "allowed_cents": amount, "basis": "bcbstx_rate_fallback", "modifier": "", "id": code}
             for code, amount in (("95908", 10511), ("95885", 5701))]
    recovery = DocumentRecovery("synthetic", payer, payload, day)
    recovery.results = {"public:program_0:deductible:general": document}
    rules = recovery.validated_rules(payload, None, lines, {"roles": ["Neurology"]}, "11", "in_network")
    assert {rule["accumulator"] for rule in rules.values()} == {"deductible", "oop"}
    for handle, rule in rules.items():
        assert rule["sources"][0]["identity_sources"] and rule["annual_evidence_ids"]
        payload = recovery.select_rule(handle, payload)
    terms = commercial.normalize_stedi_271(payload, "30", True, service_date=day)
    terms.update(network_status="in_network", network_source="clinic_library_contract")
    result = visit_estimate.price_lines(lines, rates, terms,
        {"prospective_accumulators": True, "cost_share": "payer_returned", "place_of_service": "11",
         "provider_specialties": ["Neurology"], "nmct_visit_copay": True}, payload=payload, service_date=day)
    assert result["complete"] is True
    assert result["patient_min_cents"] == 3242
    assert [item["calculation"]["patient_cents"] for item in result["lines"]] == [2102, 1140]
    false_group = {**payload, "subscriber": {**payload["subscriber"], "groupNumber": "OTHER"}}
    false_prefix = {**payload, "subscriber": {**payload["subscriber"], "memberId": "OTHER"}}
    assert not prebooking_public_programs.documents(false_group, payer, day)
    assert not prebooking_public_programs.documents(false_prefix, payer, day)
    assert not prebooking_public_programs.documents(payload, payer, "2027-01-01")
    assert not prebooking_document_rules.candidates({"doc": document}, false_group, None, day, lines, {}, "11")
    assert not prebooking_document_rules.candidates({"doc": document}, false_prefix, None, day, lines, {}, "11")
    assert not prebooking_document_rules.candidates({"doc": document}, {**payload, "payerId": "OTHER"}, None, day, lines, {}, "11")
    assert not prebooking_document_rules.candidates({"doc": document}, payload, None, day, lines, {}, "22")
    changed = {**document, "first_page": cover.replace("$3,400 Family", "$5,400 Family", 1)}
    mismatched = prebooking_document_rules.candidates({"doc": changed}, payload, None, day, lines, {}, "11")
    assert not any(rule.get("accumulator") == "deductible" for rule in mismatched.values())


@pytest.mark.parametrize("include_office, expected", [(False, 30499), (True, 34499)])
def test_exact_plan_rules_and_shared_deductible_reconcile_multiple_lines(include_office, expected):
    from app.insurance import commercial, visit_estimate

    def row(kind, stc, amount, period, messages=()):
        return {"code": kind, "serviceTypeCodes": [stc], "coverageLevelCode": "IND",
                "inPlanNetworkIndicatorCode": "Y", "benefitAmount": amount,
                "timeQualifierCode": period, "messages": list(messages)}

    payload = {"payerId": "TEST", "plans": [{"name": "Synthetic Medical"}],
               "subscriber": {"memberId": "SYNTHETIC", "dateOfBirth": "1980-01-01",
                              "name": {"person": {"firstName": "Test", "lastName": "Patient"}}},
               "benefitsInformation": [{"code": "1", "serviceTypeCodes": ["30", "73", "98"],
                                       "coverageLevelCode": "IND", "inPlanNetworkIndicatorCode": "Y"},
                                       row("C", "30", "425", "23"), row("C", "30", "327.03", "29"),
                                       row("G", "30", "8300", "23"), row("G", "30", "7901.36", "29"),
                                       row("B", "98", "40", "27", ["PHYSICIAN OFFICE VISIT SPECIALIST"]),
                                       row("C", "98", "0", "23", ["PHYSICIAN OFFICE VISIT SPECIALIST"])]}
    payload["_prebooking_plan_research"] = {"status": "rules_recovered", "year": "2026",
        "annual_deductible_cents": 42500, "sources": [{"url": "https://www.cms.gov/example", "sha256": "synthetic"}],
        "rules": {
            "diagnostic_office": {"copay_cents": 4000, "coinsurance_percent": "0",
                "deductible_applies": True, "period": "VISIT", "cost_share_sequence": "deductible_first"},
            "specialist_office": {"copay_cents": 4000, "coinsurance_percent": "0",
                "deductible_applies": False, "period": "VISIT"}}}
    terms = commercial.normalize_stedi_271(payload, "30", True, service_date="2026-12-17")
    terms.update(network_status="in_network", network_source="clinic_contract")
    fees = [("95886", 9497), ("95911", 21002)] + ([("99204", 17147)] if include_office else [])
    lines = [{"code": code, "id": code + ":0", "units": 1, "modifiers": []} for code, _ in fees]
    rates = [{"code": code, "allowed_cents": amount, "basis": "payer_fee_schedule",
              "modifier": "", "id": code} for code, amount in fees]
    rules = {"prospective_accumulators": True, "cost_share": "payer_returned", "place_of_service": "11",
             "provider_specialties": ["Neurology"], "nmct_visit_copay": True}
    result = visit_estimate.price_lines(lines, rates, terms, rules, payload=payload, service_date="2026-12-17")
    assert result["complete"] is True
    assert result["patient_min_cents"] == result["patient_max_cents"] == expected
    assert sum(line["calculation"]["charged_deductible_cents"] for line in result["lines"]) == 30499
    assert sum(line["calculation"]["charged_copay_cents"] for line in result["lines"]) == (4000 if include_office else 0)


def test_medicare_advantage_missing_rate_can_use_approved_benchmark(monkeypatch):
    from app.api.routers import commercial_estimator  # Initialize the normal estimate entry point.
    from app.api.routers.commercial_flow import commercial_previsit_rate_fallback as fallback
    from app.insurance import prebooking_reference_pricing as refs

    monkeypatch.setattr(fallback, "_attach_temporary_blue_cross_rates", lambda *_: None)
    monkeypatch.setattr(refs.network_participation, "is_nmct_practice", lambda *_: True)
    monkeypatch.setattr(refs.medicare_fees, "benchmark", lambda *_: {
        "allowed_cents": 12345, "source_reference": "Approved synthetic Medicare benchmark"})
    selected = [{"id": "99204:0", "code": "99204", "units": 1, "modifiers": []}]
    rates = []
    fallback.apply_missing_commercial_rates(selected, rates, {"provider_npi_conflict": False}, [],
        {"network_status": "in_network", "original_medicare": False},
        {"prebooking": True, "payer_plan_bound": True},
        {"service_date": "2026-12-17", "place_of_service": "11"}, "example", "Example MA", True)
    assert rates[0]["allowed_cents"] == 12345
    assert rates[0]["basis"] == "medicare_fee_benchmark"


@pytest.mark.parametrize("level,raw_level", [("EMPLOYEE_AND_CHILDREN", "ECH"), ("EMPLOYEE_ONLY", "EMP"), ("EMPLOYEE_AND_SPOUSE", "ESP")])
def test_raw_reconciliation_canonicalizes_household_coverage_codes(monkeypatch, level, raw_level):
    office = {"coverageLevel": level, "network": {"indicator": "IN_NETWORK"},
              "service": {"system": "STC", "value": "98"}, "amount": "25",
              "placesOfService": [{"code": "11"}], "messages": ["Specialist Visit or Evaluation"]}
    payload = {"plans": [{"name": "Example Medical", "benefits": {"coPayment": [office]}}]}
    raw = {"code": "B", "coverageLevelCode": raw_level, "inPlanNetworkIndicatorCode": "Y",
           "serviceTypeCodes": ["98"], "benefitAmount": "25", "placesOfService": [{"code": "11"}],
           "messages": office["messages"], "evidence_path": "x12:EB:42"}
    monkeypatch.setattr(prebooking_271, "_raw_rows", lambda *_: [raw])
    assert prebooking_271.recover(payload, {}, "1234567893") is None
    office["amount"] = "20"
    assert prebooking_271.recover(payload, {}, "1234567893")["_prebooking_raw_conflicts"][0]["benefitAmount"] == "25"


def test_role_and_pos_select_in_person_specialist_schedule_across_payers():
    from app.insurance import commercial
    common = {"coverageLevel": "EMPLOYEE_AND_CHILDREN", "network": {"indicator": "IN_NETWORK"},
              "service": {"system": "STC", "value": "98"}}
    def row(amount, labels, pos=False):
        return {**common, "amount": str(amount), "messages": labels,
                **({"placesOfService": [{"code": "11"}]} if pos else {})}
    payload = {"payerId": "generic", "plans": [{"name": "Example Medical", "benefits": {"coPayment": [
        row(25, ["Specialist Visit or Evaluation"], True), row(15, ["Primary Care Visit or Evaluation"], True),
        row(10, ["Walk-in Clinic"]), row(15, ["Telemedicine Primary Care"]), row(25, ["Telemedicine Specialist Visit"])
    ], "coInsurance": [{**common, "percent": "0", "messages": ["Specialist Visit or Evaluation", "Primary Care Visit or Evaluation"],
                         "placesOfService": [{"code": "11"}]}, {**common, "percent": "0", "messages": ["Telemedicine Specialist Visit", "Walk-in Clinic"]}]}}]}
    result = commercial.normalize_stedi_271(payload, "98", True, procedure_code="99214", office_visit=True,
                                           service_date="2026-12-17", place_of_service="11", provider_specialties=["Neurology"])
    assert result["copay_cents"] == 2500
    assert result["coinsurance_percent"] == "0"
    assert result["copay_id"] == "plans[0].benefits.coPayment[0]"


def test_explicit_remote_pos_reuses_provider_identity_without_office_contract():
    from app.insurance.prebooking_bootstrap import selected_context
    office = {"id": "office", "status": "verified", "rendering_npi": "1234567893", "billing_npi": "1234567893",
              "tin": "000000001", "location_id": "office", "place_of_service": "11", "evidence_reference": "office-contract"}
    result = selected_context([office], "office", "2026-12-18", "10")
    assert result["place_of_service"] == "10" and result["rendering_npi"] == office["rendering_npi"]
    assert "evidence_reference" not in result
    remote = {**office, "id": "remote", "place_of_service": "10", "evidence_reference": "remote-contract"}
    assert selected_context([office, remote], "office", "2026-12-18", "10") == remote
    assert selected_context([office], "unknown", "2026-12-18", "10") is None


def test_card_plan_ocr_unique_intersection_requires_both_bound_layouts(monkeypatch):
    from app.insurance import v1_sources
    text = "Example Health\nTest A Patient\nMember ID: X1Y2Z3A4\nCMS H1234001\n"
    monkeypatch.setattr(v1_sources, "read_pages", lambda *_args, **kwargs: [(1, text + (
        "H9876002\n" if kwargs.get("local_ocr_mode") == "11" else ""))])
    details = {"given_name": "Test", "family_name": "Patient", "member_id": "X1Y2Z3A4", "birth_date": "1980-01-01"}
    assert prebooking_plan_identity._visible_plan([b"example"], details, {"displayName": "Example Health"})["cms_plan_id"] == "H1234-001"


def test_general_accumulator_dedup_preserves_equal_amount_without_date_echo():
    from testing.test_prebooking_financial_agent import payer_response
    first, second = payer_response("30"), payer_response("98")
    row = {"coverageLevel": "INDIVIDUAL", "network": {"indicator": "IN_NETWORK"}, "service": {"system": "STC", "value": "30"},
           "timePeriod": "REMAINING", "amount": "4306.04"}
    first["plans"][0]["benefits"]["outOfPocket"] = [{**row, "dates": {"benefitBegin": "2026-01-01"}}]
    second["plans"][0]["benefits"]["outOfPocket"] = [row]
    assert prebooking_evidence.with_general_accumulators(first, second)["_prebooking_linked_rows"] == []
    row["amount"] = "3500"
    assert len(prebooking_evidence.with_general_accumulators(first, second)["_prebooking_linked_rows"]) == 1


def test_future_dated_scope_uses_payer_reported_period_when_echo_is_missing(monkeypatch):
    from app.insurance import prebooking_bootstrap
    from testing.test_prebooking_financial_agent import DAY, NPI, OFFICE, payer_response
    monkeypatch.setattr(prebooking_bootstrap, "today", lambda: DAY)
    payload = payer_response("98")
    payload["plans"][0]["dates"] = {"plan": {"start": "2026-07-01"}}
    for row in payload["plans"][0]["benefits"]["statuses"]:
        row.pop("dates", None)
    assert prebooking.confirmed_service_category(payload, "98", "2026-12-21", [{"code": "99214"}],
                                                {"npi": NPI, "roles": ["Neurology"]}, OFFICE, explicit_date=True)
    assert not prebooking.confirmed_service_category(payload, "98", "2027-01-01", [{"code": "99214"}],
                                                    {"npi": NPI, "roles": ["Neurology"]}, OFFICE, explicit_date=True)
    payload["subscriber"]["dates"] = {"service": {"start": DAY}}
    assert not prebooking.confirmed_service_category(payload, "98", "2026-12-21", [{"code": "99214"}],
                                                    {"npi": NPI, "roles": ["Neurology"]}, OFFICE, explicit_date=True)


def test_card_plan_third_layout_recovers_missing_second_layout(monkeypatch):
    from app.insurance import v1_sources
    base = "Example Health\nTest A Patient\nMember ID: X1Y2Z3A4\n"
    seen = []
    def read(*_args, **kwargs):
        mode = kwargs["local_ocr_mode"]
        seen.append(mode)
        return [(1, base + ("CMS H1234001\n" if mode != "11" else ""))]
    monkeypatch.setattr(v1_sources, "read_pages", read)
    details = {"given_name": "Test", "family_name": "Patient", "member_id": "X1Y2Z3A4", "birth_date": "1980-01-01"}
    assert prebooking_plan_identity._visible_plan([b"example"], details, {"displayName": "Example Health"})["cms_plan_id"] == "H1234-001"
    assert seen == ["6", "11", "3"]


def test_cpt_status_only_keeps_verified_category_copay(monkeypatch):
    from app.insurance import commercial, prebooking_bootstrap
    from testing.test_prebooking_financial_agent import DAY, NPI, PERSON, PAYER, payer_response
    monkeypatch.setattr(prebooking_bootstrap, "today", lambda: DAY)
    primary, category, fresh = payer_response("30"), payer_response("98"), payer_response("30")
    row = {"coverageLevel": "INDIVIDUAL", "network": {"indicator": "IN_NETWORK"}, "service": {"system": "STC", "value": "98"},
           "amount": "60", "timePeriod": "DAY", "placesOfService": [{"code": "11"}]}
    category["plans"][0]["benefits"]["coPayment"] = [row]
    category["plans"][0]["benefits"]["coInsurance"] = [{**row, "percent": "0"}]
    primary["_service_payloads"] = {"98": category}
    fresh["plans"][0]["benefits"]["statuses"].append({"status": "ACTIVE_COVERAGE", "service": {"system": "CPT", "value": "99213"},
                                                       "placesOfService": [{"code": "11"}]})
    bound = prebooking_evidence.bind_cpt({"outcome": "complete", "payload": fresh}, primary, PERSON, PAYER, NPI,
                                        DAY, {"code": "99213"}, "11")
    assert bound
    linked = prebooking_evidence.with_general_accumulators(primary, bound)
    terms = commercial.normalize_stedi_271(linked, "98", True, procedure_code="99213", place_of_service="11", service_date=DAY)
    assert terms["copay_cents"] == 6000 and terms["coinsurance_percent"] == "0"


def test_library_document_recovery_searches_all_current_scopes_once_and_preserves_new_topics(monkeypatch):
    import hashlib
    from app.insurance import prebooking_library
    from app.insurance.prebooking_document_recovery import DocumentRecovery

    content = b'approved document fixture'
    checksum = hashlib.sha256(content).hexdigest()
    pages = [{'text': '2026 Example Medical Plan Group GR123 1/1/2026 - 12/31/2026. '
                      'In-network specialist office visit $35 copay per visit, deductible waived. '
                      'For all covered medical services, in-network embedded individual out-of-pocket maximum.'}]
    reads = []
    monkeypatch.setattr(prebooking_library.staff_store, 'get_library', lambda *_: {
        'id': 'fixture', 'sha256': checksum, 'object_key': 'fixture',
        'extraction': {'sha256': checksum, 'version': prebooking_library.library_files.EXTRACTION_VERSION, 'pages': pages}})
    monkeypatch.setattr(prebooking_library.object_store, 'get_object_bytes', lambda key: reads.append(key) or content)
    payload = {'plans': [{'name': 'Example Medical Plan'}]}
    recovery = DocumentRecovery('fixture', {'displayName': 'Example Medical'}, payload, '2026-12-17')
    recovery.clinic = {'doc_0': {'id': 'fixture', 'kind': 'plan_matrix', 'sha256': checksum}}
    recovery.topics = ['cost_sharing', 'deductible']
    recovery.sections = ['general', 'specialist']
    asyncio.run(recovery.read('clinic'))
    assert reads == ['fixture']
    assert recovery.pending('clinic') == []
    result = next(iter(recovery.results.values()))
    assert len(result['searched_scopes']) == 4
    assert all('page' in passage and passage['page'] == 1 for passage in result['passages'])
    assert len(result['passages']) == len({passage['text'] for passage in result['passages']})
    assert any('$35 copay' in passage['text'] for passage in result['passages'])
    restored = DocumentRecovery('fixture', {'displayName': 'Example Medical'}, payload, '2026-12-17')
    restored.restore(recovery.snapshot())
    restored.topics, restored.sections = recovery.topics, recovery.sections
    assert restored.pending('clinic') == []
    restored.topics = ['out_of_pocket']
    assert restored.pending('clinic') == ['doc_0']
    asyncio.run(restored.read('clinic'))
    assert reads == ['fixture', 'fixture']
    assert restored.pending('clinic') == []


def test_runtime_retains_latest_tool_exchange_and_cumulative_evidence(monkeypatch):
    import json
    requests = []
    def converse(messages, names):
        requests.append(deepcopy(messages))
        return {"stopReason": "tool_use", "output": {"message": {"content": [{"toolUse": {
            "toolUseId": f"call_{len(requests)}", "name": names[0], "input": {}}}]}}}
    monkeypatch.setattr(prebooking_runtime, "_converse", converse)
    execution = prebooking_runtime.Execution({"workflow": "prebooking"})
    facts = {"evidence": []}
    for ordinal in range(4):
        _, ref = asyncio.run(execution.select(["discover_plan_identity"], facts))
        facts['evidence'].append(ordinal)
        execution.record(ref, "received", {"evidence": list(facts['evidence'])})
    assert [len(messages) for messages in requests] == [1, 3, 3, 3]
    last_result, latest_facts = requests[-1][-1]['content']
    assert last_result['toolResult']['toolUseId'] == 'call_3'
    assert last_result['toolResult']['content'][0]['json']['evidence'] == [0, 1, 2]
    assert json.loads(latest_facts['text'])['evidence'] == [0, 1, 2]


@pytest.mark.parametrize('eligibility_start,service_end,echo,expected', [
    ('2027-01-04', None, None, True),
    ('2026-01-04', None, None, False),
    ('2027-01-05', None, None, False),
    ('2027-01-04', '2027-01-03', None, False),
    ('2027-01-04', None, '2026-12-18', False),
])
def test_exact_payer_eligibility_date_is_valid_across_calendar_years(monkeypatch, eligibility_start, service_end, echo, expected):
    from app.insurance import prebooking_bootstrap
    from testing.test_prebooking_financial_agent import NPI, OFFICE, payer_response
    monkeypatch.setattr(prebooking_bootstrap, 'today', lambda: '2026-12-18')
    payload = payer_response('30')
    payload['subscriber']['dates'] = {'eligibility': {'start': eligibility_start}}
    if service_end:
        payload['subscriber']['dates']['eligibility']['end'] = service_end
    if echo:
        payload['subscriber']['dates']['service'] = {'start': echo}
    payload['plans'][0].pop('dates', None)
    for status in payload['plans'][0]['benefits']['statuses']:
        status.pop('dates', None)
        status['insuranceType'] = 'MEDICARE_PART_B'
    assert prebooking.confirmed_service_category(payload, '30', '2027-01-04', [{'code': '99213'}],
                                                {'npi': NPI, 'roles': ['Neurology']}, OFFICE,
                                                explicit_date=True) is expected


@pytest.mark.parametrize('office_status,expected', [('ACTIVE_COVERAGE', True), ('INACTIVE_COVERAGE', False), ('EXCLUDED', False), (None, False)])
@pytest.mark.parametrize('visit_day', ['2026-12-18', '2027-01-04'])
def test_hets_general_receipt_with_explicit_part_b_office_status_needs_no_repeat(monkeypatch, office_status, expected, visit_day):
    from app.insurance import prebooking_bootstrap
    from testing.test_prebooking_financial_agent import NPI, OFFICE, payer_response
    monkeypatch.setattr(prebooking_bootstrap, 'today', lambda: '2026-12-18')
    payload = payer_response('30')
    payload['payerId'] = 'CMS'
    payload['subscriber']['dates'] = {'eligibility': {'start': visit_day}}
    payload['plans'][0].pop('dates', None)
    active = {'service': {'system': 'STC', 'value': '30'}, 'insuranceType': 'MEDICARE_PART_B',
              'status': 'ACTIVE_COVERAGE'}
    benefits = payload['plans'][0]['benefits'] = {'statuses': [active]}
    if office_status:
        benefits['statuses'].append({**active, 'status': 'ACTIVE_COVERAGE' if office_status == 'EXCLUDED' else office_status, 'service': {'system': 'STC', 'value': '98'}})
    if office_status == 'EXCLUDED':
        benefits['nonCovered'] = [{'service': {'system': 'STC', 'value': '98'}, 'insuranceType': 'MEDICARE_PART_B'}]
    assert prebooking.explicit_service_benefits(payload, '98', visit_day, [{'code': '99213', 'units': 1}],
                                                {'npi': NPI, 'roles': ['Neurology']}, OFFICE) is expected


def test_original_medicare_future_financial_contact_names_actual_missing_terms():
    from app.insurance import prebooking_payer_call, network_participation
    result = {'collection': {'amount_cents': 0, 'decision': 'deferred'}, 'original_medicare': True,
              'financial_gaps': ['cost_sharing', 'deductible']}
    call = prebooking_payer_call.guidance(result, {'stediId': 'CMS', 'displayName': 'Medicare'},
        [{'code': '99213'}], '2027-01-04', practice_id=network_participation.NMCT_PRACTICE_ID, pos='11')
    assert call['phone'] == '1-855-252-8782'
    assert call['missing_information'] == ['cost_sharing', 'deductible']
    assert all('2027-01-04' in question and 'Part B' in question for question in call['questions'])
    assert not any('family' in question for question in call['questions'])
def test_collection_questions_search_contract_restrictions_and_exceptions_together():
    from app.insurance import prebooking_public_plans
    from app.insurance.prebooking_document_recovery import DocumentRecovery

    recovery = DocumentRecovery("synthetic-practice", {"displayName": "Example"}, {}, "2026-12-19")
    recovery.set_topics({"payer_cost_estimator", "cost_sharing"})
    assert "collection_authority" in recovery.topics
    recovery.clinic = {"doc_0": {"kind": "contract"}}
    assert "collection_authority" in recovery.tool_inputs()["search_library_document"]["topic"]
    contract = ("The provider shall not collect a deposit for a covered service. "
                "This provision does not prohibit collection of documented outstanding cost sharing "
                "under the applicable subscriber agreement. For deductible payments obtain the Explanation of Estimate.")
    hits = prebooking_public_plans.search_pages(["No relevant provision.", contract], "collection_authority")
    assert hits and hits[0]["page"] == 2
    assert "shall not collect a deposit" in hits[0]["text"]
    assert "outstanding cost sharing" in hits[0]["text"]
    assert "Explanation of Estimate" in hits[0]["text"]


def test_current_chart_plan_card_uses_shared_inspection_worker(monkeypatch):
    from unittest.mock import AsyncMock
    from app.insurance import ecw_backend, prebooking_ecw, v1_sources
    from app.api.routers.commercial_flow import commercial_previsit_card_hints

    details = {"given_name": "Test", "family_name": "Patient", "member_id": "X1Y2Z3A4", "birth_date": "1980-01-01"}
    policy = {"source": {"_patient_id": "example-chart"}, "member_id": details["member_id"]}
    cards = AsyncMock(return_value=[{"_content": b"example-card"}])
    monkeypatch.setattr(ecw_backend, "insurance_cards", cards)
    monkeypatch.setattr(commercial_previsit_card_hints, "_latest_ecw_card_set", lambda rows: rows)
    monkeypatch.setattr(prebooking_ecw, "_demographic_policy", AsyncMock(side_effect=AssertionError("already bound")))
    text = "Example Health\nTest A Patient\nMember ID: X1Y2Z3A4\nCMS H1234001\n"
    monkeypatch.setattr(v1_sources, "read_pages", lambda *_args, **_kwargs: [(1, text)])
    found = asyncio.run(prebooking_plan_identity.from_card("primary", details, {"displayName": "Example Health"},
                             "2026-12-21", policy))
    cards.assert_awaited_once_with("example-chart", include_bytes=True)
    assert found["cms_plan_id"] == "H1234-001"
    assert found["source"] == "ecw_card_visible"
    assert found["policy"] == policy


@pytest.mark.parametrize("period,amount,expected", [
    ("REMAINING", "50", 5000), ("YEAR_TO_DATE", "3950", 0), ("CALENDAR_YEAR", "3950", None),
])
def test_same_visit_medical_limit_survives_procedure_selection(period, amount, expected):
    from app.insurance import commercial
    from testing.test_prebooking_financial_agent import DAY, payer_response

    def limit(qualifier, value):
        return {"coverageLevel": "INDIVIDUAL", "network": {"indicator": "IN_NETWORK"},
                "service": {"system": "STC", "value": "30"}, "timePeriod": qualifier, "amount": value}

    primary, office, procedure = (payer_response(s) for s in ("30", "98", "99204"))
    primary["plans"][0]["benefits"]["outOfPocket"] = [limit("CALENDAR_YEAR", "3950")]
    office["plans"][0]["benefits"]["outOfPocket"] = [limit(period, amount)]
    primary["_service_payloads"] = {"98": office}
    linked = prebooking_evidence.with_general_accumulators(primary, procedure, DAY)
    rows = [r for r in commercial._stedi_entries(linked) if r.get("code") == "G"]
    assert balance(rows)["remaining_cents"] == expected

    office["subscriber"]["dates"] = {"service": {"start": "2026-12-16"}}
    linked = prebooking_evidence.with_general_accumulators(primary, procedure, DAY)
    assert balance([r for r in commercial._stedi_entries(linked) if r.get("code") == "G"])["remaining_cents"] is None


@pytest.mark.parametrize("case", ["matched", "wrong_member", "wrong_plan", "wrong_date", "wrong_provider", "conflict"])
def test_retained_balance_is_reused_only_for_the_bound_visit(monkeypatch, case):
    from app.insurance import prebooking_financial_tools as tools, prebooking_transaction_lookup as lookup
    from testing.test_prebooking_financial_agent import DAY, NPI, OFFICE, PAYER, PERSON, payer_response

    source, general = payer_response("98"), payer_response("30")
    general["plans"][0]["benefits"]["outOfPocket"] = [{
        "coverageLevel": "INDIVIDUAL", "network": {"indicator": "IN_NETWORK"},
        "service": {"system": "STC", "value": "30"}, "timePeriod": "REMAINING", "amount": "25"}]
    if case == "wrong_member":
        general["subscriber"]["memberId"] = "OTHER"
    if case == "wrong_plan":
        general["plans"][0]["name"] = "Other plan"
    if case == "wrong_provider":
        general["provider"]["npi"] = "OTHER"
    if case == "wrong_date":
        general["subscriber"]["dates"] = {"service": {"start": "2026-12-16"}}

    async def retained(client, body, **kwargs):
        assert kwargs["day"] == DAY
        if body["encounter"]["services"][0]["value"] == "30":
            return [general, source] if case == "conflict" else [general]
        return []

    monkeypatch.setattr(lookup, "retained_exact", retained)
    token = prebooking_runtime.current.set(prebooking_runtime.Execution({}, practice_id="example"))
    try:
        result = asyncio.run(tools.retained_balance(None, PERSON, PAYER, {"npi": NPI}, DAY,
            [{"code": "99204", "id": "visit"}], OFFICE, source, {"financial_gaps": ["out_of_pocket"]}, []))
    finally:
        prebooking_runtime.current.reset(token)
    assert ("30" in result.get("_service_payloads", {})) == (case == "matched")


def test_shared_stc_98_does_not_transfer_office_and_eeg_benefits():
    from app.insurance import commercial
    assert prebooking_evidence.inquiry_categories({"code": "95724"}) == {"98"}
    base = {"serviceTypeCodes": ["98"], "inPlanNetworkIndicatorCode": "Y"}
    office = {**base, "code": "B", "benefitAmount": "40", "timeQualifierCode": "27", "coverageLevelCode": "IND"}
    payload = {"benefitsInformation": [{**base, "code": "1", "serviceTypeCodes": ["30", "98"]}, office]}

    def terms(code):
        return commercial.normalize_stedi_271(payload, "98", True, procedure_code=code, place_of_service="11")

    assert terms("99204")["copay_cents"] == 4000
    assert terms("95724")["copay_cents"] is None
    assert terms("95724")["service_coverage_confirmed"] is not True
    payload["benefitsInformation"].append({**office, "benefitAmount": "20", "messages": ["Diagnostic EEG"]})
    assert terms("95724")["copay_cents"] == 2000
    assert terms("99204")["copay_cents"] == 4000


def test_authorization_only_cpt_preserves_category_terms_and_unknown_indicators(monkeypatch):
    from app.insurance import commercial, prebooking_bootstrap, stedi_cpt_authorization
    from testing.test_prebooking_financial_agent import DAY, NPI, PERSON, PAYER, payer_response
    monkeypatch.setattr(prebooking_bootstrap, "today", lambda: DAY)
    primary, category, fresh = payer_response("30"), payer_response("98"), payer_response("30")
    category["plans"][0]["benefits"]["coPayment"] = [
        {"service": {"system": "STC", "value": "98"}, "amount": "40", "timePeriod": "VISIT",
         "network": {"indicator": "IN_NETWORK"}, "coverageLevel": "INDIVIDUAL"}]
    primary["_service_payloads"] = {"98": category}
    row = {"code": "CB", "service": {"system": "CPT", "value": "99204"}, "authOrCertIndicator": "U",
           "inPlanNetworkIndicatorCode": "Y", "placesOfService": [{"code": "11"}]}
    fresh["benefitsInformation"] = [row]
    assert not stedi_cpt_authorization.authorization_only(fresh, "99204", "11", DAY)
    assert stedi_cpt_authorization.inquiry_facts(fresh)["99204"]["scope"] == "authorization_only"
    assert not stedi_cpt_authorization.inquiry_facts({**fresh, "benefitsInformation": [row, {**row, "code": "B"}]})
    row["authOrCertIndicator"] = "N"
    assert not stedi_cpt_authorization.authorization_only(fresh, "99204", "22", DAY)
    assert not stedi_cpt_authorization.authorization_only(fresh, "95724", "11", DAY)
    assert stedi_cpt_authorization.authorization_only(fresh, "99204", "11", DAY) == {"in_network": "not_required"}
    row["authOrCertIndicator"] = "Y"
    bound = prebooking_evidence.bind_cpt({"outcome": "complete", "payload": fresh}, primary, PERSON, PAYER, NPI,
                                        DAY, {"code": "99204"}, "11")
    assert bound["_prebooking_cpt_authorization"] == {"in_network": "required"}
    terms = commercial.normalize_stedi_271(bound, "98", True, procedure_code="99204", place_of_service="11", service_date=DAY)
    assert terms["copay_cents"] == 4000
    fresh["benefitsInformation"].append({**row, "authOrCertIndicator": "N"})
    assert not stedi_cpt_authorization.authorization_only(fresh, "99204", "11", DAY)
