"""Review bounded financial alternatives after member evidence recovery."""
from __future__ import annotations

from fastapi.concurrency import run_in_threadpool
from psycopg import Error as DatabaseError

from app.insurance import identity, network_participation, prebooking_cash, prebooking_collection
from app.insurance import prebooking_knowledge, prebooking_runtime
from app.logs.collection_audit import collection_event

_FINANCIAL_GAPS = {"deductible", "out_of_pocket", "cost_sharing", "clinic_rate", "calculation_evidence"}


def _permitted_payments(result: dict, practice_id: str, payer: dict, selected: list[dict], payload: dict) -> int | None:
    scope = result.get("_pricing_scope") or {}
    benefits, review = scope.get("benefits") or {}, scope.get("review") or {}
    recovery = result.get("_financial_recovery") or {}
    if (result.get("collection_blocker") or result.get("planning_provisional")
            or not set(result.get("financial_gaps") or []) <= _FINANCIAL_GAPS
            or not identity.patient_benefits_bound(scope.get("comparison") or {})
            or not network_participation.verified_in_network(benefits)
            or benefits.get("active") is not True or benefits.get("service_date_matches") is False
            or any(result.get(key) for key in ("qmb_protected", "cost_share_protected", "deposit_protected", "original_medicare"))
            or any(benefits.get(key) for key in ("has_secondary", "reported_secondary_payer", "resolved_secondary",
                                                "source_errors", "historical_only", "coverage_status_conflict", "coverage_dates_invalid"))
            or prebooking_cash.public_program_reported(payload, benefits.get("plan_details") or {})
            or any(payload.get(key) for key in ("_prebooking_card_financial_conflict", "_prebooking_raw_conflicts",
                                                "_prebooking_additional_financial_conflict"))
            or prebooking_knowledge.nmct_blue_cross_member_share(payer, practice_id, result.get("network_status"))
            or not prebooking_cash._deposit_permitted(result, practice_id, payer, recovery, selected, payload,
                                                      (scope.get("inputs") or {}).get("service_date"))):
        return None
    policy = prebooking_collection.configured_policy(practice_id, payer["stediId"])
    if policy.get("mode") != "collect_supported_advance":
        return None
    payment = review.get("payments") or {}
    paid = payment.get("amount_cents") if payment.get("reference") else 0
    if type(paid) is not int or paid < 0:
        return None
    return paid


def _eligible(result: dict, practice_id: str, payer: dict, selected: list[dict], payload: dict) -> list[dict]:
    scope = result.get("_pricing_scope") or {}
    candidates = scope.get("arrival_scenarios") or []
    if not (candidates or scope.get("payer_answer_scope")) or (result.get("collection") or {}).get("amount_cents") is not None:
        return []
    paid = _permitted_payments(result, practice_id, payer, selected, payload)
    if paid is None:
        return []
    execution = prebooking_runtime.current.get()
    if (execution and execution.job_id and not execution.context.get("patient_portal")
            and set(result.get("financial_gaps") or []) <= {"deductible", "out_of_pocket", "calculation_evidence"}
            and (verification := scope.get("payer_answer_scope"))):
        result["_payer_answer_scope"] = {**verification, "paid_cents": paid, "payer_id": payer["stediId"]}
    requires_member_estimate = prebooking_knowledge.member_estimate_source(payer)
    return [{**candidate, "amount_cents": candidate["minimum_cents"] - paid}
            for candidate in candidates if candidate["minimum_cents"] > paid
            and (candidate["basis"] == "contracted" or not requires_member_estimate)]


def proposals(estimate: dict | None) -> dict:
    candidates = ((estimate or {}).get("_pricing_scope") or {}).get("arrival_scenarios") or []
    return {f"rule_{index}": {key: value for key, value in item.items() if key != "benefit_evidence_ids"}
            for index, item in enumerate(candidates, 1)}


def research_proposal(estimate: dict | None, rule: str | None) -> None:
    if estimate and (proposed := proposals(estimate).get(rule)):
        estimate["_research_arrival_rule"] = proposed["service_ids"]
        if execution := prebooking_runtime.current.get():
            execution.financial_proposal = proposed["service_ids"]


async def review(result: dict, practice_id: str, payer: dict, selected: list[dict], payload: dict) -> None:
    """Give a second native session a choice among validated financial candidates."""
    try:
        candidates = await run_in_threadpool(_eligible, result, practice_id, payer, selected, payload)
    except (DatabaseError, RuntimeError):
        return
    if not candidates:
        return
    candidates.sort(key=lambda item: (item["amount_cents"], item["basis"] == "contracted", len(item["service_ids"])), reverse=True)
    choices = {f"rule_{index}": item for index, item in enumerate(candidates, 1)}
    selected_rule = "rule_1"
    source = "calculator"
    researcher = prebooking_runtime.current.get()
    proposal = result.pop("_research_arrival_rule", None) or (researcher.financial_proposal if researcher else None)
    research_rule = next((rule for rule, item in choices.items() if item["service_ids"] == proposal), None)
    if researcher and researcher.seconds_left() > 5.6:
        analyst = prebooking_runtime.Execution(
            {"role": "billing_decision_specialist"}, role="billing_decision_specialist",
            trace_step=researcher.trace_step + 1, job_attempt=researcher.job_attempt)
        tool, reference = await analyst.select(["choose_financial_scenario"], {
            "research_proposal": research_rule,
            "remaining_liability_gaps": result.get("financial_gaps") or [],
            "candidates": {rule: {key: value for key, value in candidate.items() if key != "benefit_evidence_ids"}
                           for rule, candidate in choices.items()},
            "tool_inputs": {"choose_financial_scenario": {"rule": list(choices)}},
        })
        if tool and analyst.arguments.get("rule") in choices:
            selected_rule = analyst.arguments["rule"]
            source = "billing_decision_specialist"
            analyst.record(reference, "scenario_selected")
    candidate = choices[selected_rule]
    result["_selected_arrival_scenario"] = candidate
    collection_event("prebooking_financial_scenario", stage="financial_evidence", source=source, outcome="selected",
                     reason_code=("research_confirmed" if research_rule == selected_rule else
                                  "research_revised" if research_rule else "independent_selection"),
                     basis=candidate["basis"], amount_cents=candidate["amount_cents"], count=len(choices),
                     tool_arguments={"rule": selected_rule},
                     evidence_paths=candidate["benefit_evidence_ids"], financial_values=candidate)
