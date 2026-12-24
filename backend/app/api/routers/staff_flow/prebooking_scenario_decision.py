"""Review bounded financial alternatives after member evidence recovery."""
from __future__ import annotations

from fastapi.concurrency import run_in_threadpool
from psycopg import Error as DatabaseError

from app.insurance import identity, network_participation, prebooking_cash, prebooking_collection
from app.insurance import prebooking_benefit_review, prebooking_evidence, prebooking_invariants, prebooking_knowledge, prebooking_runtime, visit_estimate
from app.logs.collection_audit import collection_event

_FINANCIAL_GAPS = {"deductible", "out_of_pocket", "cost_sharing", "clinic_rate", "calculation_evidence"}


def _permitted_payments(result: dict, practice_id: str, payer: dict, selected: list[dict], payload: dict, *, exact_contracted_share: bool = False) -> int | None:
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
            or (prebooking_knowledge.nmct_blue_cross_member_share(payer, practice_id, result.get("network_status"))
                and not exact_contracted_share)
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


def _component_projection(result: dict, selected: list[dict], candidate: dict) -> tuple[dict, list[dict]] | None:
    """Keep visit-wide protections while authorizing only a covered component."""
    if not candidate.get("independently_covered") or not result.get("_unresolved_service_categories"):
        return None
    if result.get("collection_blocker") not in (None, "ClinicForce could not establish coverage for every planned service."):
        return None
    ids = set(candidate["service_ids"])
    services = [line for line in selected if line["id"] in ids]
    rows = (result.get("_pricing_scope") or {}).get("priced_rows") or {}
    categories = set(result["_unresolved_service_categories"])
    if not services or len(services) >= len(selected) or len(ids) != len(services):
        return None
    # A shared patient, product, or network contradiction remains material to
    # the whole visit, even when a different service supplied that evidence.
    all_terms = [row.get("benefits") or {} for row in rows.values()]
    if any(network_participation.participation_conflict(terms) or
           terms.get("qmb_status") == "protected" or any(terms.get(key) for key in (
               "has_secondary", "reported_secondary_payer", "resolved_secondary",
               "coverage_status_conflict", "coverage_dates_invalid", "source_errors"))
           for terms in all_terms):
        return None
    if any(visit_estimate.service_type(line["code"], {}) in categories or
           (rows.get(line["id"], {}).get("benefits") or {}).get("service_coverage_confirmed") is not True
           for line in services):
        return None
    codes = {line["code"] for line in services}
    return ({**result, "collection_blocker": None, "financial_gaps": [
        gap for gap in result.get("financial_gaps") or [] if gap != "service_coverage"],
        "lines": [row for row in result.get("lines") or [] if row["code"] in codes]}, services)


def _eligible(result: dict, practice_id: str, payer: dict, selected: list[dict], payload: dict) -> list[dict]:
    scope = result.get("_pricing_scope") or {}
    candidates = scope.get("arrival_scenarios") or []
    has_arrival_amount = (result.get("collection") or {}).get("amount_cents") is not None
    if not scope.get("payer_answer_scope") and (has_arrival_amount or not candidates):
        return []
    paid = _permitted_payments(result, practice_id, payer, selected, payload)
    execution = prebooking_runtime.current.get()
    if (paid is not None and execution and execution.job_id and not execution.context.get("patient_portal")
            and set(result.get("financial_gaps") or []) <= {"deductible", "out_of_pocket", "calculation_evidence", "cost_sharing"}
            and (verification := scope.get("payer_answer_scope"))):
        result["_payer_answer_scope"] = {**verification, "paid_cents": paid, "payer_id": payer["stediId"]}
    if has_arrival_amount:
        return []  # Keep a supported arrival amount while allowing scoped answers to resolve remaining liability.
    eligible = []
    for candidate in candidates:
        component = _component_projection(result, selected, candidate)
        # A signed member-share restriction permits a mathematically proven
        # minimum when every rate is an applicable contracted allowance.
        # It does not authorize the same amount using a generic fee reference.
        exact = (candidate["basis"] == "contracted" and bool(candidate.get("rate_bases"))
                 and set(candidate["rate_bases"]) <= prebooking_invariants._EXACT_RATE_BASES)
        payments = paid if paid is not None else (
            _permitted_payments(component[0], practice_id, payer, component[1], payload,
                                exact_contracted_share=exact) if component else
            _permitted_payments(result, practice_id, payer, selected, payload, exact_contracted_share=True) if exact else None)
        if payments is None or candidate["minimum_cents"] <= payments:
            continue
        if candidate["basis"] == "contracted" or prebooking_knowledge.reference_member_estimate_allowed(
                payer, candidate.get("rate_bases") or []):
            eligible.append({**candidate, "amount_cents": candidate["minimum_cents"] - payments,
                             "partial_service_coverage": bool(component and paid is None)})
    return eligible


