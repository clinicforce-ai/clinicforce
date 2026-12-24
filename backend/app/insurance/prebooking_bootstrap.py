"""Clinic date and provider choices for unsaved prebooking checks."""

from __future__ import annotations

import os
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException
from fastapi.concurrency import run_in_threadpool

from app.core import clinic_store
from app.insurance import commercial_store, cpt_policy, cpt_rules, cpt_suggester, network_participation, prebooking, prebooking_agent, prebooking_clinical_plan, prebooking_ecw, prebooking_emg_plan, prebooking_runtime, visit_estimate


def today() -> str:
    try:
        return datetime.now(ZoneInfo(os.getenv("COMMERCIAL_PRACTICE_TIMEZONE", "America/New_York"))).date().isoformat()
    except ZoneInfoNotFoundError:
        raise HTTPException(503, "The clinic timezone is not configured correctly.") from None


def configuration(practice_id: str, practice_name: str) -> tuple[dict, list[dict]] | None:
    """Load optional pricing context without blocking a separate clinic deposit."""
    try:
        clinic = clinic_store.get_for_practice(practice_id, practice_name)
        contexts = commercial_store.list_networks(practice_id)
    except Exception:
        return None
    if not isinstance(clinic, dict) or not isinstance(contexts, list):
        return None
    return clinic, contexts


def plan(reason: str, visit_type: str, practice_id: str) -> dict:
    """Keep the office baseline available when optional AI ideas fail."""
    try:
        policy = cpt_policy.load(practice_id)
    except cpt_policy.PolicyUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    if (network_participation.is_nmct_practice(practice_id) and visit_type in {"new", "established"}
            and re.fullmatch(r"(?:(?:new|returning|established)[ -]patient[.!]?)?", reason.strip(), re.I)):
        return prebooking.plan(reason, visit_type, {"groups": [], "notes": []}, policy)
    scenario = {**prebooking_emg_plan.propose(reason, policy),
                'policy_version': policy.get('version') if policy else None}
    if scenario['kind'] in {'unknown', 'emg_ncs'}:
        return prebooking.plan(reason, visit_type, {"groups": [], "notes": []}, policy, scenario=scenario)
    clinical = prebooking_clinical_plan.propose(reason, policy)
    if clinical:
        scenario, suggestions = clinical
        return prebooking.plan(reason, visit_type, suggestions, policy, scenario=scenario)
    try:
        suggestions = cpt_suggester.suggest_preliminary_cpt_codes(
            reason + f"\nPatient visit status: {visit_type}.", prospective=True, policy=policy)
    except Exception:
        suggestions = {"groups": [], "notes": ["Optional service suggestions are unavailable; confirm any additional planned procedures."]}
    return prebooking.plan(reason, visit_type, suggestions, policy, scenario=scenario)


def contexts(practice_id: str) -> list[dict]:
    """Offer clinic provider/location choices without claiming a payer network tier."""
    seen = set()
    choices = []
    for row in commercial_store.list_networks(practice_id):
        if row.get("status") != "verified":
            continue
        key = (row.get("billing_npi"), row.get("rendering_npi"),
               row.get("location_id"), row.get("place_of_service"))
        if key in seen:
            continue
        seen.add(key)
        choices.append({"id": row["id"], "label": f"{row.get('organization_name') or 'Clinic'} · "
                        f"location {row['location_id']} · provider {row['rendering_npi']} · POS {row['place_of_service']}"})
    return choices


def selected_context(contexts: list[dict], context_id: str | None, service_date: str,
                     remote_pos: str | None) -> dict | None:
    """Resolve the provider identity separately from an explicitly planned remote POS."""
    valid = [row for row in contexts if isinstance(row, dict) and row.get("status") == "verified"
             and (not row.get("effective_from") or str(row["effective_from"]) <= service_date)
             and (not row.get("effective_to") or service_date <= str(row["effective_to"]))]
    def distinct(rows):
        return {(row.get("rendering_npi"), row.get("billing_npi"), row.get("tin"),
                 row.get("location_id"), row.get("place_of_service")): row for row in rows}
    candidates = [row for row in valid if not remote_pos or row.get("place_of_service") == remote_pos]
    selected = next((row for row in candidates if row.get("id") == context_id), None)
    if selected is not None:
        return selected
    if not context_id and len(distinct(candidates)) == 1:
        return next(iter(distinct(candidates).values()))
    if remote_pos not in {"02", "10"}:
        return None
    # A verified clinic office supplies the billing/rendering identity for a
    # remote appointment. It supplies no remote contract or participation.
    offices = [row for row in valid if row.get("place_of_service") == "11"
               and all(row.get(key) for key in ("rendering_npi", "billing_npi", "tin", "location_id"))]
    office = next((row for row in offices if row.get("id") == context_id), None)
    if not context_id and not candidates and len(distinct(offices)) == 1:
        office = next(iter(distinct(offices).values()))
    if office is None:
        return None
    matching = [row for row in candidates if all(row.get(key) == office.get(key)
                for key in ("rendering_npi", "billing_npi", "tin", "location_id"))]
    if len(distinct(matching)) == 1:
        return next(iter(distinct(matching).values()))
    return {**{key: office.get(key) for key in ("id", "rendering_npi", "billing_npi", "tin", "location_id", "organization_name")},
            "place_of_service": remote_pos, "status": "verified", "provider_context_source": "verified_office_identity"}


