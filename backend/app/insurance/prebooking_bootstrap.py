"""Clinic date and provider choices for unsaved prebooking checks."""

from __future__ import annotations

import os
import re
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException

from app.core import clinic_store
from app.insurance import commercial_store, cpt_policy, cpt_suggester, network_participation, prebooking, prebooking_emg_plan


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
