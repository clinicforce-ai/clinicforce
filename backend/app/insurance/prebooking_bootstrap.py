"""Clinic date and provider choices for unsaved prebooking checks."""

from __future__ import annotations

import os
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException
from fastapi.concurrency import run_in_threadpool

from app.core import clinic_store
from app.insurance import commercial_store, cpt_policy, cpt_suggester, network_participation, prebooking, prebooking_agent, prebooking_emg_plan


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


async def _initial_visit(details: dict, practice_id: str, planning_source: str | None, planner, clinic_today):
    planning_provisional = prebooking.provisional_scope(details['reason'], planning_source)
    try:
        if not details["selected_services"]:
            raise prebooking.ServicePlanNeedsRebuild("What type of visit or test is planned?")
        lines = prebooking.validate_services(details["selected_services"], details["visit_type"], details["reason"])
    except prebooking.ServicePlanNeedsRebuild as exc:
        planned = await run_in_threadpool(planner, details["reason"], details["visit_type"], practice_id)
        proposed = [{"code": row["code"], "units": row["default_units"]}
                    for group in planned["groups"] for row in group["codes"] if row["selected_by_default"]]
        if not proposed:
            raise HTTPException(422, planned["planning"].get("question") or str(exc)) from exc
        try:
            lines = prebooking.validate_services(proposed, details["visit_type"], details["reason"])
        except ValueError:
            raise HTTPException(422, str(exc)) from exc
        planning_provisional = prebooking.provisional_scope(details["reason"], planned["planning"]["source"])
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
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
            if name == "start_estimate" else {"outcome": "services_validated",
                "service_count": len(prepared["visit"][2]), "provisional": prepared["visit"][3]}))
    if "visit" not in prepared:
        await visit_scope()
    if "clinic" not in prepared:
        await clinic_scope()
    return prepared["clinic"], prepared["visit"]
