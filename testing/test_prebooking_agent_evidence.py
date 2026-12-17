"""Regression tests for tool choice, evidence feedback and collection boundaries."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from app.api.routers.staff_flow import staff_prebooking_financial_recovery
from app.insurance import prebooking_identity, prebooking_identity_recovery, prebooking_runtime


def conversation(monkeypatch, choices):
    sent = []
    remaining = iter(choices)

    def select(messages, names):
        sent.append((messages, names))
        chosen = next(remaining)
        assert chosen in names and len(names) >= 2
        return {"stopReason": "tool_use", "output": {"message": {"content": [
            {"toolUse": {"name": chosen, "toolUseId": f"tool-{len(sent)}", "input": {}}}]}}}

    monkeypatch.setattr(prebooking_runtime, "_converse", select)
    return sent


@pytest.mark.parametrize("chart_match", [True, False])
def test_identity_agent_uses_source_outcome_before_selecting_next_tool(monkeypatch, chart_match):
    details = {"given_name": "", "family_name": "", "member_id": "SYNTHETIC-EXACT", "birth_date": "1980-01-01"}
    policy = {"given_name": "Pat", "family_name": "Example", "relationship": "self",
              "member_id": details["member_id"], "source": {"_patient_id": "synthetic-chart"}}
    probe = AsyncMock(return_value=(policy, "identity_verified") if chart_match else (None, "ecw_member_search_not_advertised"))
    monkeypatch.setattr(prebooking_identity_recovery, "exact_ecw_policy", probe)
    monkeypatch.setattr(prebooking_identity_recovery.prebooking_card_evidence, "recover", AsyncMock(return_value=None))
    monkeypatch.setattr(prebooking_identity_recovery.prebooking_card_evidence, "recover_stored",
                        AsyncMock(return_value=(None, "card_match_missing")))
    monkeypatch.setattr(prebooking_identity_recovery.prebooking_diagnostics, "read", lambda: {"count": 1})
    monkeypatch.setattr(prebooking_identity, "resolve", AsyncMock(return_value=prebooking_identity.Resolution("missing")))
    sent = conversation(monkeypatch, ["search_clinic_identity", "search_ecw_coverage", "read_card_evidence"])

    async def run():
        token = prebooking_runtime.current.set(prebooking_runtime.Execution({}))
        try:
            return await prebooking_identity_recovery.discover("primary", details, {"stediId": "JDNSN"}, "2026-12-17")
        finally:
            prebooking_runtime.current.reset(token)

    answer = asyncio.run(run())
    assert "search_clinic_identity" in sent[0][1] and "search_ecw_coverage" in sent[0][1]
    assert sent[1][0][-1]["content"][0]["toolResult"]["content"][0]["json"]["source_results"] == {
        "search_clinic_identity": "missing"}
    assert details["member_id"] not in json.dumps(sent) and details["birth_date"] not in json.dumps(sent)
    if chart_match:
        assert answer.outcome == "matched" and answer.policy == policy
        assert len(sent) == 2
    else:
        assert answer.outcome == "missing" and answer.details is None
        assert "ecw_member_search_not_advertised" in answer.dependencies
        assert len(sent) == 3


def test_agent_recovers_annual_limit_after_amount_is_supported_without_another_270(monkeypatch):
    recovery = staff_prebooking_financial_recovery
    sent = conversation(monkeypatch, ["inspect_raw_271"])
    paid = AsyncMock()
    monkeypatch.setattr(recovery.prebooking_recovery, "check", paid)
    monkeypatch.setattr(recovery.prebooking_271, "recover", lambda payload, *_: {**payload, "source": "raw"})

    def calculate(_practice, _details, _context, _payer, _provider, evidence, _day, _lines):
        from_raw = evidence.get("source") == "raw"
        return {"network_status": "in_network", "collection": {"amount_cents": 1390},
                "lines": [{"benefits": {"oop_remaining_cents": 324567, "oop_annual_cents": 720000 if from_raw else None}}]}

    async def run():
        token = prebooking_runtime.current.set(prebooking_runtime.Execution({}))
        try:
            return await recovery.reprice(calculate, practice_id="primary", details={}, context={"place_of_service": "11"},
                payer={"stediId": "60054"}, provider={"npi": "1234567893"}, payload={"x12": "synthetic"},
                service_date="2026-12-17", lines=[{"id": "synthetic", "code": "99204"}],
                client=object(), check_ids=[], unresolved=set(), provisional=False, uncertain=False)
        finally:
            prebooking_runtime.current.reset(token)

    estimate, evidence, remaining = asyncio.run(run())
    assert "read_payer_knowledge" in sent[0][1] and "targeted_service_inquiry" not in sent[0][1]
    assert "applicable_oop_annual" in sent[0][0][-1]["content"][-1]["text"]
    assert estimate["collection"]["amount_cents"] == 1390
    assert estimate["lines"][0]["benefits"]["oop_annual_cents"] == 720000
    assert estimate["benefit_review"]["stop_reason"] == "benefits_reconciled"
    assert evidence["source"] == "raw" and not remaining
    paid.assert_not_awaited()
