"""Apply confirmed visit history to an unmodified clinic office baseline."""
from __future__ import annotations

import asyncio

from fastapi.concurrency import run_in_threadpool

from app.insurance import cpt_policy, cpt_rules, prebooking, prebooking_clinical_plan, prebooking_ecw, prebooking_runtime


async def adjust(details: dict, practice: str, day: str, context: dict | None, policy: dict | None,
                 lines: list[dict]) -> list[dict]:
    source = (policy or {}).get("source") or {}
    office = [line for line in lines if line["code"] in {"99202", "99203", "99204", "99205"}]
    if (not context or details["visit_type"] == "established"
            or cpt_rules.planned_cpt_codes(details["reason"]) & {line["code"] for line in office} or len(office) != 1
            or details.get("planning_source") not in {"office_baseline", "reason", "explicit_reason", "clinic_scenario", "bedrock_provisional"}
            or office[0]["units"] != 1 or office[0].get("modifiers")
            or office[0]["code"] not in {"99202", "99203", "99204", "99205"}):
        return lines
    try:
        clinic_policy = await run_in_threadpool(cpt_policy.load, practice)
        if not clinic_policy:
            return lines
        documented = prebooking_clinical_plan.office_recommendation(details["reason"], "new", clinic_policy)
        expected = documented[0] if documented else (clinic_policy.get("estimation_defaults") or {}).get("new_patient")
        if office[0]["code"] != expected:
            return lines
        if not source.get("_patient_id"):
            details["_office_history_unavailable"] = True
            return lines
        seen = await prebooking_runtime.required("read_ecw_history", lambda:
            asyncio.wait_for(prebooking_ecw.established_office(source, context["rendering_npi"], day), 5))
    except (asyncio.TimeoutError, cpt_policy.PolicyUnavailable):
        details["_office_history_unavailable"] = True
        return lines
    if seen is None:
        details["_office_history_unavailable"] = True
        return lines
    if not seen:
        return lines
    returning_scope = prebooking_clinical_plan.office_recommendation(details["reason"], "established", clinic_policy)
    returning = returning_scope[0] if returning_scope else (clinic_policy.get("estimation_defaults") or {}).get("returning_patient")
    if returning not in {"99212", "99213", "99214", "99215"} or not cpt_policy.allowed(clinic_policy, returning):
        return lines
    selected = [{"code": returning if row is office[0] else row["code"], "units": row["units"],
                 "modifiers": row.get("modifiers") or []} for row in lines]
    validated = prebooking.validate_services(selected, "established", details["reason"])
    details["visit_type"] = "established"
    return [next(row for row in validated if row["code"] == returning) if line is office[0] else line
            for line in lines]


def classification(requested: str, details: dict, lines: list[dict]) -> dict:
    """Describe the exact visit scope used by eligibility and pricing."""
    effective = details["visit_type"]
    return {"requested": requested, "effective": effective,
            "correction": "verified_ecw_prior_office_visit" if requested != effective else None,
            **({"history_status": "unavailable"} if details.get("_office_history_unavailable") else {}),
            "selected_services": [{"code": line["code"], "units": line["units"],
                                   "modifiers": line.get("modifiers") or []} for line in lines]}


async def resolve(requested: str, details: dict, practice: str, day: str,
                  context: dict | None, policy: dict | None, lines: list[dict]) -> tuple[list[dict], dict]:
    adjusted = await adjust(details, practice, day, context, policy, lines)
    return adjusted, classification(requested, details, adjusted)
