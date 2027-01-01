"""Check home-plan routing and receipt boundaries without paying for an inquiry."""
import asyncio
import copy
from unittest.mock import AsyncMock

import pytest

from app.insurance import prebooking_home_plan as home, prebooking_runtime as runtime, stedi
from testing.test_prebooking_financial_agent import DAY, NPI, PERSON, PAYER, payer_response

LINE = {"code": "95724", "id": "test", "units": 1}
ROUTE = {"stediId": "HOME", "primaryPayerId": "ALT", "transactionSupport": {"eligibilityCheck": "SUPPORTED"}}


@pytest.fixture
def visit(monkeypatch):
    from app.insurance import prebooking_bootstrap
    monkeypatch.setattr(prebooking_bootstrap, "today", lambda: DAY)
    primary = payer_response("30")
    primary["subscriber"]["additionalInformation"] = {"group": {"number": "SYN-GROUP"}}
    primary["_prebooking_inquiry_facts"] = {"95724": {"scope": "authorization_only"}}
    fresh = copy.deepcopy(primary)
    fresh.pop("_prebooking_inquiry_facts")
    fresh["payerId"] = "ALT"
    fresh["payer"]["identification"] = "ALT"
    fresh["id"] = "ec_example-home"
    fresh["benefitsInformation"] = [{"code": "CB", "service": {"system": "CPT", "value": "95724"},
        "authOrCertIndicator": "N", "inPlanNetworkIndicatorCode": "Y", "placesOfService": [{"code": "11"}]}]
    plan = home.commercial.plan_details
    monkeypatch.setattr(home.commercial, "plan_details", lambda p: {**plan(p), "verification_payer": {"payer_id": "ALT"}})
    monkeypatch.setattr(home.prebooking_recovery, "benefits_administrator", AsyncMock(return_value=ROUTE))
    history = AsyncMock(return_value=[])
    monkeypatch.setattr(home.lookup, "retained_exact", history)
    client = stedi.Client(stedi.Settings("production", "example"))
    client.check = AsyncMock(return_value={"outcome": "complete", "payload": fresh})
    context = runtime.Execution({}, practice_id="example")
    token = runtime.current.set(context)
    current = {"network_status": "in_network", "_pricing_scope": {
        "comparison": {"status": "matched", "binding": "example", "match_version": 2},
        "priced_rows": {"test": {"benefits": {}}}}}
    ids = []

    def check(evidence=primary):
        return asyncio.run(home.recover(client, {**PERSON, "_fresh_payer_identity": True}, PAYER, {"npi": NPI}, DAY, LINE, "11", ids, evidence, current))
    try:
        yield check, client, history, fresh
    finally:
        runtime.current.reset(token)


def test_distinct_route_checked_once_and_scoped(visit):
    check, client, history, fresh = visit
    evidence, bound = check()
    assert bound["_prebooking_cpt_authorization"] == {"in_network": "not_required"}
    assert "_procedure_payloads" not in evidence
    body = client.check.await_args.args[0]
    assert body["payerId"] == "HOME"
    assert body["encounter"] == {"services": [{"system": "CPT", "value": "95724"}],
                                 "dates": {"service": {"start": DAY}}, "placeOfService": {"code": "11"}}
    assert check(evidence)[1] is None
    assert client.check.await_count == history.await_count == 1


@pytest.mark.parametrize("mode", ["retained", "incomplete", "wrong_member", "wrong_group", "wrong_provider"])
def test_home_reply_and_history_guards(visit, mode):
    check, client, history, fresh = visit
    if mode == "incomplete":
        history.return_value = None
    else:
        history.return_value = [fresh]
        if mode == "wrong_member":
            fresh["subscriber"]["memberId"] = "OTHER"
        if mode == "wrong_group":
            fresh["subscriber"]["additionalInformation"]["group"]["number"] = "OTHER"
        if mode == "wrong_provider":
            fresh["provider"]["npi"] = "0000000000"
    _, bound = check()
    assert bool(bound) == (mode == "retained")
    client.check.assert_not_awaited()



def test_general_coverage_alone_does_not_approve_procedure(visit):
    check, client, history, fresh = visit
    fresh["benefitsInformation"] = [{"code": "1", "serviceTypeCodes": ["30"]}]
    history.return_value = [fresh]
    evidence, bound = check()
    assert bound is None
    assert evidence["_prebooking_home_checks"][LINE["id"]]["status"] == "member_terms_unavailable"
    client.check.assert_not_awaited()