def proposals(estimate: dict | None) -> dict:
    candidates = ((estimate or {}).get("_pricing_scope") or {}).get("arrival_scenarios") or []
    return {f"rule_{index}": {key: value for key, value in item.items() if key != "benefit_evidence_ids"}
            for index, item in enumerate(candidates, 1)}


def research_proposal(estimate: dict | None, rule: str | None) -> None:
    if estimate and (proposed := proposals(estimate).get(rule)):
        estimate["_research_arrival_rule"] = proposed["service_ids"]
        if execution := prebooking_runtime.current.get():
            execution.financial_proposal = proposed["service_ids"]


_EVIDENCE_TOOLS = {
    "inspect_raw_271", "read_clinical_library", "discover_plan_identity", "research_plan_documents",
    "find_library_documents", "search_library_document", "find_public_documents", "read_public_document",
    "apply_document_rule", "read_historical_claim_evidence", "read_financial_policy", "read_clinical_orders",
    "check_medicare_protection", "check_payer_coordination", "verify_secondary_benefits",
    "targeted_service_inquiry", "targeted_category_inquiry",
}


def can_review_sources(actions) -> bool:
    execution = prebooking_runtime.current.get()
    return bool(execution and not execution.financial_cross_review_done
                and execution.seconds_left() >= 12 and _EVIDENCE_TOOLS.intersection(actions))


async def request_additional_evidence(estimate: dict | None, rule: str | None, actions: list[str],
                                      gaps: set[str], attempts: dict) -> str | None:
    """Let the billing role challenge a proposal using one still-available source."""
    researcher = prebooking_runtime.current.get()
    eligible = sorted(_EVIDENCE_TOOLS.intersection(actions))
    if (not can_review_sources(eligible) or (estimate or {}).get("qmb_protected")
            or (estimate or {}).get("cost_share_protected")):
        return None
    researcher.financial_cross_review_done = True
    analyst = prebooking_runtime.Execution(
        {"role": "billing_decision_specialist"}, role="billing_decision_specialist",
        trace_step=researcher.trace_step, job_attempt=researcher.job_attempt)
    tool, reference = await analyst.select(["request_financial_evidence", "continue_financial_review"], {
        "research_proposal": rule, "candidates": proposals(estimate),
        "remaining_liability_gaps": sorted(gaps), "attempts": attempts,
        **decision_facts(estimate),
        "available_source_checks": {name: prebooking_runtime.TOOLS[name] for name in eligible},
        "tool_inputs": {"request_financial_evidence": {"topic": eligible}},
    })
    requested = analyst.arguments.get("topic") if tool == "request_financial_evidence" else None
    if requested in eligible:
        analyst.record(reference, "research_requested")
        collection_event("prebooking_financial_evidence_requested", stage="financial_evidence",
                         source="billing_decision_specialist", outcome="requested", tool_arguments={"topic": requested})
        return requested
    return None


async def review(result: dict, practice_id: str, payer: dict, selected: list[dict], payload: dict) -> bool:
    """Give a second native session a choice among validated financial candidates."""
    try:
        candidates = await run_in_threadpool(_eligible, result, practice_id, payer, selected, payload)
    except (DatabaseError, RuntimeError):
        return False
    if not candidates:
        return False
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
            **decision_facts(result),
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
    return source == "billing_decision_specialist"


