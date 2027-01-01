import asyncio
from unittest.mock import AsyncMock

import pytest

from app.insurance import prebooking_claim_evidence as claims, prebooking_home_benefits as home
from app.insurance import prebooking_document_rules as rules, prebooking_published_terms as terms
from app.insurance.ecw import ecw_claims

DAY = "2026-12-31"
NAME = "Blue Cross and Blue Shield of Illinois"
PRODUCT = {"names": ["Example PPO"], "group_number": "G98765",
           "verification_payer": {"payer_id": "12345", "name": NAME}}
EVIDENCE = {"_prebooking_home_checks": {"line": {"status": "member_terms_unavailable", "code": "95724",
                                                 "plan": NAME, "home_payer": "ABC"}}}
LINE = {"id": "line", "code": "95724", "units": 1}


def test_home_plan_search_requires_verified_route_and_rejects_public_templates(monkeypatch):
    monkeypatch.setattr(home.commercial, "plan_details", lambda _: PRODUCT)
    monkeypatch.setattr(home.public, "_download", lambda *_: b'<body>General reference only<a href="/a.pdf">Example PPO</a></body>')
    assert home.research({}, DAY, ["95724"])[0]["status"] == "home_plan_unavailable"
    report, documents = home.research(EVIDENCE, DAY, ["95724"])
    assert report["status"] == "member_plan_document_required"
    assert report["candidate_count"] == 1 and not documents


@pytest.mark.parametrize("statement,applies", [("deductible waived", False), ("subject to the deductible", True)])
def test_exact_plan_rule_changes_only_applicability(monkeypatch, statement, applies):
    monkeypatch.setattr(home.commercial, "plan_details", lambda _: PRODUCT)
    monkeypatch.setattr(home.public, "_download", lambda *_: b'<a href="/a.pdf">Example PPO</a>')
    doc = {"status": "read", "sha256": "a" * 64, "cover": "Example PPO G98765 1/1/2026 to 12/31/2026",
           "passages": [{"page": 2, "text": "In-network office CPT 95724 " + statement}]}
    monkeypatch.setattr(home.public, "read_document", lambda *_: doc)
    report, documents = home.research(EVIDENCE, DAY, ["95724"])
    assert report["status"] == "home_plan_documents_matched"
    assert not rules._bound(doc, {**PRODUCT, "group_number": "G11111"}, None, DAY)
    assert not rules._bound(doc, PRODUCT, None, "2027-01-01")
    candidates = rules.candidates(documents, EVIDENCE, None, DAY, [LINE], {}, "11")
    payload = {"_prebooking_document_rules": {"95724": candidates["rule_0"]}}
    benefit = {"active": True, "network_status": "in_network"}
    terms.apply(benefit, payload, {}, "95724", DAY, {"place_of_service": "11"}, False)
    assert benefit["deductible_applies"] is applies
    assert "copay_cents" not in benefit and "coinsurance_percent" not in benefit


def test_history_survives_denied_claim_access_without_pricing(monkeypatch):
    monkeypatch.setattr(ecw_claims, "claim_search", AsyncMock(return_value=("claim_scope_denied", [])))
    monkeypatch.setattr(claims.prebooking_ecw, "completed_procedure_history", AsyncMock(return_value=[]))
    row = {"code": "95724", "paid_units": "1", "service_date": "20260101", "payer": NAME,
           "place_of_service": "11", "prior_cost_share": ["1"]}
    fetch = AsyncMock(return_value={"status": "available", "lines": [row, {**row, "service_date": DAY}]})
    monkeypatch.setattr(claims.stedi_financial, "fetch_patient_financials", fetch)
    details = {"member_id": "M123", "given_name": "Alex", "family_name": "Morgan"}
    policy = {**details, "relationship": "self", "insurer_text": NAME, "source": {"_patient_id": "chart"}}
    result = asyncio.run(claims.diagnostic_history("practice", details, policy, {"displayName": NAME},
                                                   {"place_of_service": "11"}, [LINE], DAY))
    assert fetch.call_args.kwargs["history_only"] is True
    assert result["prior_evidence"] == [{"code": "95724", "historical_pr_codes": ["1"]}]
    assert not result["current_allowance_verified"] and not result["matched_references"]


def test_research_is_offered_when_fee_is_already_known(monkeypatch):
    from app.insurance.prebooking_document_recovery import DocumentRecovery
    from app.insurance.prebooking_financial_tools import rate_research_menu
    from types import SimpleNamespace

    monkeypatch.setattr(home.commercial, "plan_details", lambda _: PRODUCT)
    documents = DocumentRecovery("practice", {"displayName": NAME}, EVIDENCE, DAY)
    gaps = {"deductible", "cost_sharing"}
    documents.configure_rates(gaps, {"place_of_service": "11"}, [LINE], {}, {}, None, "in_network")
    actions = documents.actions(prioritize_home=True)
    assert set(actions) == {"review_home_plan_benefits", "read_historical_claim_evidence"}
    menu = rate_research_menu(actions, gaps, SimpleNamespace(scopes=set()), documents.revision, None, None)
    assert set(menu) == set(actions)
    assert not documents.rate_query


def test_group_document_names_diagnostic_tests_without_a_cpt():
    doc = {"status": "read", "sha256": "a" * 64, "cover": "Example PPO G98765 1/1/2026 to 12/31/2026",
           "passages": [{"page": 2, "text": "In-network office diagnostic medical tests are subject to deductible."},
                        {"page": 3, "text": "In-network office EEG deductible waived."}]}
    lines = [LINE, {"id": "office", "code": "99204"}, {"id": "ncs", "code": "95907"}]
    matches = rules.candidates({"home": doc}, EVIDENCE, None, DAY, lines, {}, "11", product=PRODUCT)
    assert [(r["code"], r["deductible_applies"]) for r in matches.values()] == [("95724", False)]
    doc["passages"][0]["text"] = "In-network office diagnostic medical tests subject to deductible."
    matches = rules.candidates({"home": doc}, EVIDENCE, None, DAY, lines, {}, "11", product=PRODUCT)
    assert [(r["code"], r["deductible_applies"]) for r in matches.values()] == [
        ("95724", True), ("95907", True), ("95724", False)]
    assert not rules.candidates({"home": doc}, EVIDENCE, None, DAY, lines, {}, "22", product=PRODUCT)
