"""Check a verified home plan for an unresolved procedure, without replacing the issuer's visit."""
from __future__ import annotations

import asyncio

from app.insurance import (
    commercial, identity, prebooking, prebooking_evidence, prebooking_recovery,
    prebooking_requirements, prebooking_runtime, prebooking_transaction_lookup as lookup,
    stedi_cpt_authorization, visit_estimate,
)
from app.insurance.stedi_benefits.linked import same_member_and_medical_plan
from app.logs.collection_audit import collection_event


def _home_matches(primary: dict, fresh: dict, route: dict, details: dict, npi: str, day: str) -> bool:
    """An alternate must match the original member, provider, medical product and group."""
    if (not prebooking_requirements.same_payer(fresh, route)
            or (fresh.get("provider") or {}).get("npi") != npi
            or not prebooking.matches_identity(fresh, details)
            or prebooking_recovery.warning_actions(fresh)
            or prebooking.evaluate(fresh, details, day)["status"] != "active_today"):
        return False
    first, second = commercial.plan_details(primary), commercial.plan_details(fresh)
    group = identity.normalized(first.get("group_number"))
    if not group or group != identity.normalized(second.get("group_number")):
        return False
    # Compare identity and product separately from the intentionally different route.
    return same_member_and_medical_plan(primary, {**fresh, "payerId": primary.get("payerId")})


async def _exact_reply(client, details, route, provider, day, line, pos, ids):
    code = line["code"]
    category = visit_estimate.service_type(code, {}) or "30"
    body = prebooking.request_body(details, route, provider, service_type=category, service_date=day)
    body["encounter"]["services"] = [{"system": "CPT" if code.isdigit() else "HCPCS", "value": code}]
    body["encounter"]["placeOfService"] = {"code": pos}
    aliases = {key: identity.normalized(route["stediId"]) for key in prebooking_requirements.route_ids(route)}
    try:
        matches = await asyncio.wait_for(lookup.retained_exact(client, body, day=day, aliases=aliases), 12)
    except TimeoutError:
        matches = None
    if matches is None:
        return {"outcome": "history_unavailable"}
    retained = lookup._bound_reply(matches, body, details, route, bind_provider=True)
    if matches and not retained:
        return {"outcome": "unbound_receipt"}
    if retained and retained.get("outcome") != "complete":
        return retained
    # An exact receipt already matches the corrected identity, even if eCW supplied it.
    if retained:
        details = {**details, "_fresh_payer_identity": False}
    return await prebooking_recovery.check(client, details, route, provider, day, ids, category,
        procedure=line, pos=pos, retained_lookup=False, retained_reply=retained)


