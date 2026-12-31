"""Last-resort investigation for unresolved pre-booking decisions across payers."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Awaitable, Callable

import httpx
from botocore.exceptions import BotoCoreError, ClientError
from fastapi.concurrency import run_in_threadpool
from psycopg import Error as DatabaseError

from app.insurance import (commercial, identity, prebooking, prebooking_271, prebooking_claim_evidence, prebooking_identity,
                           prebooking_ecw, prebooking_knowledge, prebooking_rejections,
                           prebooking_requirements, prebooking_runtime, prebooking_secondary, stedi_payers)
from app.logs.collection_audit import collection_event

ROLE = "prebooking_recovery_specialist"
SOURCE_ERRORS = (httpx.HTTPError, DatabaseError, BotoCoreError, ClientError, RuntimeError,
                 TypeError, ValueError, KeyError, AttributeError, OSError, asyncio.TimeoutError)


@dataclass
class Finding:
    """Only the summary crosses the model boundary. The callable stays on the server."""
    summary: dict
    apply: Callable[[], Awaitable] | None = None


async def investigate(stage: str, facts: dict, tools: dict, dependencies: list[str]):
    """Offer each read once. A specialist can only delegate an evidence-backed change."""
    parent = prebooking_runtime.current.get()
    if not parent or stage in parent.stall_history or parent.seconds_left() < 5.6:
        return None
    trace = parent.stall_history[stage] = {"actions": [], "dependency": None, "outcome": "investigating"}
    specialist = prebooking_runtime.Execution({"stage": stage}, role=ROLE, job_attempt=parent.job_attempt)
    findings = {}
    available = dict(tools)
    while parent.seconds_left() > 5.6:
        actions = [name for name, finding in findings.items() if finding.apply]
        # Do not accept an unresolved disposition before the relevant independent sources have run.
        choices = list(available)
        if actions or not choices:
            choices.append("resolve_stall")
        options = {"resolve_stall": {"action": actions or ["hold"], "dependency": dependencies}}
        specialist.trace_step = parent.trace_step = parent.trace_step + 1
        name, ref = await specialist.select(choices, {
            **facts, "findings": {key: item.summary for key, item in findings.items()},
            "tool_inputs": options if "resolve_stall" in choices else {},
        })
        if not name:
            trace["outcome"] = "model_unavailable"
            break
        if name == "resolve_stall":
            action = specialist.arguments["action"]
            trace["dependency"] = specialist.arguments["dependency"]
            if action == "hold":
                trace["outcome"] = "unresolved"
                specialist.record(ref, "unresolved", {"dependency": trace["dependency"]})
                break
            change = findings[action]
            if "uncertain" in parent.transaction_states.values():
                trace["outcome"] = "submission_uncertain"
                specialist.record(ref, trace["outcome"])
                break
            resume = "resume_eligibility_recovery" if stage == "eligibility" else "resume_financial_recovery"
            parent.role = "eligibility_identity_specialist" if stage == "eligibility" else "insurance_researcher"
            # The receiving role sees the proposed change and its justification before execution.
            parent.trace_step += 1
            tool, delegated = await parent.select([resume], {
                "blocker": trace["dependency"], "source": action, "verified_change": change.summary,
                "success": "active_bound_coverage" if stage == "eligibility" else "supported_collection",
            })
            if not tool:
                trace["outcome"] = "handoff_unavailable"
                specialist.record(ref, trace["outcome"])
                break
            try:
                with parent.tool_exchange(delegated, tool):
                    result = await asyncio.wait_for(change.apply(), timeout=parent.seconds_left())
            except SOURCE_ERRORS:
                result = None
            trace["outcome"] = "revised" if result is not None else "unchanged"
            parent.record(delegated, trace["outcome"])
            specialist.record(ref, trace["outcome"])
            collection_event("prebooking_stall_handoff", stage=stage, source=action,
                             resource=parent.role, outcome=trace["outcome"], reason_code=trace["dependency"])
            if result is not None:
                return result
            # A failed correction cannot be repeated. Let the specialist use another source.
            findings[action] = Finding({"status": "correction_unconfirmed"})
            trace["outcome"] = "investigating"
            continue
        read = available.pop(name)
        try:
            finding = await asyncio.wait_for(read(), timeout=min(18, parent.seconds_left() - 5))
        except SOURCE_ERRORS:
            finding = Finding({"status": "source_unavailable"})
        findings[name] = finding
        outcome = finding.summary["status"]
        trace["actions"].append({"source": name, "outcome": outcome})
        specialist.record(ref, outcome, finding.summary)
        collection_event("prebooking_stall_action", stage=stage, source=name, resource=ROLE, outcome=outcome)
    if trace["outcome"] == "investigating":
        trace["outcome"] = "deadline"
    collection_event("prebooking_stall_action", stage=stage, source="resolve_stall", resource=ROLE,
                     outcome=trace["outcome"], reason_code=trace["dependency"])
    return None


def receipt_summary(payload, day, details, npi):
    """Extract only validated, patient-safe status, scope and balance facts."""
    raw, _, repeat = prebooking_271._segments(payload.get("x12"))
    terms = commercial.normalize_stedi_271(payload, "30", False, service_date=day)
    from app.insurance import prebooking_hets
    return {
        "status": prebooking.evaluate(payload, details, day)["status"],
        "date_echo": terms.get("service_date_matches"),
        "medical_period": (terms.get("coverage_evidence") or {}).get("status"),
        "provider_matches": (payload.get("provider") or {}).get("npi") == npi,
        "patient_matches": prebooking.matches_identity(payload, details),
        "raw_financial_rows": sum(row[0] == "EB" and row[1:2] in (["A"], ["B"], ["C"], ["G"]) for row in raw),
        "active_part_b": stedi_payers.active_part_b_271(payload, day),
        "complete_hets": prebooking_hets.complete_hets_for_request_date(raw, repeat, day),
        "rejections": sorted(prebooking_rejections.codes(payload)),
        "qmb_status": terms.get("qmb_status"),
    }


async def retained_receipts(client, details, payer, provider, day, intent, original):
    """Check exact medical and planned service scopes without generating a payer POST."""
    from app.insurance import prebooking_transaction_lookup as lookup
    if not provider.get("npi") or not details.get("member_id"):
        return Finding({"status": "unbound_request"})
    body = prebooking.request_body(details, payer, provider, service_date=intent)
    aliases = {key: identity.normalized(payer["stediId"]) for key in prebooking_requirements.route_ids(payer)}
    planned = details.get("_prebooking_hets_visit_scope") or details.get("_prebooking_office_visit_scope")
    general, office = [], []
    matches = await lookup.retained_exact(client, body, day=day, aliases=aliases, planned_visit=planned,
                                          general_matches=general if planned else None,
                                          office_matches=office if planned and planned.get("office_only") else None)
    if matches is None:
        return Finding({"status": "history_unavailable"})
    groups = [matches, general, office]
    summaries = [receipt_summary(row, day, details, provider["npi"]) for group in groups for row in group]
    if not summaries:
        return Finding({"status": "no_matching_receipts"})
    if any(not lookup.equivalent_receipts(group) for group in groups):
        return Finding({"status": "conflicting_receipts", "receipts": summaries})
    status = "reviewed"
    candidate = None
    for group in groups:
        if not group:
            continue
        reply = lookup._bound_reply(group, body, details, payer, bind_provider=True)
        if not reply or reply["outcome"] != "complete":
            continue
        doc = reply["payload"]
        if doc.get("id") == original.get("id") or prebooking_rejections.warning_actions(doc):
            continue
        if prebooking.evaluate(doc, details, day)["status"] == "active_today":
            if candidate and not lookup.equivalent_receipts([candidate["payload"], doc]):
                return Finding({"status": "conflicting_receipts", "receipts": summaries})
            candidate = reply
    if any(row["status"] == "inactive_today" for row in summaries):
        candidate = None
        status = "inactive_or_conflicting"
    if any(row["date_echo"] is False for row in summaries) and not candidate:
        status = "service_date_mismatch"
    if candidate:
        async def use_receipt():
            return candidate
        return Finding({"status": "verified_alternate_receipt", "receipts": summaries}, use_receipt)
    return Finding({"status": status, "receipts": summaries})


async def policy_read(practice, payer, payload, day, gaps, network=None):
    rules = prebooking_knowledge.for_scope(payer, payload, set(gaps), practice_id=practice, network=network)
    from app.insurance import prebooking_collection
    policy = await run_in_threadpool(prebooking_collection.configured_policy, practice, payer["stediId"])
    return Finding({"status": "policy_reviewed", "rules": rules, "collection_mode": policy.get("mode"),
                    "visit_year": day[:4]})


async def eligibility(client, details, payer, provider, response, day, inquiry_date, practice, attempts,
                      confirm_candidate, *, can_read_chart, context, check_ids, trial_coverage, stopped):
    from app.insurance import prebooking_recovery
    payload = prebooking_rejections.payload_of(response)
    if (trial_coverage == "inactive_today" or stopped == "request_deadline"
            or response.get("submission_state") == "uncertain" or details.get("_prebooking_identity_lookup_conflict")
            or not provider.get("npi") or response.get("outcome") == "retained_receipt_conflict"):
        return None
    cause = prebooking_rejections.failure_kind(response)
    dependencies = [cause or "incomplete_payer_evidence"]
    summary = receipt_summary(payload, day, details, provider["npi"])
    if summary["date_echo"] is False:
        dependencies = ["visit_date"]
    if prebooking_secondary.protection_relevant(payload) and "billing_protection" not in dependencies:
        dependencies.append("billing_protection")
    tools = {}
    async def receipts():
        finding = await retained_receipts(client, details, payer, provider, day, inquiry_date, payload)
        if finding.apply:
            async def apply():
                reply = await finding.apply()
                prebooking_recovery.track_check(check_ids, reply)
                return details, payer, provider, reply
            return Finding(finding.summary, apply)
        return finding
    tools["review_retained_inquiries"] = receipts
    if (summary["date_echo"] is False and not inquiry_date and not response.get("retained_request_scope")
            and response.get("outcome") == "complete" and not summary["rejections"]
            and summary["provider_matches"] and summary["patient_matches"]
            and prebooking_requirements.same_payer(payload, payer) and not prebooking_rejections.warning_actions(payload)
            and not prebooking_requirements.missing(details, payer)):
        async def dated_inquiry():
            from app.insurance import prebooking_transaction_lookup as lookup
            request = prebooking.request_body(details, payer, provider, service_date=day)
            aliases = {key: identity.normalized(payer["stediId"]) for key in prebooking_requirements.route_ids(payer)}
            matches = await lookup.retained_exact(client, request, day=day, aliases=aliases)
            if matches is None:
                return Finding({"status": "history_unavailable"})
            if matches:
                return Finding({"status": "dated_inquiry_already_submitted"})

            async def apply():
                revised = await prebooking_recovery.check(client, details, payer, provider, day, check_ids)
                fresh = prebooking_rejections.payload_of(revised)
                if (revised.get("outcome") == "complete" and prebooking_requirements.same_payer(fresh, payer)
                        and (fresh.get("provider") or {}).get("npi") == provider["npi"]
                        and not prebooking_rejections.warning_actions(fresh)
                        and prebooking.evaluate(fresh, details, day)["status"] == "active_today"):
                    return details, payer, provider, revised
                return None
            return Finding({"status": "explicit_visit_date_missing"}, apply)
        tools["correct_visit_date"] = dated_inquiry
    if can_read_chart:
        async def chart():
            policy = await prebooking_ecw.corroborate(practice, details, payer, day)
            if not policy or not policy.get("source"):
                return Finding({"status": "no_bound_chart_policy"})
            if policy.get("multiple"):
                return Finding({"status": "multiple_chart_policies"})
            if identity.normalized(policy.get("member_id")) != identity.normalized(details.get("member_id")):
                return Finding({"status": "different_member_requires_reconciliation"})
            saved = await prebooking_ecw.saved_coverage(policy, payer, day)
            change = {**details, **prebooking_identity._projection(policy), "_recovered_ecw_policy": policy}
            if prebooking_rejections.correctable(payload):
                original = prebooking.request_body(details, payer, provider, service_date=inquiry_date)
                corrected = prebooking.request_body(change, payer, provider, service_date=inquiry_date)
                if corrected != original and not prebooking_requirements.missing(change, payer):
                    from app.insurance import prebooking_transaction_lookup as lookup
                    aliases = {key: identity.normalized(payer["stediId"]) for key in prebooking_requirements.route_ids(payer)}
                    matches = await lookup.retained_exact(client, corrected, day=day, aliases=aliases)
                    if matches is None:
                        return Finding({"status": "history_unavailable"})
                    if matches:
                        return Finding({"status": "corrected_request_already_submitted"})
                    return Finding({"status": "verified_subscriber_correction"},
                                   lambda: confirm_candidate(change, payer, chart_replacement=True))
            return Finding({"status": "chart_policy_matched", "saved_eligibility": saved.get("active")})
        tools["check_chart_coverage"] = chart
    # The final eligibility response gets the full protection workflow when the MA date is wrong.
    if context and summary["date_echo"] is not False and prebooking_secondary.protection_relevant(payload):
        tools["check_program_protection"] = lambda: protection(
            client, details, payload, context, day, inquiry_date, check_ids, practice, payer, can_read_chart)
    tools["review_applicable_policy"] = lambda: policy_read(practice, payer, payload, day, dependencies)
    return await investigate("eligibility", {"blocker": dependencies, "attempts": attempts, "response": summary},
                             tools, dependencies)


async def protection(client, details, payload, context, day, inquiry_date, check_ids, practice, payer, can_read_chart):
    from app.insurance import prebooking_protection_identity
    members = prebooking_secondary.medicare_member_identifiers(payload, details)
    if not members and can_read_chart:
        policy = await prebooking_ecw.corroborate(practice, details, payer, day) or {}
        chart, _ = prebooking_protection_identity.chart_identifiers(policy, details, day)
        history, _ = await run_in_threadpool(prebooking_protection_identity.retained_identifiers,
                                             practice, details, payer, policy)
        members.update(chart | history)
    if len(members) != 1:
        return Finding({"status": "medicare_identifier_conflict" if members else "no_bound_medicare_identifier"})
    result = await prebooking_secondary.verify_medicare_protection(
        client, payload, details, context, day, inquiry_date, check_ids, verified_member=next(iter(members)),
        retained_only=True)
    return Finding({"status": (result or {}).get("status", "no_bound_protection_evidence")})


async def financial(current, evidence, client, practice, payer, provider, context, details, day, inquiry_date,
                    lines, registered, check_ids, gaps, recovery, price, portal):
    """Keep the original estimate unless a material, independently verified change survives repricing."""
    from app.insurance import (prebooking_benefit_review, prebooking_evidence, prebooking_saved_financials,
                               prebooking_clinical_evidence, payer_allowance)
    if not current or current.get("qmb_protected") or current.get("cost_share_protected"):
        return None
    if prebooking_benefit_review.public_noncoverage(current):
        return None
    supported = prebooking_benefit_review.supported_collection(current)
    collection = current.get("collection") or {}
    if supported and (collection.get("basis") != "independent_component" or not gaps):
        return None
    if not provider.get("npi") or not context or not prebooking.matches_identity(evidence, details):
        return None
    scope = current.get("_pricing_scope") or {}
    benefits = scope.get("benefits") or {}
    terms = [row.get("benefits") or {} for row in (scope.get("priced_rows") or {}).values()]
    visit_lines = lines
    if supported:
        # The office copay is settled. Research the remaining services without
        # reopening this decision or retrying an equivalent payer request.
        from app.insurance import prebooking_booking, prebooking_payer_call
        lines = prebooking_payer_call._unresolved_services(current, lines)
        checks = prebooking_booking._service_checks(lines, scope, current.get("network_status"))
        if any("referral" in check or "authorization" in check for check in checks):
            gaps = set(gaps) | {"payer_requirements"}
    dependencies = sorted(gaps) or ["calculation_evidence"]
    if "payer_requirements" in gaps:
        dependencies = [key for key in ("referral", "authorization")
                        if any(row.get(key + "_signal") == "required" for row in terms)] or dependencies
    tools = {}
    async def receipts():
        summary = receipt_summary(evidence, day, details, provider["npi"])
        summary["service_scopes"] = sorted((evidence.get("_service_payloads") or {}).keys())
        summary["financial_terms"] = [{k: row.get(k) for k in (
            "copay_cents", "oop_remaining_cents", "deductible_remaining_cents", "coinsurance_percent",
            "referral_signal", "authorization_signal", "service_coverage_confirmed")} for row in terms]
        if summary["active_part_b"] and summary["complete_hets"] and not summary["raw_financial_rows"]:
            summary["status"] = "part_b_active_financial_rows_absent"
        if not evidence.get("x12") or "inspect_raw_271" in recovery.attempts:
            return Finding(summary)
        raw = prebooking_271.recover(evidence, details, provider["npi"])
        if (raw and not raw.get("_prebooking_raw_conflicts")
                and prebooking_evidence.signature(raw) != prebooking_evidence.signature(evidence)):
            return Finding({**summary, "status": "new_bound_271_rows"}, lambda: recalculate(raw))
        return Finding(summary)

    async def recalculate(updated):
        revised = await price(updated)
        return (revised, updated) if revised is not None else None

    tools["review_retained_inquiries"] = receipts
    if "payer_requirements" in gaps or "service_coverage" in gaps:
        async def requirements():
            from app.insurance import prebooking_service_research
            return Finding(prebooking_service_research.review(current, evidence, lines, day, context))
        tools["review_service_requirements"] = requirements
    if "billing_protection" in gaps and prebooking_secondary.protection_relevant(evidence):
        async def check_protection():
            proof = await prebooking_secondary.verify_medicare_protection(
                client, evidence, details, context, day, inquiry_date, check_ids, retained_only=True)
            if not proof or proof.get("status") not in {"qmb", "not_qmb"}:
                return Finding({"status": "no_bound_protection_evidence"})
            return Finding({"status": proof["status"]},
                           lambda: recalculate({**evidence, "_prebooking_medicare_protection": proof}))
        tools["check_program_protection"] = check_protection

    async def chart_policy():
        if registered.get("source"):
            return registered
        return await prebooking_ecw.corroborate(practice, details, payer, day) or {}

    if not portal and "payer_requirements" in gaps:
        async def approval():
            policy = await chart_policy()
            review = await run_in_threadpool(prebooking_saved_financials.review, practice, details, context,
                payer["stediId"], day, visit_lines, (scope.get("comparison") or {}).get("binding"),
                payer_allowance.product_binding(benefits.get("plan_details") or {}))
            approvals = {line["id"]: (review.get("lines") or {}).get(line["id"]) or {} for line in lines
                         if line.get("id") in (review.get("lines") or {})}
            orders = await prebooking_clinical_evidence.visit_referrals(policy, details, lines, day)
            status = "order_without_approval" if orders else "approval_not_found"
            if not policy.get("source"):
                status = "chart_policy_unavailable"
            if any(row.get("referral") or row.get("authorization") for row in approvals.values()):
                status = "saved_approval_checked"
            summary = {"status": status, "dated_orders": len(orders), "saved_visit_scopes": len(approvals)}
            prior = (scope.get("review") or {}).get("lines") or {}
            if any(row.get(kind) and row[kind] != (prior.get(key) or {}).get(kind)
                   for key, row in approvals.items() for kind in ("referral", "authorization")):
                return Finding({**summary, "status": "new_visit_requirement_evidence"}, lambda: recalculate(evidence))
            return Finding(summary)
        tools["check_visit_approval"] = approval
    if not portal and gaps & {"deductible", "cost_sharing", "billing_protection", "payer_allowance", "clinic_rate"}:
        async def claims():
            policy = await chart_policy()
            if not policy.get("source"):
                return Finding({"status": "chart_policy_unavailable"})
            if "billing_protection" in gaps:
                proof = await prebooking_claim_evidence.qmb_history(practice, details, policy, context, day)
                if proof.get("status") == "qmb":
                    return Finding({"status": "qmb"}, lambda: recalculate({**evidence, "_prebooking_medicare_protection": proof}))
            result = await prebooking_claim_evidence.read(practice, details, policy, payer, context, lines, day,
                                                          product=benefits.get("plan_details") or {})
            return Finding({"status": result.get("status") or "no_claim_evidence",
                            "matching_claims": len(result.get("stedi_allowances") or []),
                            "current_allowance_verified": False})
        if "read_historical_claim_evidence" not in recovery.attempts:
            tools["review_claim_evidence"] = claims
    tools["review_applicable_policy"] = lambda: policy_read(practice, payer, evidence, day, gaps, current.get("network_status"))
    return await investigate("financial", {"blocker": dependencies, "attempts": recovery.attempts,
        "service_terms": prebooking_evidence.pricing_facts(current), "network": current.get("network_status"),
        "prior_decision": collection.get("basis"),
        "supported_arrival_cents": collection.get("amount_cents") if supported else None,
        "remaining_services": [line["code"] for line in lines]}, tools, dependencies)


async def check_terminal(response, value, staff):
    """Catch early identity, provider, route and calculation exits outside the normal recovery loops."""
    import json
    execution = prebooking_runtime.current.get()
    if not execution or response.status_code != 200:
        return response
    answer = json.loads(response.body)
    if not execution.stall_history and execution.seconds_left() >= 5.6:
        await terminal_investigation(answer, value, staff, execution)
    if execution.stall_history:
        review = answer.get("benefit_review") or {}
        review["stall_recovery"] = execution.stall_history
        answer["benefit_review"] = review
    collection = answer.get("collection") or {}
    if (not answer.get("recovery_pending") and not answer.get("_recovery_continuable")
            and not answer.get("_recovery_restartable") and not answer.get("planning_question")
            and collection.get("decision") not in {"pending", "unavailable"}):
        # The evidence disposition is separate from the instruction at the desk.
        if collection.get("decision") in {"hold", "deferred"}:
            collection["amount_cents"] = 0
        amount = collection.get("amount_cents")
        if type(amount) is int and amount >= 0:
            collection["arrival_action"] = "collect" if amount else "no_payment"
    if not execution.stall_history and "arrival_action" not in collection:
        return response
    from fastapi.responses import JSONResponse
    return JSONResponse(answer, headers={"Cache-Control": "no-store"})


async def terminal_investigation(answer, value, staff, execution):
    from app.insurance import prebooking_bootstrap, prebooking_benefit_review
    decision = (answer.get("collection") or {}).get("decision")
    if (answer.get("recovery_pending") or answer.get("_recovery_continuable") or answer.get("_recovery_restartable")
            or decision not in {"hold", "deferred", "unavailable"} or answer.get("planning_question")
            or (answer.get("coverage") or {}).get("status") == "inactive_today"
            or prebooking_benefit_review.public_noncoverage(answer)):
        return
    reason = answer.get("recovery_reason") or (answer.get("financial_gaps") or ["calculation_evidence"])[0]
    if not isinstance(reason, str) or not reason.replace("_", "").isalnum() or len(reason) > 60:
        reason = "calculation_evidence"
    day = answer.get("checked_on") or prebooking_bootstrap.today()
    payer = {"stediId": value.payer_id, "displayName": value.insurer_text}
    tools = {}
    if reason in {"provider_configuration", "provider_access", "payer_route", "payer_unsupported"}:
        async def configuration():
            setup = await run_in_threadpool(prebooking_bootstrap.configuration,
                                             staff["practice_id"], staff["practice_name"])
            context = prebooking_bootstrap.selected_context(setup[1], value.network_context_id, day, None) if setup else None
            return Finding({"status": "provider_configured" if context else "provider_not_verified"})
        tools["review_provider_configuration"] = configuration
    if not staff.get("patient_self_service") and value.member_id and reason in {
            "patient_identity", "identity_source_unavailable", "identity_not_found", "payer_route", "payer_unsupported"}:
        async def local():
            from app.insurance import prebooking_patient_route
            details = value.model_dump(mode="json")
            retained = await run_in_threadpool(prebooking_patient_route.retained_matches, staff["practice_id"], details)
            cards = await run_in_threadpool(prebooking_patient_route.card_matches, staff["practice_id"], details)
            return Finding({"status": "local_sources_checked", "retained_matches": len(retained), "card_matches": len(cards)})
        tools["check_local_identity"] = local
    tools["review_applicable_policy"] = lambda: policy_read(staff["practice_id"], payer, {}, day, [reason])
    await investigate("terminal", {"blocker": [reason], "decision": decision,
                      "attempts": execution.context.get("completed_steps", {})}, tools, [reason])