async def _initial_visit(details: dict, practice_id: str, planning_source: str | None, planner, clinic_today):
    planning_provisional = prebooking.provisional_scope(details['reason'], planning_source, details.get('selected_services'))
    try:
        if planning_source == "bedrock_extracted":
            raise prebooking.ServicePlanNeedsRebuild("Revalidate the extracted NCS count from the visit reason.")
        if not details["selected_services"]:
            raise prebooking.ServicePlanNeedsRebuild("What type of visit or test is planned?")
        lines = prebooking.validate_services(details["selected_services"], details["visit_type"], details["reason"])
        correction = re.search(r"(?:^|\n)Front desk confirmed (\d{1,2}) NCS studies are planned\.\s*$", details["reason"])
        if correction and planning_source == "front_desk_correction":
            stated_ncs = cpt_rules.ncs_code_for_study_count(int(correction[1]))
            if stated_ncs and any(line["code"] in cpt_rules.NCS_CODES and line["code"] != stated_ncs for line in lines):
                policy = await run_in_threadpool(cpt_policy.load, practice_id)
                if not cpt_policy.allowed(policy, stated_ncs):
                    raise prebooking.ServiceUnitsNeedConfirmation("The corrected nerve-study level is outside the clinic planning catalog.")
                corrected = [{**row, "code": stated_ncs, "units": 1} if row["code"] in cpt_rules.NCS_CODES else row
                             for row in details["selected_services"]]
                lines = prebooking.validate_services(corrected, details["visit_type"], details["reason"])
        elif planning_source != "front_desk_correction":
            stated_ncs = cpt_rules.documented_ncs_code(details["reason"])
            if (len(cpt_rules.documented_ncs_choices(details["reason"])) > 1
                    or len(cpt_rules.documented_ncs_study_counts(details["reason"])) > 1
                    or stated_ncs and any(line["code"] in cpt_rules.NCS_CODES and line["code"] != stated_ncs for line in lines)):
                raise prebooking.ServicePlanNeedsRebuild("The automatic nerve level must match the stated study count.")
        if (prebooking_clinical_plan.intent(details["reason"])
                and all(visit_estimate.clinical_group(line["code"]) == "visit" for line in lines)):
            raise prebooking.ServicePlanNeedsRebuild("Which planned procedure is being estimated?")
    except prebooking.ServicePlanNeedsRebuild as exc:
        planned = await run_in_threadpool(planner, details["reason"], details["visit_type"], practice_id)
        proposed = [{"code": row["code"], "units": row["default_units"]}
                    for group in planned["groups"] for row in group["codes"] if row["selected_by_default"]]
        if not proposed:
            details["planning_question"] = planned["planning"].get("question") or str(exc)
            lines, planning_provisional = [], True
        else:
            try:
                lines = prebooking.validate_services(proposed, details["visit_type"], details["reason"])
                details["planning_source"] = planned["planning"]["source"]
                planning_provisional = prebooking.provisional_scope(details["reason"], planned["planning"]["source"], proposed)
                if planning_provisional and planned["planning"].get("question"):
                    details["_planning_question"] = planned["planning"]["question"]
            except ValueError as invalid:
                details["planning_question"] = str(invalid)
                lines, planning_provisional = [], True
    except prebooking.ServiceUnitsNeedConfirmation as exc:
        details["planning_question"] = str(exc)
        lines, planning_provisional = [], True
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if planning_provisional and lines and not details.get("_planning_question"):
        clinical = prebooking_clinical_plan.intent(details["reason"])
        if clinical == "botulinum_toxin":
            details["_planning_question"] = "Confirm the planned injection procedure, medication, units and supply source."
    today = clinic_today()
    service_date = details.get("service_date") or today
    if not date.fromisoformat(today) <= date.fromisoformat(service_date) <= date.fromisoformat(today) + timedelta(days=365):
        raise HTTPException(422, "Choose a prospective service date within one year.")
    return today, service_date, lines, planning_provisional