def decision_facts(estimate: dict | None) -> dict:
    """Share actual calculation evidence without patient or raw 271 identifiers."""
    estimate = estimate or {}
    collection = estimate.get("collection") or {}
    scope = estimate.get("_pricing_scope") or {}
    return {"financial_state": prebooking_evidence.pricing_facts(estimate),
            "coverage": (estimate.get("coverage") or {}).get("status"),
            "clinical_order_status": estimate.get("clinical_order_status"),
            "planning_provisional": bool(estimate.get("planning_provisional")),
            "fixed_diagnostic_day_copay": scope.get("fixed_diagnostic_day_copay"),
            "combined_copay": scope.get("combined_copay"),
            "network": estimate.get("network_status"),
            "protected": bool(estimate.get("qmb_protected") or estimate.get("cost_share_protected")),
            "collection_blocked": bool(estimate.get("collection_blocker")),
            "prior_payment_cents": ((scope.get("review") or {}).get("payments") or {}).get("amount_cents"),
            "calculated_collection": {key: collection.get(key) for key in ("basis", "decision", "amount_cents")},
            **prebooking_benefit_review.completeness(estimate)}


async def finalize_with_review(result: dict, practice_id: str, payer: dict, service_date: str,
                               selected: list[dict], payload: dict) -> dict:
    researcher = prebooking_runtime.current.get()
    evidence_facts = {**decision_facts(result), "remaining_liability_gaps": result.get("financial_gaps") or [],
                      "electronic_recovery_outcomes": (result.get("_financial_recovery") or {}).get("attempts") or {}}
    recovery_pending = (result.get("benefit_review") or {}).get("stop_reason") in {"request_deadline", "tool_budget_exhausted"}
    if (researcher and evidence_facts["financial_state"] and not recovery_pending
            and not researcher.financial_research_selected and researcher.seconds_left() > 11.2):
        researcher.role = "insurance_researcher"
        tool, ref = await researcher.select(["review_calculated_evidence"], evidence_facts)
        researcher.record(ref, "evidence_reviewed" if tool else "source_unavailable")
    native_candidate = await review(result, practice_id, payer, selected, payload)
    completed = await run_in_threadpool(prebooking_cash.finalize, result, practice_id, payer, service_date, selected, payload)
    if not researcher or not (completed.get("collection") or {}).get("decision"):
        return completed
    benefit_review = completed.setdefault("benefit_review", {}) or {}
    completed["benefit_review"] = benefit_review
    if recovery_pending:
        return completed  # The next authorized lease resumes the source checks.
    facts = {**evidence_facts, "final_decision": {key: completed["collection"].get(key)
                      for key in ("basis", "decision", "amount_cents", "estimated_patient_responsibility_cents")},
             "remaining_liability_gaps": completed.get("financial_gaps") or []}
    if native_candidate and (result.get("_selected_arrival_scenario") or {}).get("amount_cents") == completed["collection"]["amount_cents"]:
        benefit_review["billing_review"] = "native_scenario_selected"
    elif researcher.seconds_left() > 5.6:
        analyst = prebooking_runtime.Execution({"role": "billing_decision_specialist"},
            role="billing_decision_specialist", trace_step=researcher.trace_step + 1, job_attempt=researcher.job_attempt)
        options = {"decision": [completed["collection"]["decision"]],
                   "dependency": facts["remaining_liability_gaps"] or ["none"]}
        tool, ref = await analyst.select(["confirm_calculated_arrival"],
            {**facts, "tool_inputs": {"confirm_calculated_arrival": options}})
        analyst.record(ref, "decision_reviewed" if tool else "source_unavailable")
        benefit_review["billing_review"] = "native_confirmed" if tool else "calculator_fallback"
        if tool:
            benefit_review["reviewed_dependency"] = analyst.arguments["dependency"]
    else:
        benefit_review["billing_review"] = "calculator_fallback"
        if researcher.job_id and researcher.job_attempt < 4:
            benefit_review["stop_reason"] = "request_deadline"
    return completed