async def recover(client, details, payer, provider, day, line, pos, ids, evidence, current):
    """Use the home route once, only after an authorization-only issuer reply."""
    code = line["code"]
    inquiry = (evidence.get("_prebooking_inquiry_facts") or {}).get(code) or {}
    previous = evidence.get("_prebooking_home_checks") or {}
    execution = prebooking_runtime.current.get()
    scope = (current or {}).get("_pricing_scope") or {}
    terms = ((scope.get("priced_rows") or {}).get(line["id"]) or {}).get("benefits") or {}
    if (not execution or not execution.practice_id or not client or not pos or line.get("modifiers")
            or line["id"] in previous or inquiry.get("scope") != "authorization_only"
            or terms.get("service_coverage_confirmed") is False
            or (terms.get("service_coverage_confirmed") is True and terms.get("authorization_signal") in {"required", "not_required"})
            or not identity.patient_benefits_bound(scope.get("comparison") or {})
            or (current or {}).get("network_status") != "in_network"
            or any((current or {}).get(key) for key in ("qmb_protected", "cost_share_protected", "original_medicare"))
            or any(evidence.get(key) for key in ("_prebooking_raw_conflicts", "_prebooking_additional_financial_conflict"))
            or "uncertain" in execution.transaction_states.values()):
        return evidence, None
    plan = commercial.plan_details(evidence)
    verifier = plan.get("verification_payer") or {}
    if not verifier.get("payer_id") or not plan.get("group_number") or len(plan.get("names") or []) != 1:
        return evidence, None
    route = await prebooking_recovery.benefits_administrator(evidence, payer, provider["npi"], client.settings.api_key)
    if (not route or prebooking_requirements.same_route(payer, route)
            or not prebooking_requirements.route_contains(route, verifier["payer_id"])
            or (route.get("transactionSupport") or {}).get("eligibilityCheck") not in {"SUPPORTED", "ENROLLMENT_REQUIRED"}):
        return evidence, None
    reply = await _exact_reply(client, details, route, provider, day, line, pos, ids)
    status = reply["outcome"]
    bound = None
    if status == "complete":
        fresh = prebooking_recovery.payload_of(reply)
        if _home_matches(evidence, fresh, route, details, provider["npi"], day):
            bound = prebooking_evidence.bind_cpt(reply, fresh, details, route, provider["npi"], day, line, pos)
            status = "procedure_bound" if bound else "member_terms_unavailable"
        else:
            status = "member_plan_unbound"
    if reply.get("submission_state") == "uncertain":
        status = "uncertain_submission"
    result = {"code": code, "status": status, "plan": route.get("displayName"), "source": "retained" if reply.get("submission_state") == "reconciled" else "home_plan",
              "home_payer": route["stediId"]}
    collection_event("prebooking_home_plan_inquiry", stage="financial_evidence", outcome=status,
                     source=result["source"], query_kind="cpt_benefits")
    return {**evidence, "_prebooking_home_checks": {**previous, line["id"]: result}}, bound


def research_pending(result: dict) -> bool:
    review = result.get("benefit_review") or {}
    checks = review.get("home_plan_checks") or []
    return bool(checks and (review.get("stop_reason") in {"request_deadline", "tool_budget_exhausted"}
                           or any(row["status"] in {"uncertain_submission", "history_unavailable"} for row in checks)))


def remaining_checks(result: dict, reasons: list[str]) -> dict[str, list[str]]:
    """Scope the last resort to unanswered prerequisites, independent of the office copay."""
    pending = {}
    for row in (result.get("benefit_review") or {}).get("home_plan_checks") or []:
        code = row["code"]
        if row["status"] not in {"member_terms_unavailable", "procedure_bound"}:
            continue
        fields = [key for key in ("coverage", "referral", "authorization")
                  if any(reason.startswith("Verify") and f"CPT {code}" in reason and key in reason
                         for reason in reasons)]
        if fields:
            pending[code] = fields
    return pending


def scheduling_reasons(result: dict, reasons: list[str]) -> list[str]:
    pending = remaining_checks(result, reasons)
    if not pending:
        return reasons
    remaining = [reason for reason in reasons if not (reason.startswith("Verify") and
                 any(f"CPT {code}" in reason and any(key in reason for key in fields)
                     for code, fields in pending.items()))]
    for code, fields in pending.items():
        plan = next(row.get("plan") for row in result["benefit_review"]["home_plan_checks"] if row["code"] == code)
        remaining.append(f"CPT {code}: Stedi checked both the local plan and {plan or 'the home plan'}. "
                         f"Still needed from the payer: {', '.join(fields)}.")
    return remaining


def add_questions(result: dict, questions: dict, impacts: dict) -> None:
    """Use the remaining scheduling questions, even if the financial gaps omit them."""
    reasons = (result.get("booking_readiness") or {}).get("reasons") or []
    for code, fields in remaining_checks(result, reasons).items():
        if "coverage" in fields:
            questions[f"Is CPT {code} covered in network for this member at this office on the visit date?"] = impacts["service_coverage"]
        if "referral" in fields:
            questions[f"Does CPT {code} require a referral for this member?"] = impacts["payer_requirements"]
        if "authorization" in fields:
            questions[f"For CPT {code}, is prior authorization required or is clinical review optional? Which plan handles it?"] = impacts["payer_requirements"]