async def prepare_request(details, staff, planning_source, configure, planner, clinic_today):
    """Let the model order independent setup reads, then require validated input."""
    prepared = {}

    async def clinic_scope():
        prepared["clinic"] = await run_in_threadpool(configure, staff["practice_id"], staff["practice_name"])

    async def visit_scope():
        prepared["visit"] = await _initial_visit(details, staff["practice_id"], planning_source, planner, clinic_today)

    steps = {"start_estimate": clinic_scope, "plan_visit_scope": visit_scope}
    await prebooking_agent.Recovery(stage="prebooking_setup").run(steps, {"cause": "request_scope"},
        stop=lambda: "request_scope_ready" if len(prepared) == 2 else None,
        report=lambda name, _: ({"outcome": "provider_configured" if prepared["clinic"] else "provider_unavailable"}
            if name == "start_estimate" else {"outcome": "planning_input_needed" if details.get("planning_question") else "services_validated",
                "service_count": len(prepared["visit"][2]), "provisional": prepared["visit"][3]}))
    if "visit" not in prepared:
        await visit_scope()
    if "clinic" not in prepared:
        await clinic_scope()
    return prepared["clinic"], prepared["visit"]


async def recover_order_scope(practice_id, details, service_date, lines, planning_provisional, ecw_policy, patient_self_service, *, verified_identity=False):
    """Use a dated, patient-bound order to resolve a provisional testing scope."""
    source = (ecw_policy or {}).get("source") or {}
    reason = details["reason"]
    if (planning_provisional and not details.get("planning_resume_job_id") and source.get("_patient_id")
            and prebooking_clinical_plan.intent(reason) == "botulinum_toxin"
            and re.search(r"\b(?:repeat|next|another|repeated)\b", reason, re.I)
            and not any(visit_estimate.clinical_group(row["code"]) != "visit" for row in lines)):
        try:
            history = await prebooking_runtime.required("read_ecw_history", lambda:
                prebooking_ecw.completed_procedure_history(source, service_date))
            policy = await run_in_threadpool(cpt_policy.load, practice_id)
        except (cpt_policy.PolicyUnavailable, RuntimeError):
            history, policy = [], None
        if history and (clinical := prebooking_clinical_plan.propose(reason, policy, history)):
            scenario, suggestions = clinical
            planned = prebooking.plan(reason, details["visit_type"], suggestions, policy, scenario=scenario)
            selected = [{"code": row["code"], "units": row["default_units"]} for group in planned["groups"]
                        for row in group["codes"] if row["selected_by_default"]]
            if selected:
                try:
                    lines = prebooking.validate_services(selected, details["visit_type"], reason)
                    details.pop("planning_question", None)
                    details["_planning_question"] = scenario["question"] or "Confirm the repeated injection scope before collection."
                except ValueError:
                    pass
    diagnostic = any(row["code"] in cpt_rules.NCS_CODES for row in lines)
    if (planning_provisional and diagnostic and not details.get("planning_question")
            and not details.get("planning_resume_job_id") and details["given_name"] and details["family_name"]
            and (not patient_self_service or ecw_policy) and (verified_identity or source.get("_patient_id"))
            and not details.get("_order_checked")):
        details["_order_checked"] = True
        ordered = await prebooking_runtime.required("read_ecw_orders", lambda:
            prebooking_ecw.planned_study(practice_id, details, service_date,
                ecw_patient_id=((ecw_policy or {}).get("source") or {}).get("_patient_id"),
                allow_clinic_lookup=not patient_self_service, verified_identity=verified_identity))
        if ordered:
            office = [{"code": row["code"], "units": row["units"]}
                      for row in lines if visit_estimate.clinical_group(row["code"]) == "visit"]
            candidate = details["reason"] + "\nDated eCW order lists CPT " + " and ".join(row["code"] for row in ordered)
            if not prebooking.provisional_scope(candidate, None):
                try:
                    lines = prebooking.validate_services([*office, *ordered], details["visit_type"], candidate)
                    details["reason"], planning_provisional = candidate, False
                    details["_order_matched"] = True
                    details.pop("_planning_question", None)
                except ValueError:
                    pass
    return lines, planning_provisional


async def bound_order_scope(practice_id, details, service_date, lines, base, payload, ecw_policy, patient_self_service):
    """Revisit clinical evidence after the payer has supplied a bound identity."""
    provisional = base["planning_provisional"]
    if provisional and prebooking.matches_identity(payload, details) and not details.get("_order_checked"):
        lines, provisional = await recover_order_scope(
            practice_id, details, service_date, lines, provisional, ecw_policy, patient_self_service, verified_identity=True)
    if details.get("_order_checked"):
        base.update(planning_provisional=provisional,
                    planning_question=details.get("_planning_question") if provisional else None,
                    clinical_order_status="matched" if details.get("_order_matched") else "not_established")
    return lines, provisional
