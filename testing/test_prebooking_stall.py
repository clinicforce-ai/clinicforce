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
    assert asyncio.run(stall.check_terminal(response, None, {})) is response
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
