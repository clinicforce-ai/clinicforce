"""Apply exact, retrieved plan rules to prospective service cost-sharing.

Current member balances and provider participation remain payer/clinic evidence.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from app.insurance import cpt_rules
from app.insurance.provider_specialty import office_role


def apply(terms: dict, payload: dict, research: dict, code: str, day: str, rules: dict, direct: bool) -> None:
    if (terms.get("active") is not True
            or rules.get("place_of_service") != "11"
            or direct or terms.get("coverage_status_conflict") or terms.get("source_errors")):
        return
    role = office_role(rules.get("provider_specialties") or [])
    category = (("specialist_office" if role == "specialist" else "primary_office" if role == "primary_care" else None)
                if cpt_rules.service_definition(code)["group"] == "visit"
                else "diagnostic_office" if role == "specialist" and code in cpt_rules.NCS_CODES | cpt_rules.EMG_CODES else None)
    rule = (research.get("rules") or {}).get(category)
    if (research.get("status") != "rules_recovered" or research.get("year") != day[:4]
            or terms.get("network_status") != "in_network"):
        rule = None
    specific = (payload.get("_prebooking_document_rules") or {}).get(code)
    sources = research.get("sources", [])
    if code in (payload.get("_prebooking_document_conflicts") or []):
        terms.setdefault("review_reasons", []).append("Retrieved plan documents disagree on this service.")
        terms["requires_review"] = True
        return
    if specific and specific.get("network") == terms.get("network_status") and specific.get("year") == day[:4]:
        if rule and any(rule.get(key) != specific.get(key) for key in (
                "copay_cents", "coinsurance_percent", "deductible_applies", "period")):
            terms.setdefault("review_reasons", []).append("Retrieved plan documents disagree on this service.")
            terms["requires_review"] = True
            return
        rule, category, sources = specific, specific["category"], specific["sources"]
    if not rule:
        return
    plan_deductible = research.get("annual_deductible_cents")
    if (type(plan_deductible) is int and type(terms.get("deductible_annual_cents")) is int
            and plan_deductible != terms["deductible_annual_cents"]):
        terms.setdefault("review_reasons", []).append("The member deductible differs from the retrieved plan document.")
        terms["requires_review"] = True
        return
    # Never override an explicit differing applicable member term.
    try:
        coins_differ = terms.get("coinsurance_percent") is not None and Decimal(str(terms["coinsurance_percent"])) != Decimal(rule["coinsurance_percent"])
    except InvalidOperation:
        coins_differ = True
    if (terms.get("copay_cents") not in {None, rule["copay_cents"]}
            or coins_differ
            or terms.get("deductible_applies") is not None
            and terms["deductible_applies"] != rule["deductible_applies"]):
        terms.setdefault("review_reasons", []).append("The applicable payer benefit conflicts with the retrieved plan document.")
        terms["requires_review"] = True
        return
    terms.update(copay_cents=rule["copay_cents"], coinsurance_percent=rule["coinsurance_percent"],
                 copay_period=rule["period"], deductible_applies=rule["deductible_applies"],
                 deductible_applicability=("DOES_NOT_APPLY" if not rule["deductible_applies"]
                                           else "ALREADY_MET" if terms.get("deductible_remaining_cents") == 0 else "APPLIES"),
                 copay_id=f"public_plan:{category}", cost_share="coinsurance" if Decimal(rule["coinsurance_percent"]) else "copay",
                 cost_share_sequence=rule.get("cost_share_sequence") or "deductible_first",
                 prospective_public_plan_rule={"category": category, "sources": sources})
    # Only the exact service rule resolves a missing generic term. Any
    # explicit contradictory member evidence, limits and protections remain.
    resolved = {"Confirm which copay or coinsurance term applies, including any visit-count conditions.",
                "Conflicting deductible applicability evidence requires review before calculation."}
    if not rule["deductible_applies"]:
        resolved.add("Confirm the remaining individual deductible that applies to this visit.")
    terms["review_reasons"] = [reason for reason in terms.get("review_reasons", []) if reason not in resolved]
    terms["requires_review"] = bool(terms["review_reasons"])