def test_last_resort_is_scoped_to_unanswered_scheduling_questions():
    from app.insurance import prebooking_payer_call
    check = {"code": LINE["code"], "status": "member_terms_unavailable", "plan": "Home Plan"}
    reasons = ["Verify coverage for CPT 95724 on the visit date.",
               "Verify whether CPT 95724 requires authorization."]
    result = {"benefit_review": {"home_plan_checks": [check]}, "booking_readiness": {"reasons": reasons},
              "collection": {"decision": "partial", "basis": "independent_component", "amount_cents": 4000},
              "financial_gaps": ["cost_sharing"], "lines": [{"code": "95724", "benefits": {"active": True}}]}
    call = prebooking_payer_call.guidance(result, PAYER, [LINE, {"code": "99204"}], DAY, pos="11")
    assert "99204" not in call["script"]
    assert "covered in network" in call["script"] and "prior authorization" in call["script"]
    assert "referral" not in call["script"]
    assert "Home Plan" in home.scheduling_reasons(result, reasons)[0]
    check["status"] = "uncertain_submission"
    assert prebooking_payer_call.guidance(result, PAYER, [LINE], DAY, pos="11") is None


def test_ambiguous_home_coverage_precedes_indirect_research(visit):
    from app.insurance import prebooking_financial_tools as tools
    _, _, _, fresh = visit
    estimate = {"collection": {"basis": "independent_component", "amount_cents": 4000}}
    assert tools.home_plan_pending(estimate, fresh, [LINE["id"]], {"service_coverage"})
    assert not tools.home_plan_pending(estimate, fresh, [], {"service_coverage"})
    assert not tools.home_plan_pending(estimate, fresh, [LINE["id"]], {"billing_protection", "service_coverage"})


def test_bound_local_receipt_with_unknown_authorization_still_checks_home(visit, monkeypatch):
    from app.insurance import prebooking_financial_tools as tools
    _, client, history, fresh = visit
    local = {"id": "ec_local", "_prebooking_cpt_authorization": {}}
    monkeypatch.setattr(home.prebooking_evidence, "bind_cpt", lambda reply, *args: local if not reply.get("payload") else None)
    fresh["benefitsInformation"] = [{"code": "1", "serviceTypeCodes": ["30"]}]
    history.return_value = [fresh]
    evidence = payer_response("30")
    evidence["subscriber"]["additionalInformation"] = {"group": {"number": "SYN-GROUP"}}
    evidence["_prebooking_inquiry_facts"] = {"95724": {"scope": "authorization_only", "authorization": "unknown"}}
    current = {"network_status": "in_network", "_pricing_scope": {
        "comparison": {"status": "matched", "binding": "example", "match_version": 2}}}
    checked, bound = asyncio.run(tools.procedure_evidence(
        {"outcome": "complete"}, evidence, PERSON, PAYER, {"npi": NPI}, DAY, LINE, "11", client, [], current))
    assert bound is local
    assert checked["_prebooking_home_checks"][LINE["id"]]["status"] == "member_terms_unavailable"
    client.check.assert_not_awaited()


@pytest.mark.parametrize("category,label,expected", [
    ("73", "Diagnostic medical procedures", True),
    ("98", "EEG", True),
    ("98", "Professional office visit", False),
    ("98", "Diagnostic lab", False),
    ("4", "Diagnostic X-ray", False),
    ("5", "Diagnostic lab", False),
    ("2", "Surgery", False),
    ("98", "EEG except long-term monitoring", False),
])
def test_home_diagnostic_evidence_uses_only_named_service(visit, category, label, expected):
    check, client, history, fresh = visit
    fresh["benefitsInformation"] = [{
        "code": "C", "serviceTypeCodes": [category], "coverageLevelCode": "IND",
        "timeQualifierCode": "29", "benefitAmount": "100", "inPlanNetworkIndicatorCode": "Y",
        "placesOfService": [{"code": "11"}], "messages": [label],
    }]
    history.return_value = [fresh]
    _, bound = check()
    assert bool(bound) is expected
    client.check.assert_not_awaited()
    if expected:
        terms = home.commercial.normalize_stedi_271(bound, "98", True, procedure_code="95724",
            service_date=DAY, place_of_service="11", provider_npi=NPI, visit_context={"prebooking": True})
        assert terms["deductible_applies"] is True
        assert terms["deductible_remaining_cents"] == 10000
        assert terms["copay_cents"] is None
        assert terms["service_coverage_confirmed"] is not True


def test_diagnostic_waiver_does_not_change_office_copay(visit):
    check, client, history, fresh = visit
    shared = {"serviceTypeCodes": ["98"], "coverageLevelCode": "IND", "inPlanNetworkIndicatorCode": "Y",
              "placesOfService": [{"code": "11"}]}
    fresh["benefitsInformation"] = [
        {**shared, "code": "F", "messages": ["EEG; deductible waived"]},
        {**shared, "code": "B", "benefitAmount": "40", "timeQualifierCode": "27", "messages": ["Specialist Office Visit"]},
    ]
    history.return_value = [fresh]
    _, bound = check()
    assert bound
    def normalize(code):
        return home.commercial.normalize_stedi_271(bound, "98", True, procedure_code=code,
            service_date=DAY, place_of_service="11", provider_npi=NPI, visit_context={"prebooking": True})
    eeg, office = normalize("95724"), normalize("99204")
    assert eeg["deductible_applies"] is False and eeg["copay_cents"] is None
    assert office["copay_cents"] == 4000 and office.get("deductible_applies") is not False
    client.check.assert_not_awaited()
