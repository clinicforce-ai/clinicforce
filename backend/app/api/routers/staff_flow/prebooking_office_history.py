"""Apply confirmed visit history to an unmodified clinic office baseline."""
from __future__ import annotations

import asyncio

from fastapi.concurrency import run_in_threadpool

from app.insurance import cpt_policy, cpt_rules, prebooking, prebooking_ecw, prebooking_runtime


async def adjust(details: dict, practice: str, day: str, context: dict | None, policy: dict | None,
                 lines: list[dict]) -> list[dict]:
    source = (policy or {}).get("source") or {}
    if (not source.get("_patient_id") or not context or details["visit_type"] == "established"
            or cpt_rules.planned_cpt_codes(details["reason"]) or len(lines) != 1
            or details.get("planning_source") not in {"office_baseline", "reason"}
            or lines[0]["units"] != 1 or lines[0].get("modifiers")
            or lines[0]["code"] not in {"99202", "99203", "99204", "99205"}):
        return lines
    try:
        clinic_policy = await run_in_threadpool(cpt_policy.load, practice)
        if not clinic_policy or lines[0]["code"] != (clinic_policy.get("estimation_defaults") or {}).get("new_patient"):
            return lines
        seen = await prebooking_runtime.required("read_ecw_history", lambda:
            asyncio.wait_for(prebooking_ecw.established_office(source, context["rendering_npi"], day), 5))
    except (asyncio.TimeoutError, cpt_policy.PolicyUnavailable):
        return lines
    if not seen:
        return lines
    plan = prebooking.plan(details["reason"], "established", {"groups": [], "notes": []}, clinic_policy)
    suggested = [{"code": row["code"], "units": row["default_units"]} for group in plan["groups"]
                 for row in group["codes"] if row["selected_by_default"]]
    if len(suggested) != 1 or suggested[0]["code"] not in {"99212", "99213", "99214", "99215"}:
        return lines
    details["visit_type"] = "established"
    return prebooking.validate_services(suggested, "established", details["reason"])


def classification(requested: str, details: dict, lines: list[dict]) -> dict:
    """Describe the exact visit scope used by eligibility and pricing."""
    effective = details["visit_type"]
    return {"requested": requested, "effective": effective,
            "correction": "verified_ecw_prior_office_visit" if requested != effective else None,
            "selected_services": [{"code": line["code"], "units": line["units"],
                                   "modifiers": line.get("modifiers") or []} for line in lines]}


async def resolve(requested: str, details: dict, practice: str, day: str,
                  context: dict | None, policy: dict | None, lines: list[dict]) -> tuple[list[dict], dict]:
    adjusted = await adjust(details, practice, day, context, policy, lines)
    return adjusted, classification(requested, details, adjusted)
