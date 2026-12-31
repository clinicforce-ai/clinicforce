"""Recovery is triggered by outstanding evidence, not an insurer or patient label."""
import asyncio

import pytest
from fastapi.responses import JSONResponse

from app.insurance import prebooking_runtime as runtime, prebooking_stall as stall


@pytest.fixture
def execution(monkeypatch):
    parent = runtime.Execution({}, role="billing_decision_specialist")
    token = runtime.current.set(parent)
    calls = []

    def converse(messages, names):
        facts = runtime._latest_facts(messages)
        name = names[0]
        calls.append((facts["specialist_role"], name))
        options = runtime._tool_options(messages).get(name, {})
        args = {field: allowed[0] for field, allowed in options.items()}
        return {"stopReason": "tool_use", "output": {"message": {"content": [
            {"toolUse": {"name": name, "toolUseId": str(len(calls)), "input": args}}]}}}

    monkeypatch.setattr(runtime, "_converse", converse)
    try:
        yield parent, calls
    finally:
        runtime.current.reset(token)


@pytest.mark.parametrize("stage,role,tool", [
    ("eligibility", "eligibility_identity_specialist", "resume_eligibility_recovery"),
    ("financial", "insurance_researcher", "resume_financial_recovery"),
])
def test_verified_change_delegated_only_once(execution, stage, role, tool):
    parent, calls = execution
    applied = []

    async def apply():
        applied.append(True)
        return "server_result"

    async def read():
        return stall.Finding({"status": "new_bound_evidence"}, apply)

    def investigate():
        return asyncio.run(stall.investigate(stage, {}, {"review_retained_inquiries": read}, ["visit_date"]))

    assert investigate() == "server_result"
    assert investigate() is None
    assert applied == [True]
    assert calls == [(stall.ROLE, "review_retained_inquiries"), (stall.ROLE, "resolve_stall"), (role, tool)]
    assert parent.stall_history[stage]["outcome"] == "revised"


def test_uncertain_submission_prevents_resubmission(execution):
    parent, calls = execution
    parent.transaction_states["request"] = "uncertain"

    async def read():
        return stall.Finding({"status": "new_evidence"}, pytest.fail)

    assert asyncio.run(stall.investigate("eligibility", {}, {"review_retained_inquiries": read}, ["identity"])) is None
    assert parent.stall_history["eligibility"]["outcome"] == "submission_uncertain"
    assert all(role == stall.ROLE for role, _ in calls)


def test_all_sources_checked_before_ending_unresolved(execution):
    parent, calls = execution

    async def unavailable():
        raise RuntimeError("unavailable")

    async def read():
        return stall.Finding({"status": "no_match"})

    tools = {"check_chart_coverage": unavailable, "review_retained_inquiries": read}
    assert asyncio.run(stall.investigate("financial", {}, tools, ["deductible"])) is None
    assert [name for _, name in calls] == [*tools, "resolve_stall"]
    trace = parent.stall_history["financial"]
    assert trace["dependency"] == "deductible"
    assert trace["outcome"] == "unresolved"
    assert [action["outcome"] for action in trace["actions"]] == ["source_unavailable", "no_match"]


@pytest.mark.parametrize("data", [
    {"collection": {"decision": "collect"}},
    {"collection": {"decision": "hold"}, "coverage": {"status": "inactive_today"}},
    {"collection": {"decision": "hold"}, "recovery_pending": True},
    {"collection": {"decision": "deferred"}, "planning_question": "pending"},
])
def test_non_stalled_results_skip_specialist(execution, data):
    _, calls = execution
    response = JSONResponse(data)
    result = asyncio.run(stall.check_terminal(response, None, {}))
    if data.get("coverage"):
        import json
        assert json.loads(result.body)["collection"]["arrival_action"] == "no_payment"
    else:
        assert result is response
    assert not calls


def test_model_cannot_submit_an_amount_or_unverified_action():
    options = {"resolve_stall": {"action": ["hold"], "dependency": ["referral"]}}
    assert not runtime.valid_input("resolve_stall", {"action": "collect", "dependency": "referral"}, options)
    assert not runtime.valid_input("resolve_stall", {"action": "hold", "dependency": "referral", "amount": 40}, options)


@pytest.mark.parametrize("prior,expected", [(False, 1), (True, 0)])
def test_corrected_subscriber_request_checks_history_first(execution, monkeypatch, prior, expected):
    from app.insurance import prebooking_transaction_lookup as lookup

    details = {"member_id": "TEST123", "birth_date": "2000-01-01", "given_name": "", "family_name": ""}
    payer = {"stediId": "TEST", "displayName": "Example"}
    provider = {"npi": "1234567890"}
    response = {"outcome": "complete", "payload": {"errors": [{"code": "73", "followUpActionCode": "C"}]}}
    checked = []
    submitted = []

    async def chart(*args):
        return {**details, "given_name": "Test", "family_name": "Subscriber", "source": {"verified": True}}

    async def saved(*args):
        return {}

    async def history(client, body, **kwargs):
        checked.append(body)
        return [{"id": "existing"}] if prior else []

    async def confirm(corrected, route, **kwargs):
        submitted.append(corrected)
        return "confirmed"

    monkeypatch.setattr(stall.prebooking_ecw, "corroborate", chart)
    monkeypatch.setattr(stall.prebooking_ecw, "saved_coverage", saved)
    monkeypatch.setattr(lookup, "retained_exact", history)
    async def policy(*args):
        return stall.Finding({"status": "policy_reviewed"})

    monkeypatch.setattr(stall, "policy_read", policy)
    day = "2026-12-29"
    result = asyncio.run(stall.eligibility(None, details, payer, provider, response, day, day,
        "practice", {}, confirm, can_read_chart=True, context=None, check_ids=[],
        trial_coverage="needs_review", stopped="no_available_tools"))
    assert len(checked) == 2
    assert "name" not in checked[0]["subscriber"]
    assert checked[1]["subscriber"]["name"]["person"]["lastName"] == "Subscriber"
    assert len(submitted) == expected
    assert result == (None if prior else "confirmed")


