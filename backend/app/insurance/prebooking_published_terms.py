"""Apply exact, retrieved plan rules to prospective service cost-sharing.

Current member balances and provider participation remain payer/clinic evidence.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from app.insurance import prebooking_pbp


def _oon_service_evidence(payload: dict, code: str, day: str) -> bool:
    """An applicable payer-authorized or priced OON office service supersedes a generic exclusion."""
    from app.insurance.stedi_benefits.fields import _network_indicator, _procedure, _stedi_entries
    from app.insurance.stedi_benefits.status import dated_rows

    for source in [payload, *(payload.get("_service_payloads") or {}).values(), *(payload.get("_procedure_payloads") or {}).values()]:
        rows, invalid = dated_rows(source, _stedi_entries(source), day)
        if invalid:
            return True
        for row in rows:
            procedure = _procedure(row)
            if procedure and procedure != code or not procedure and not {"1", "98"}.intersection(row.get("serviceTypeCodes") or []):
                continue
            if _network_indicator(row) not in {"N", "NO", "OUT_OF_NETWORK", "W", "IN_AND_OUT_OF_NETWORK"}:
                continue
            if (row.get("code") in {"1", "2", "3", "4", "5", "A", "B"}
                    or row.get("status") in {"ACTIVE", "ACTIVE_COVERAGE"}):
                return True
    return False


def _apply_noncoverage(terms: dict, payload: dict, specific: dict, code: str, day: str) -> None:
    authorization = (terms.get("requirements") or {}).get("authorization") or {}
    if (authorization.get("status") == "valid" or _oon_service_evidence(payload, code, day)
            or terms.get("service_coverage_confirmed") is True):
        terms["service_noncoverage_conflict"] = True
        terms.setdefault("review_reasons", []).append(
            "The official plan exclusion and applicable payer coverage or authorization require reconciliation.")
        terms["requires_review"] = True
        return
    terms.update(service_coverage_confirmed=False, service_noncovered_public=True,
                 prospective_public_plan_rule={"category": specific["category"], "sources": specific["sources"],
                                               "identified_product": specific.get("identified_product"),
                                               "kind": "service_noncoverage"})
    terms.setdefault("review_reasons", []).append("The official plan excludes this routine out-of-network office service.")
    terms["requires_review"] = True


def apply(terms: dict, payload: dict, research: dict, code: str, day: str, rules: dict, direct: bool) -> None:
    if (terms.get("active") is not True
            or rules.get("place_of_service") not in {"11", "02", "10"}
            or direct or terms.get("coverage_status_conflict") or terms.get("source_errors")):
        return
    category = prebooking_pbp.category(code, rules.get("provider_specialties") or [], rules.get("place_of_service"))
    tier = terms.get("network_status")
    if category in {"telehealth_primary", "telehealth_specialist"} and terms.get("resolved_service_type") != "9":
        # Additional telehealth benefits require member-bound remote evidence,
        # not merely a general office benefit or a provider's network label.
        return
    rule = (research.get("oon_rules" if tier == "out_of_network" else "rules") or {}).get(category)
    if (research.get("status") != "rules_recovered" or research.get("year") != day[:4]
            or tier not in {"in_network", "out_of_network"}):
        rule = None
    specific = (payload.get("_prebooking_document_rules") or {}).get(code)
    sources = research.get("sources", [])
    if code in (payload.get("_prebooking_document_conflicts") or []):
        terms.setdefault("review_reasons", []).append("Retrieved plan documents disagree on this service.")
        terms["requires_review"] = True
        return
    if (specific and specific.get("network") == terms.get("network_status") and specific.get("year") == day[:4]
            and specific.get("pos") == rules.get("place_of_service")):
        if specific.get("kind") == "deductible_applicability":
            applies = specific["deductible_applies"]
            if (rule and rule.get("deductible_applies") != applies
                    or terms.get("deductible_applies") not in {None, applies}
                    or terms.get("deductible_conflict_ids")):
                terms.setdefault("review_reasons", []).append("The applicable deductible rule differs across sources.")
                terms["requires_review"] = True
                return
            if not rule:
                terms["deductible_applies"] = applies
                terms["deductible_applicability"] = "APPLIES" if applies else "DOES_NOT_APPLY"
                terms["prospective_public_plan_rule"] = {"category": code, "sources": specific["sources"]}
                resolved = {"Confirm whether the deductible applies to this service."}
                if not applies:
                    resolved.add("Confirm the remaining individual deductible that applies to this visit.")
                terms["review_reasons"] = [r for r in terms.get("review_reasons", []) if r not in resolved]
                return
            specific = None
        if specific and specific.get("kind") == "service_noncoverage":
            if rule:
                terms.setdefault("review_reasons", []).append("Retrieved plan documents disagree on this service.")
                terms["requires_review"] = True
                return
            _apply_noncoverage(terms, payload, specific, code, day)
            return
        if specific and rule and any(rule.get(key) != specific.get(key) for key in (
                "copay_cents", "coinsurance_percent", "deductible_applies", "period")):
            terms.setdefault("review_reasons", []).append("Retrieved plan documents disagree on this service.")
            terms["requires_review"] = True
            return
        if specific:
            rule, category, sources = specific, specific["category"], specific["sources"]
    if not rule:
        return
    plan_deductible = research.get("annual_deductible_cents") if terms.get("network_status") == "in_network" else None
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
                 copay_id=(terms.get("copay_id") if terms.get("copay_cents") == rule["copay_cents"] and terms.get("copay_id")
                           else f"public_plan:{category}"), cost_share=("cumulative" if rule["copay_cents"] and Decimal(rule["coinsurance_percent"])
                     else "coinsurance" if Decimal(rule["coinsurance_percent"]) else "copay"),
                 cost_share_sequence=rule.get("cost_share_sequence") or "deductible_first",
                 prospective_public_plan_rule={"category": category, "sources": sources})
    if plan_deductible == 0 and not rule["deductible_applies"] and terms.get("deductible_annual_cents") is None:
        # The source establishes the annual plan amount, not a member accumulator.
        terms["deductible_annual_cents"] = 0
    # Only the exact service rule resolves a missing generic term. Any
    # explicit contradictory member evidence, limits and protections remain.
    resolved = {"Confirm which copay or coinsurance term applies, including any visit-count conditions.",
                "Confirm whether the deductible applies to this service.",
                "Conflicting deductible applicability evidence requires review before calculation."}
    if not rule["deductible_applies"]:
        resolved.add("Confirm the remaining individual deductible that applies to this visit.")
    terms["review_reasons"] = [reason for reason in terms.get("review_reasons", []) if reason not in resolved]
    for kind in ("authorization", "referral"):
        required = rule.get(kind + "_required")
        if required is True:
            terms["review_reasons"].append(f"The official plan requires {'a referral' if kind == 'referral' else 'authorization'} for this service.")
        elif required is False and terms.get(kind + "_signal") in {None, "unknown", "not_required"}:
            terms[kind + "_signal"] = "not_required"
            terms[kind + "_basis"] = {"source": "official_plan", "evidence": sources}
            requirement = (terms.get("requirements") or {}).get(kind)
            if requirement is not None:
                requirement.update(required="not_required", status="not_applicable", cleared=True)
            terms["review_reasons"] = [reason for reason in terms["review_reasons"]
                                        if not (kind in reason.lower() and reason.startswith("Confirm"))]
    terms["requires_review"] = bool(terms["review_reasons"])
