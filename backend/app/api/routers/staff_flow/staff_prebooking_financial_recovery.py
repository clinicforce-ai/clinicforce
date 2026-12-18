"""Recover scoped payer evidence and rerun the existing previsit calculator."""
from __future__ import annotations

import hashlib
import json
import os
from typing import Callable

import httpx
from psycopg import Error as DatabaseError

from fastapi.concurrency import run_in_threadpool

from app.api.routers.staff_flow import prebooking_progress
from app.insurance import (commercial, prebooking, prebooking_271, prebooking_agent, prebooking_benefit_review, prebooking_coordination, prebooking_diagnostics, prebooking_ecw, prebooking_knowledge, prebooking_library, prebooking_secondary,
                           prebooking_recovery, prebooking_requirements, prebooking_runtime, stedi_payers, visit_estimate)
from app.insurance.stedi_benefits.fields import _procedure, _stedi_entries
from app.insurance.stedi_benefits.linked import same_member_and_medical_plan

_PARSE_ERRORS = (ValueError, TypeError, KeyError, AttributeError, IndexError, ArithmeticError)
_PAYER_GAPS = {"plan_product", "provider_network", "cost_sharing", "deductible", "out_of_pocket",
               "payer_allowance", "service_coverage", "payer_requirements", "secondary_coverage",
               "billing_protection", "calculation_evidence"}


def _bind_cpt(reply: dict, primary: dict, details: dict, payer: dict,
              npi: str, day: str, line: dict, pos: str) -> dict | None:
    fresh = prebooking_recovery.payload_of(reply)
    if (reply.get("outcome") != "complete"
            or not prebooking_requirements.same_payer(fresh, payer)
            or (fresh.get("provider") or {}).get("npi") != npi
            or not prebooking.matches_identity(fresh, details)
            or not same_member_and_medical_plan(primary, fresh)
            or prebooking_recovery.warning_actions(fresh)
            or prebooking.evaluate(fresh, details, day)["status"] != "active_today"):
        return None
    fresh = prebooking_271.recover(fresh, details, npi) or fresh
    code = line["code"]
    if line.get("modifiers"):
        return None  # The Stedi JSON procedure inquiry does not accept modifiers.
    pos_rows = [row for row in _stedi_entries(fresh)
                if _procedure(row) == code and row.get("code") in {"1", "status", "A", "B", "C", "D", "G", "I"}
                and (not row.get("placesOfService") or any(
                    place.get("code") == pos for place in row["placesOfService"] if isinstance(place, dict)))]
    if not pos_rows:
        return None
    terms = commercial.normalize_stedi_271(fresh, visit_estimate.service_type(code, {}) or "30",
        False, service_date=day, procedure_code=code, place_of_service=pos, provider_npi=npi)
    if (terms.get("active") is not True or terms.get("service_date_matches") is not True
            or any(terms.get(key) for key in ("coverage_status_conflict", "coverage_dates_invalid", "source_errors"))):
        return None
    return {**fresh, "_service_payloads": {"30": primary}}