@pytest.mark.parametrize("decision,amount,action", [
    ("insured", 3610, "collect"),
    ("partial", 3500, "collect"),
    ("deferred", None, "no_payment"),
    ("hold", 0, "no_payment"),
    ("protected", 0, "no_payment"),
    ("pending", None, None),
    ("unavailable", None, None),
])
def test_final_arrival_instructions_preserve_liability(execution, decision, amount, action):
    import json

    parent, calls = execution
    parent.stall_history["financial"] = {"outcome": "unresolved"}
    response = JSONResponse({"collection": {"decision": decision, "amount_cents": amount,
                                           "estimated_patient_responsibility_cents": None}})
    result = asyncio.run(stall.check_terminal(response, None, {}))
    collection = json.loads(result.body)["collection"]
    assert collection.get("arrival_action") == action
    assert collection["amount_cents"] == (0 if action == "no_payment" else amount)
    assert collection["estimated_patient_responsibility_cents"] is None
    assert not calls


@pytest.mark.parametrize("explicit,previous,expected", [
    (False, False, 1), (False, True, 0), (False, None, 0), (True, False, 0)
])
def test_date_correction_requires_missing_date_and_complete_history(execution, monkeypatch, explicit, previous, expected):
    from app.insurance import prebooking_recovery, prebooking_transaction_lookup as lookup

    day = "2026-12-29"
    details = {"member_id": "TEST123", "birth_date": "2000-01-01", "given_name": "Test", "family_name": "Subscriber"}
    payer = {"stediId": "TEST", "displayName": "Example"}
    provider = {"npi": "1234567890"}
    payload = {"id": "example", "payerId": "TEST", "provider": provider}
    response = {"outcome": "complete", "payload": payload}
    dates = []

    def summary(*args):
        return {"status": "needs_review", "date_echo": False, "provider_matches": True,
                "patient_matches": True, "rejections": []}

    async def history(client, body, **kwargs):
        if not body["encounter"].get("dates"):
            return []
        return None if previous is None else ([payload] if previous else [])

    async def check(client, details, payer, provider, date, ids):
        dates.append(date)
        return {"outcome": "complete", "payload": {**payload, "id": "corrected"}}

    async def policy(*args):
        return stall.Finding({"status": "policy_reviewed"})

    monkeypatch.setattr(stall, "receipt_summary", summary)
    monkeypatch.setattr(stall, "policy_read", policy)
    monkeypatch.setattr(lookup, "retained_exact", history)
    monkeypatch.setattr(prebooking_recovery, "check", check)
    monkeypatch.setattr(stall.prebooking, "evaluate", lambda *args: {"status": "active_today"})
    result = asyncio.run(stall.eligibility(None, details, payer, provider, response, day, day if explicit else None,
        "practice", {}, None, can_read_chart=False, context=None, check_ids=[],
        trial_coverage="needs_review", stopped="no_available_tools"))
    assert dates == [day] * expected
    assert bool(result) == bool(expected)


def test_partial_office_collection_keeps_researching_diagnostic_approvals(execution, monkeypatch):
    from types import SimpleNamespace
    from app.insurance import prebooking_clinical_evidence, prebooking_saved_financials
    from testing.test_prebooking_financial_agent import DAY, NPI, PAYER, PERSON, payer_response

    parent, calls = execution
    lines = [{"id": "office", "code": "99204", "units": 1}, {"id": "test", "code": "95816", "units": 1}]
    current = {"collection": {"basis": "independent_component", "decision": "partial", "amount_cents": 4000},
               "_pricing_scope": {"priced_rows": {line["id"]: {"benefits": {"active": True}} for line in lines}},
               "network_status": "in_network", "lines": lines}

    def review(*args):
        assert args[5] == lines
        return {"lines": {}}

    async def orders(policy, details, selected, day):
        assert selected == lines[1:]
        return [{"code": "95816"}]

    async def policy(*args):
        return stall.Finding({"status": "policy_reviewed"})

    monkeypatch.setattr(prebooking_saved_financials, "review", review)
    monkeypatch.setattr(prebooking_clinical_evidence, "visit_referrals", orders)
    monkeypatch.setattr(stall, "policy_read", policy)

    def run(gaps):
        return asyncio.run(stall.financial(current, payer_response("30"), None, "primary", PAYER,
            {"npi": NPI}, {"place_of_service": "11"}, PERSON, DAY, DAY, lines, {"source": "synthetic"}, [],
            gaps, SimpleNamespace(attempts={"read_historical_claim_evidence": 1}), None, False))

    assert run(set()) is None and not calls
    assert run({"clinic_rate", "cost_sharing"}) is None
    assert (stall.ROLE, "review_service_requirements") in calls
    assert (stall.ROLE, "check_visit_approval") in calls
    assert (stall.ROLE, "review_applicable_policy") in calls
    assert {"source": "check_visit_approval", "outcome": "order_without_approval"} in parent.stall_history["financial"]["actions"]
    assert current["collection"]["amount_cents"] == 4000
