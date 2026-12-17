"""Recover scoped payer evidence and rerun the existing previsit calculator."""
from __future__ import annotations

import os
from typing import Callable

from fastapi.concurrency import run_in_threadpool

from app.api.routers.staff_flow import prebooking_progress
from app.insurance import (commercial, library_pricing, prebooking, prebooking_271, prebooking_agent, prebooking_coordination, prebooking_diagnostics, prebooking_knowledge,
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
                if _procedure(row) == code and row.get("code") in {"A", "B", "C", "G"}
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
                  uncertain: bool) -> tuple[dict | None, dict, set]:
    async def price(evidence: dict) -> dict | None:
        try:
            return await run_in_threadpool(calculate, practice_id, details, context, payer,
                                           provider, evidence, service_date, lines)
        except _PARSE_ERRORS:
            return None

    current, evidence = await prebooking_runtime.required("calculate_collection", lambda: price(payload)), payload
    if provisional or current and current.get("qmb_protected"):
        return current, evidence, unresolved
    if current and (current.get("collection") or {}).get("amount_cents") is not None and not unresolved:
        return current, evidence, unresolved
    gaps = set((current or {}).get("financial_gaps") or [])
    if current is None:
        gaps.add("calculation_evidence")
    if unresolved:
        gaps.add("service_coverage")
    recovered_categories: set[str] = set()
    prebooking_progress.publish("recovering_eligibility")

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
            if (result.get("collection") or {}).get("amount_cents") is not None and not unresolved:
                return result
        return None

    async def targeted_check():
        nonlocal current, evidence
        # A different scoped inquiry can add exact evidence. A submission with
        # an uncertain outcome stops further payer traffic in this request.
        pos = (context or {}).get("place_of_service")
        if not pos:
            return None
        candidate = dict(evidence.get("_procedure_payloads") or {})
        attempted_categories = set()
        for line in lines:
            category = visit_estimate.service_type(line["code"], {})
            if not category or line.get("modifiers"):
                continue
            if unresolved and category not in unresolved and not (gaps - {"service_coverage"}):
                continue
            reply = await prebooking_recovery.check(client, details, payer, provider, service_date,
                check_ids, category, procedure=line, pos=pos)
            if prebooking_recovery.failure_kind(reply) == "uncertain_submission":
                break
            bound = _bind_cpt(reply, evidence, details, payer, provider["npi"], service_date, line, pos)
            if bound:
                candidate[line["id"]] = bound
                attempted_categories.add(category)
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

    async def retry_calculation():
        nonlocal current
        current = await price(evidence)
        return current if current and (current.get("collection") or {}).get("amount_cents") is not None and not unresolved else None

    diagnostics: dict = {}

    async def check_coordination():
        if found := await prebooking_coordination.check(client, evidence, details, payer, context or {}, service_date):
            diagnostics["coordination_status"] = found["status"]
            if current is not None:
                current["coordination_status"] = found["status"]
                current["issues"] = [*current.get("issues", []),
                    "The coordination check does not establish what the secondary plan pays for these services."]
        return None

    async def inspect_diagnostics():
        if facts := await run_in_threadpool(prebooking_diagnostics.read):
            diagnostics.update(facts)
        return None  # Diagnostics never supply an amount or override a payer response.

    async def refresh_library():
        try:
            await run_in_threadpool(library_pricing.prepare, practice_id)
        except Exception:
            return None
        return await retry_calculation()

    tools = {}
    if evidence.get("x12") or any(source.get("x12") for source in (evidence.get("_service_payloads") or {}).values()):
        tools["inspect_raw_271"] = inspect_raw
    if (not uncertain and "secondary_coverage" in gaps
            and (payer.get("transactionSupport") or {}).get("coordinationOfBenefits") == "SUPPORTED"):
        tools["check_payer_coordination"] = check_coordination
    targeted = gaps & (_PAYER_GAPS - {"secondary_coverage"})
    if not uncertain and targeted and context and not stedi_payers.original_medicare_route(payer):
        tools["targeted_service_inquiry"] = targeted_check
    if "clinic_rate" in gaps:
        tools["read_clinical_library"] = refresh_library
    if (uncertain or current is None) and os.getenv("PREBOOKING_DIAGNOSTICS_LOG_GROUP"):
        tools["read_transaction_diagnostics"] = inspect_diagnostics
    if current is None:
        tools["retry_financial_calculation"] = retry_calculation
    await prebooking_agent.Recovery(max_actions=len(tools)).run(tools, {
        **prebooking_knowledge.facts("billing_protection" if "billing_protection" in gaps else None),
        "cause": "financial_evidence", "gaps": sorted(gaps),
        "completed_service_categories": sorted(evidence.get("_service_payloads") or {}),
        "uncertain_submission": uncertain, "diagnostics": diagnostics})
    return current, evidence, unresolved - recovered_categories
