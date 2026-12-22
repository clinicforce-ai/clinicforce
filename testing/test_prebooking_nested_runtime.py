"""Native Converse tool/result pairing through delegated recovery."""
from __future__ import annotations

import asyncio

from app.insurance import prebooking_agent, prebooking_runtime


def test_nested_identity_recovery_preserves_parent_and_child_tool_results(monkeypatch):
    execution = prebooking_runtime.Execution({}, role="eligibility_identity_specialist")
    outer = prebooking_agent.Recovery(max_actions=2)
    nested = prebooking_agent.Recovery(max_actions=2, stage="identity")
    calls = []
    executed = []
    delegated = []

    def native_converse(messages, names):
        # Bedrock accepts a tool-using assistant turn only when the following
        # user turn supplies a matching result for every tool call.
        for i, message in enumerate(messages):
            if message["role"] != "assistant":
                continue
            used = {block["toolUse"]["toolUseId"] for block in message["content"]}
            results = {block["toolResult"]["toolUseId"] for block in messages[i + 1]["content"]
                       if "toolResult" in block}
            assert results == used
        facts = prebooking_runtime._latest_facts(messages)
        if "search_ecw_coverage" in names:
            assert facts["delegated_from"] == {"tool": "search_clinic_identity", "cause": "correctable_rejection"}
        for message in messages:
            for block in message["content"]:
                if "toolResult" in block:
                    delegated.extend(block["toolResult"]["content"][0]["json"].get("delegated_investigations", []))
        name = ("search_clinic_identity" if "search_clinic_identity" in names
                else "search_ecw_coverage" if "search_ecw_coverage" in names else names[0])
        calls.append(name)
        return {"stopReason": "tool_use", "output": {"message": {"content": [
            {"toolUse": {"toolUseId": f"call-{len(calls)}", "name": name, "input": {}}}]}}}

    async def chart():
        executed.append("chart")
        return None

    async def card():
        executed.append("card")
        return None

    async def investigate_identity():
        await nested.run({"read_card_evidence": card, "search_ecw_coverage": chart},
                         {"cause": "patient_identity"})
        return None

    async def directory():
        return None

    async def run():
        token = prebooking_runtime.current.set(execution)
        try:
            await outer.run({"verify_payer_route": directory, "search_clinic_identity": investigate_identity},
                            {"cause": "correctable_rejection"})
            # Next inquiry must still be able to use the parent tool result.
            await execution.select(["verify_payer_route"], {"cause": "route_verification"})
        finally:
            prebooking_runtime.current.reset(token)

    monkeypatch.setattr(prebooking_runtime, "_converse", native_converse)
    asyncio.run(run())
    assert executed == ["chart", "card"]
    assert calls == ["search_clinic_identity", "search_ecw_coverage", "verify_payer_route"]
    assert delegated[0]["attempts"] == {"search_ecw_coverage": "no_usable_result", "read_card_evidence": "no_usable_result"}


def test_last_budgeted_action_detects_completed_recovery_without_another_lease():
    recovered = False
    recovery = prebooking_agent.Recovery(max_actions=1)

    async def investigate():
        nonlocal recovered
        recovered = True
        return None

    asyncio.run(recovery.run({"search_clinic_identity": investigate}, {},
                             stop=lambda: "identity_verified" if recovered else None))
    assert recovery.stop_reason == "identity_verified"


def test_exhausting_available_sources_is_distinct_from_untried_research():
    recovery = prebooking_agent.Recovery(max_actions=1)

    async def unavailable():
        return None

    asyncio.run(recovery.run({"verify_payer_route": unavailable}, {}))
    assert recovery.stop_reason == "no_available_tools"


def test_transient_model_failure_does_not_skip_later_independent_choices(monkeypatch):
    execution = prebooking_runtime.Execution({})
    attempts = []

    def converse(_messages, names):
        attempts.append(names[0])
        if len(attempts) == 1:
            raise TimeoutError
        return {"stopReason": "tool_use", "output": {"message": {"content": [
            {"toolUse": {"toolUseId": "next-call", "name": names[0], "input": {}}}]}}}

    async def run():
        assert await execution.select(["search_clinic_identity"], {}) == (None, None)
        assert await execution.select(["verify_payer_route"], {}) == ("verify_payer_route", "next-call")

    monkeypatch.setattr(prebooking_runtime, "_converse", converse)
    asyncio.run(run())
    assert attempts == ["search_clinic_identity", "verify_payer_route"]