async def reprice(calculate: Callable, *, practice_id: str, details: dict, context: dict | None,
                  payer: dict, provider: dict, payload: dict, service_date: str, lines: list[dict],
                  client, check_ids: list[str], unresolved: set, provisional: bool,
                  uncertain: bool, inquiry_date: str | None = None, ecw_policy: dict | None = None, portal: bool = False) -> tuple[dict | None, dict, set]:
    async def price(evidence: dict) -> dict | None:
        prebooking_progress.publish("calculating_collection")
        try:
            return await run_in_threadpool(calculate, practice_id, details, context, payer,
                                           provider, evidence, service_date, lines)
        except (DatabaseError, *_PARSE_ERRORS):
            return None

    current, evidence = await prebooking_runtime.required("calculate_collection", lambda: price(payload)), payload
    registered = ecw_policy or {}
    coordination = {}
    secondary_contact = None
    if provisional:
        return current, evidence, unresolved
    recovered_categories: set[str] = set()
    diagnostic_facts: dict = {}
    coordination_checked = False
    cpt_attempts = set()
    category_attempts = set()

    def gaps_now() -> set:
        gaps = set((current or {}).get("financial_gaps") or [])
        if current is None:
            gaps.add("calculation_evidence")
        if unresolved - recovered_categories:
            gaps.add("service_coverage")
        return gaps

    def complete() -> dict | None:
        if current and (current.get("collection") or {}).get("amount_cents") is not None and not (unresolved - recovered_categories):
            return current
        return None

    def review():
        return prebooking_benefit_review.completeness(current)

    def stop():
        findings = review()
        if complete() and not findings["missing_fields"] and not findings["conflicting_accumulators"]:
            return "benefits_reconciled"
        return None

    async def inspect_raw():
        nonlocal current, evidence
        primary = prebooking_271.recover(evidence, details, provider["npi"])
        prior_services = evidence.get("_service_payloads") or {}
        services = {category: recovered for category, source in prior_services.items()
                    if (recovered := prebooking_271.recover(source, details, provider["npi"]))}
        if primary is None and not services:
            return None
        candidate = {**(primary or evidence), "_service_payloads": {**prior_services, **services}}
        result = await price(candidate)
        if result is not None:
            current, evidence = result, candidate
            return complete()
        return None

    async def targeted_check():
        nonlocal current, evidence, uncertain
        gaps = gaps_now()
        # A different scoped inquiry can add exact evidence. A submission with
        # an uncertain outcome stops further payer traffic in this request.
        pos = (context or {}).get("place_of_service")
        if not pos:
            return None
        candidate = dict(evidence.get("_procedure_payloads") or {})
        attempted_categories = set()
        for line in lines:
            category = visit_estimate.service_type(line["code"], {})
            if line.get("modifiers") or line["id"] in cpt_attempts or line["id"] in candidate:
                continue
            if unresolved and category not in unresolved and not (gaps - {"service_coverage"}):
                continue
            cpt_attempts.add(line["id"])
            reply = await prebooking_recovery.check(client, details, payer, provider, inquiry_date or service_date,
                check_ids, category or "30", procedure=line, pos=pos)
            if prebooking_recovery.failure_kind(reply) == "uncertain_submission":
                uncertain = True
                break
            bound = _bind_cpt(reply, evidence, details, payer, provider["npi"], service_date, line, pos)
            if bound:
                candidate[line["id"]] = bound
                attempted_categories.add(category)
            break  # Recalculate after this scoped inquiry before choosing another line.
        if candidate:
            revised = {**evidence, "_procedure_payloads": candidate}
            result = await price(revised)
            if result is not None:
                current, evidence = result, revised
                recovered_categories.update(category for category in attempted_categories
                    if all(line["id"] in candidate for line in lines
                           if visit_estimate.service_type(line["code"], {}) == category))
                if ((result.get("collection") or {}).get("amount_cents") is not None
                        and not (unresolved - recovered_categories)):
                    return result
        return None

    async def targeted_category():
        nonlocal current, evidence, uncertain
        pending = sorted({visit_estimate.service_type(line["code"], {}) for line in lines}
                         - {None, "30"} - category_attempts - set(evidence.get("_service_payloads") or {}))
        if not pending:
            return None
        category = pending[0]
        category_attempts.add(category)
        reply = await prebooking_recovery.check(client, details, payer, provider,
            inquiry_date, check_ids, category, retry=True)
        if prebooking_recovery.failure_kind(reply) == "uncertain_submission":
            uncertain = True
            return None
        source = prebooking_recovery.payload_of(reply)
        if (reply.get("outcome") != "complete" or not prebooking_requirements.same_payer(source, payer)
                or not prebooking.matches_identity(source, details) or not same_member_and_medical_plan(evidence, source)
                or (source.get("provider") or {}).get("npi") != provider["npi"]
                or not prebooking.confirmed_service_category(source, category, service_date, lines, provider, context,
                                                             explicit_date=bool(inquiry_date))):
            return None
        candidate = {**evidence, "_service_payloads": {**(evidence.get("_service_payloads") or {}), category: source}}
        revised = await price(candidate)
        if revised is not None:
            current, evidence = revised, candidate
            recovered_categories.add(category)
            return complete()
        return None

    async def retry_calculation():
        nonlocal current
        result = await price(evidence)
        if result is not None:
            current = result
        return complete()

    diagnostics: dict = {}

    async def check_coordination():
        nonlocal coordination_checked
        if coordination_checked:
            return None
        coordination_checked = True
        if found := await prebooking_coordination.check(client, evidence, details, payer, context or {}, service_date):
            coordination.update(found)
            diagnostics["coordination_status"] = found["status"]
        return None

    async def verify_secondary():
        prebooking_progress.publish("checking_secondary_coverage")
        nonlocal current, evidence, registered, secondary_contact
        if not registered and not portal:
            registered = await prebooking_ecw.policy(practice_id, details, service_date) or {}
        if not coordination and (payer.get("transactionSupport") or {}).get("coordinationOfBenefits") == "SUPPORTED":
            await check_coordination()
        try:
            found = await prebooking_secondary.verify(client, payer, evidence, details, provider,
                registered, coordination, service_date, inquiry_date, context or {}, lines, check_ids)
        except (httpx.HTTPError, *_PARSE_ERRORS):
            diagnostics["secondary_status"] = "secondary_source_error"
            return None
        if found is None:
            return None
        diagnostics["secondary_status"] = found["status"]
        secondary_contact = {"payer": found["payer"], "payload": found["payer_payload"]}
        if not found.get("mode"):
            return None
        candidate = {**evidence, "_verified_coordination": {key: value for key, value in found.items()
                    if key not in {"payer", "payer_payload"}}}
        result = await price(candidate)
        if result is not None:
            current, evidence = result, candidate
            return complete()
        return None

    async def inspect_diagnostics():
        prebooking_progress.publish("checking_transaction_status")
        if facts := await run_in_threadpool(prebooking_diagnostics.read):
            diagnostic_facts.update(facts)
        return None  # Diagnostics never supply an amount or override a payer response.

    async def refresh_library():
        prebooking_progress.publish("checking_clinic_pricing")
        try:
            facts = await run_in_threadpool(prebooking_library.inspect, practice_id, payer,
                                           context or {}, evidence, lines, service_date)
        except Exception:
            facts = {"source_unreadable": True}
        diagnostics["library"] = facts
        return await retry_calculation()

    async def read_payer_knowledge():
        prebooking_progress.publish("checking_payer_rules")
        diagnostics["payer_rules"] = prebooking_knowledge.for_scope(payer, evidence, gaps_now())
        return None

    def available():
        gaps = gaps_now()
        findings = review()
        descriptive_gaps = findings["missing_fields"] or findings["conflicting_accumulators"]
        tools = {}
        has_raw = evidence.get("x12") or any(source.get("x12") for source in (evidence.get("_service_payloads") or {}).values())
        if has_raw:
            tools["inspect_raw_271"] = inspect_raw
        if descriptive_gaps or gaps & (_PAYER_GAPS | {"clinic_rate", "network_tier"}):
            tools["read_clinical_library"] = refresh_library
        if descriptive_gaps or gaps & _PAYER_GAPS:
            tools["read_payer_knowledge"] = read_payer_knowledge
        protected = current and (current.get("qmb_protected") or current.get("cost_share_protected"))
        paid_deadline = any(recovery.attempts.get(tool) == "source_deadline"
            for tool in ("targeted_service_inquiry", "targeted_category_inquiry",
                         "verify_secondary_benefits", "check_payer_coordination"))
        if not uncertain and not paid_deadline and not protected and "secondary_coverage" in gaps and context:
            if (payer.get("transactionSupport") or {}).get("coordinationOfBenefits") == "SUPPORTED":
                tools["check_payer_coordination"] = check_coordination
            tools["verify_secondary_benefits"] = verify_secondary
        execution = prebooking_runtime.current.get()
        can_submit = (not uncertain and not paid_deadline and not protected and (not has_raw or "inspect_raw_271" in recovery.attempts)
                      and (execution is None or execution.seconds_left() > 4))
        if can_submit and gaps & (_PAYER_GAPS - {"secondary_coverage"}) and context and complete() is None:
            if not stedi_payers.original_medicare_route(payer):
                if any(not line.get("modifiers") and line["id"] not in cpt_attempts for line in lines):
                    tools["targeted_service_inquiry"] = targeted_check
                known = set(evidence.get("_service_payloads") or {}) | category_attempts | {None, "30"}
                if any(visit_estimate.service_type(line["code"], {}) not in known for line in lines):
                    tools["targeted_category_inquiry"] = targeted_category
        if (uncertain or paid_deadline or current is None or unresolved - recovered_categories) and os.getenv("PREBOOKING_DIAGNOSTICS_LOG_GROUP"):
            tools["read_transaction_diagnostics"] = inspect_diagnostics
        if current is None:
            tools["retry_financial_calculation"] = retry_calculation
        return tools

    recovery = prebooking_agent.Recovery(max_actions=max(12, len(lines) * 2 + 8), stage="financial_evidence")

    def facts():
        return {
            **prebooking_knowledge.facts("billing_protection" if "billing_protection" in gaps_now() else None),
            "cause": "financial_evidence", "gaps": sorted(gaps_now()), **review(),
            "completed_service_categories": sorted(evidence.get("_service_payloads") or {}),
            "uncertain_submission": uncertain, "diagnostics": diagnostic_facts, "evidence_summary": diagnostics,
        }

    def revision(name: str) -> str:
        services = evidence.get("_service_payloads") or {}
        procedures = evidence.get("_procedure_payloads") or {}
        if name == "targeted_service_inquiry":
            return ",".join(sorted(cpt_attempts))
        if name == "targeted_category_inquiry":
            return ",".join(sorted(category_attempts))
        if name == "inspect_raw_271":
            raw = [evidence.get("x12"), *(row.get("x12") for row in services.values())]
            return hashlib.sha256(json.dumps(raw).encode()).hexdigest()
        if name == "read_clinical_library":
            return json.dumps([commercial.plan_details(evidence).get("names"), sorted(services), sorted(procedures)])
        if name in {"read_payer_knowledge", "retry_financial_calculation", "verify_secondary_benefits"}:
            return json.dumps([sorted(gaps_now()), sorted(services), sorted(procedures)], sort_keys=True)
        return ""

    if not stop():
        prebooking_progress.publish("recovering_eligibility")
    await recovery.run(available, facts, stop=stop, revision=revision, report=lambda name, result: {
        **facts(), "outcome": "evidence_reconciled" if stop() else
        "evidence_updated" if result is not None else "gaps_remain"})
    if current is not None:
        current["benefit_review"] = {**review(), "stop_reason": recovery.stop_reason}
        current["coordination_status"] = diagnostics.get("secondary_status") or diagnostics.get("coordination_status")
        if secondary_contact:
            current["_secondary_contact"] = secondary_contact
        current["_financial_recovery"] = {"uncertain_submission": uncertain or any(recovery.attempts.get(tool) == "source_deadline"
                                            for tool in ("targeted_service_inquiry", "targeted_category_inquiry", "verify_secondary_benefits",
                                                         "check_payer_coordination")), "attempts": recovery.attempts,
                                          "stop_reason": recovery.stop_reason}
    return current, evidence, unresolved - recovered_categories