def test_native_document_evidence_serializes_through_bedrock_document_validator(monkeypatch):
    import boto3

    execution = prebooking_runtime.Execution({})
    client = boto3.client("bedrock-runtime", region_name="us-east-1", aws_access_key_id="test",
                          aws_secret_access_key="test")
    operation = client.meta.service_model.operation_model("Converse")
    serialized = []

    def converse(messages, names):
        client._serializer.serialize_to_request({"modelId": "synthetic-model", "messages": messages}, operation)
        serialized.append(messages)
        calls = [{"toolUse": {"toolUseId": f"call-{len(serialized)}-{index}", "name": name, "input": {}}}
                 for index, name in enumerate(names)]
        return {"stopReason": "tool_use", "output": {"message": {"content": calls}}}

    monkeypatch.setattr(prebooking_runtime, "_converse", converse)

    async def run():
        name, ref = await execution.select(["search_library_document", "read_historical_claim_evidence"], {})
        assert name == "search_library_document"
        execution.record(ref, "evidence_updated", {"document_evidence": {"doc_0": {
            "searched_scopes": [("pricing", "general"), ("pricing", "specialist")]}}})
        assert await execution.select(["read_historical_claim_evidence"], {}) == (
            "read_historical_claim_evidence", "call-2-0")

    asyncio.run(run())
    tool_results = [block["toolResult"] for block in serialized[1][-1]["content"] if "toolResult" in block]
    assert [item["toolUseId"] for item in tool_results] == ["call-1-0", "call-1-1"]
    assert tool_results[0]["content"][0]["json"]["document_evidence"]["doc_0"]["searched_scopes"] == [
        ["pricing", "general"], ["pricing", "specialist"]]
    assert tool_results[1]["content"][0]["json"]["outcome"] == "deferred_pending_reassessment"


def test_unserializable_tool_evidence_keeps_native_exchange_and_reports_error(monkeypatch):
    from botocore.exceptions import ParamValidationError

    execution = prebooking_runtime.Execution({})
    events = []
    attempts = []

    def converse(messages, names):
        attempts.append(messages)
        if len(attempts) == 2:
            raise ParamValidationError(report="synthetic invalid request")
        return {"stopReason": "tool_use", "output": {"message": {"content": [
            {"toolUse": {"toolUseId": f"call-{len(attempts)}", "name": names[0], "input": {}}}]}}}

    monkeypatch.setattr(prebooking_runtime, "_converse", converse)
    monkeypatch.setattr(prebooking_runtime, "collection_event", lambda event, **data: events.append((event, data)))

    async def run():
        _, ref = await execution.select(["read_clinical_library"], {})
        execution.record(ref, "evidence_updated", {"unsupported": object()})
        assert await execution.select(["search_library_document"], {}) == (None, None)
        assert await execution.select(["read_historical_claim_evidence"], {}) == (
            "read_historical_claim_evidence", "call-3")

    asyncio.run(run())
    result = attempts[1][-1]["content"][0]["toolResult"]["content"][0]["json"]
    assert result == {"outcome": "evidence_updated", "evidence_status": "serialization_unavailable"}
    assert any(data.get("reason_code") == "model_request_invalid" for _, data in events)
    assert any(data.get("reason_code") == "model_evidence_serialization_error" for _, data in events)


def test_research_specialist_reviews_calculation_after_unsuccessful_source(monkeypatch):
    from app.api.routers.staff_flow import prebooking_scenario_decision as decision
    from unittest.mock import AsyncMock

    execution = prebooking_runtime.Execution({}, role="insurance_researcher")
    calls = []
    estimate = {"collection": {"amount_cents": 1200, "decision": "partial", "basis": "office_copay"},
                "financial_gaps": ["deductible"], "coverage": {"status": "active_today"},
                "lines": [{"code": "99213", "benefits": {"copay_cents": 1200}}]}

    def converse(messages, names):
        facts = prebooking_runtime._latest_facts(messages)
        calls.append((facts["specialist_role"], names[0]))
        options = facts.get("tool_inputs", {}).get(names[0], {})
        return {"stopReason": "tool_use", "output": {"message": {"content": [
            {"toolUse": {"toolUseId": f"tool-{len(calls)}", "name": names[0],
                         "input": {k: v[0] for k, v in options.items()}}}]}}}

    monkeypatch.setattr(prebooking_runtime, "_converse", converse)
    monkeypatch.setattr(decision, "review", AsyncMock(return_value=False))
    monkeypatch.setattr(decision.prebooking_cash, "finalize", lambda result, *_: result)

    async def run():
        token = prebooking_runtime.current.set(execution)
        try:
            _, ref = await execution.select(["read_clinical_library"], {})
            execution.record(ref, "source_error")
            return await decision.finalize_with_review(estimate, "clinic", {}, "2026-12-20", [], {})
        finally:
            prebooking_runtime.current.reset(token)

    result = asyncio.run(run())
    assert calls == [("insurance_researcher", "read_clinical_library"),
                     ("insurance_researcher", "review_calculated_evidence"),
                     ("billing_decision_specialist", "confirm_calculated_arrival")]
    assert result["collection"]["amount_cents"] == 1200
    assert result["benefit_review"]["billing_review"] == "native_confirmed"


def test_single_inactive_policy_recovery_tool_receives_native_selection(monkeypatch):
    execution = prebooking_runtime.Execution({}, role="eligibility_identity_specialist")
    selections = []
    async def discovery():
        return None
    def native(messages, names):
        selections.extend(names)
        assert prebooking_runtime._latest_facts(messages)["coverage_status"] == "inactive_today"
        return {"stopReason": "tool_use", "output": {"message": {"content": [
            {"toolUse": {"name": names[0], "toolUseId": "verified-inactive", "input": {}}}]}}}
    monkeypatch.setattr(prebooking_runtime, "_converse", native)
    async def run():
        token = prebooking_runtime.current.set(execution)
        try:
            await prebooking_agent.Recovery(max_actions=1, stage="identity").run(
                {"insurance_discovery": discovery}, {"coverage_status": "inactive_today", "identity_resolved": True})
        finally:
            prebooking_runtime.current.reset(token)
    asyncio.run(run())
    assert selections == ["insurance_discovery"]
