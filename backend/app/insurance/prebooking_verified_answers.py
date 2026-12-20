"""Calculate from missing member financial terms confirmed in the exact payer call."""
from __future__ import annotations

from decimal import Decimal

from app.insurance import commercial, prebooking_invariants

_BALANCES = ("deductible_remaining_cents", "oop_remaining_cents")
_COST_SHARE_ISSUE = "Confirm which copay or coinsurance term applies, including any visit-count conditions."
_DEDUCTIBLE_ISSUE = "Confirm whether the deductible applies to this service."
_UNVERIFIED = {"family_fallback", "family_rule_unverified", "conflict"}
_MISSING_BALANCES = {"Remaining individual deductible and out-of-pocket values are required.",
                     "The applicable remaining out-of-pocket balance is required.",
                     "Resolve the preceding service before allocating the remaining visit balances."}


def resolved_balance_issue(reason: str) -> bool:
    return (reason in _MISSING_BALANCES | {_COST_SHARE_ISSUE, _DEDUCTIBLE_ISSUE} or reason.startswith((
        "Confirm the remaining individual deductible", "Confirm the remaining individual out-of-pocket",
        "The insurer did not return enough applicable benefit terms", "ClinicForce did not complete the selected service price calculation"
    )))


def scope(lines: list[dict]) -> dict | None:
    """Retain the bound calculator inputs for a completed staff estimate."""
    if not lines or len(lines) > 30:
        return None
    charged_deductible = []
    missing_terms = []
    terms = [line.get("benefits") or {} for line in lines]
    for line, benefit in zip(lines, terms):
        # Call answers for cost sharing are scoped to one verified covered unit.
        # Multi-line visits retain the shared-balance-only form.
        scoped_terms = (len(lines) == 1 and line.get("units") == 1
                        and benefit.get("service_coverage_confirmed") is True)
        missing_terms = [field for field, missing in (
            ("deductible_applies", benefit.get("deductible_applies") is None),
            ("copay_cents", benefit.get("copay_cents") is None or not benefit.get("copay_id")),
            ("coinsurance_basis_points", benefit.get("coinsurance_percent") is None or not benefit.get("coinsurance_id")),
        ) if missing] if scoped_terms else []
        additional_issues = set()
        if "deductible_applies" in missing_terms:
            additional_issues.add(_DEDUCTIBLE_ISSUE)
        if set(missing_terms) & {"copay_cents", "coinsurance_basis_points"}:
            additional_issues.add(_COST_SHARE_ISSUE)
        if (line.get("conditions") or (line.get("rate_resolution") or {}).get("status") != "RESOLVED"
                or line.get("allowed_basis") not in prebooking_invariants._EXACT_RATE_BASES
                or type(line.get("unit_allowed_cents")) is not int or not line.get("rate_id")
                or benefit.get("active") is not True or benefit.get("coverage_level") != "individual"
                or benefit.get("network_status") != "in_network" or benefit.get("separate_copay_limit")
                or benefit.get("excluded_service_evidence_ids") or benefit.get("unresolved_limit_ids")
                or benefit.get("diagnosis_unverified_ids") or benefit.get("source_errors")
                or benefit.get("cost_share_sequence_conflict")
                or benefit.get("coverage_status_conflict") or benefit.get("coverage_dates_invalid")
                or benefit.get("service_date_matches") is False or benefit.get("network_conflict")
                or missing_terms and any("conflict" in str(reason).casefold()
                    for reason in [*(benefit.get("review_reasons") or []), *(line.get("issues") or [])])
                or missing_terms and _DEDUCTIBLE_ISSUE in (line.get("issues") or []) and "deductible_applies" not in missing_terms
                or benefit.get("oop_balance_scope") in _UNVERIFIED
                or benefit.get("deductible_balance_scope") in _UNVERIFIED
                or benefit.get("oop_remaining_conflict_ids") or benefit.get("oop_annual_conflict_ids")
                or benefit.get("deductible_applies") not in {True, False} and "deductible_applies" not in missing_terms
                or any(reason not in _MISSING_BALANCES | additional_issues
                       and not reason.startswith(prebooking_invariants._ARITHMETIC_REASONS)
                       for reason in line.get("issues") or [])
                or type(benefit.get("oop_remaining_cents")) is int and not benefit.get("oop_id")
                or benefit.get("deductible_applies") is not False and type(benefit.get("deductible_remaining_cents")) is int
                   and not benefit.get("deductible_id")
                or (not benefit.get("copay_id") or benefit.get("copay_cents") is None) and "copay_cents" not in missing_terms
                or (not benefit.get("coinsurance_id") or benefit.get("coinsurance_percent") is None) and "coinsurance_basis_points" not in missing_terms):
            return None
        if benefit.get("deductible_applies") is not False:
            charged_deductible.append(benefit)
    oop_values = {benefit.get("oop_remaining_cents") for benefit in terms}
    ded_values = {benefit.get("deductible_remaining_cents") for benefit in charged_deductible}
    if len(oop_values) > 1 or len(ded_values) > 1:
        return None
    for pool, groups in (("oop", terms), ("deductible", charged_deductible)):
        keys = {benefit.get(f"{pool}_pool") or benefit.get(f"{pool}_id") for benefit in groups}
        if len(groups) > 1 and (len(keys) != 1 or None in keys):
            return None
    visit_copays = {benefit.get("copay_id") for benefit in terms if benefit.get("copay_cents")
                    and str(benefit.get("copay_period") or "").upper() in {"VISIT", "27", "DAY", "7"}}
    if len(visit_copays) > 1:
        return None
    needed = [field for field, values in zip(_BALANCES, (ded_values, oop_values)) if values == {None}] + missing_terms
    if not needed:
        return None
    sequence_allowed = bool(missing_terms and not terms[0].get("cost_share_sequence")
                            and not (lines[0].get("_arrival_scenario_rules") or {}).get("cost_share_sequence"))
    snapshot = {"fields": needed, "sequence_allowed": sequence_allowed, "lines": [
        {key: line[key] for key in ("id", "code", "units", "unit_allowed_cents", "rate_id")} | {
            "rules": line.get("_arrival_scenario_rules") or {},
            "terms": {key: benefit.get(key) for key in (*_BALANCES, "deductible_applies", "copay_cents",
                "coinsurance_percent", "copay_id", "copay_period", "cost_share_sequence")}}
        for line, benefit in zip(lines, terms)]}
    # Prove all other calculator inputs are available before asking staff to call.
    sample_answers = {field: 1 for field in needed}
    if sequence_allowed:
        sample_answers["cost_share_sequence"] = "deductible_first"
    if "deductible_applies" in missing_terms:
        sample_answers["deductible_applies"] = True
    for field in ("copay_cents", "coinsurance_basis_points"):
        if field in missing_terms:
            sample_answers[field] = 0
    return snapshot if calculate(snapshot, sample_answers) is not None else None


def calculate(snapshot: dict, answers: dict) -> list[dict] | None:
    """Use shared cent arithmetic and consume each visit accumulator once."""
    deductible_used, oop_used = 0, 0
    copays_used = set()
    rows = []
    try:
        for line in snapshot["lines"]:
            terms = {**line["terms"], **display_answers({key: value for key, value in answers.items() if key not in _BALANCES})}
            deductible = terms["deductible_remaining_cents"]
            oop = terms["oop_remaining_cents"]
            if deductible is None:
                deductible = answers.get("deductible_remaining_cents", 0)
            if oop is None:
                oop = answers["oop_remaining_cents"]
            copay = terms["copay_cents"]
            if "copay_cents" in answers:
                terms["copay_period"] = "VISIT"
            period = str(terms.get("copay_period") or "").upper()
            if copay and period not in {"PROCEDURE", "SERVICE", "VISIT", "27", "DAY", "7"}:
                return None
            visit_copay = period in {"VISIT", "27", "DAY", "7"}
            if visit_copay and terms["copay_id"] in copays_used:
                copay = 0
            if period in {"PROCEDURE", "SERVICE"}:
                copay *= line["units"]
            rules = line["rules"]
            sequence = terms.get("cost_share_sequence") or rules.get("cost_share_sequence")
            # Positive copay and percentage can produce different amounts under
            # a missing order. The call must resolve that before charging.
            if set(answers) & {"copay_cents", "coinsurance_basis_points", "deductible_applies"}:
                percent = Decimal(str(terms["coinsurance_percent"]))
                method = rules.get("cost_share")
                if copay and percent > 0:
                    if not sequence or method not in {"payer_returned", "cumulative"}:
                        return None
                    rules = {**rules, "cost_share": "cumulative"}
                elif copay and method not in {"payer_returned", "copay", "cumulative"}:
                    return None
                elif percent > 0 and method not in {"payer_returned", "coinsurance", "cumulative"}:
                    return None
            calculation = commercial.estimate([{"code": line["code"], "units": line["units"],
                "allowed_cents": line["unit_allowed_cents"], "rate_id": line["rate_id"]}],
                {"active": True, "coverage_level": "individual", "network_status": "in_network",
                 "oop_remaining_cents": max(0, oop - oop_used), "deductible_applies": terms["deductible_applies"],
                 "deductible_remaining_cents": max(0, deductible - deductible_used),
                 "copay_cents": copay, "coinsurance_percent": terms["coinsurance_percent"]},
                {**rules, "cost_share_sequence": sequence})
            if visit_copay:
                copays_used.add(terms["copay_id"])
            deductible_used += calculation["charged_deductible_cents"]
            oop_used += calculation["patient_cents"]
            rows.append({"code": line["code"], "units": line["units"], **calculation})
    except (commercial.CommercialError, KeyError, ValueError, TypeError, ArithmeticError):
        return None
    return rows


def display_answers(answers: dict) -> dict:
    """Use the same patient-facing financial values as normalized payer evidence."""
    values = {key: value for key, value in answers.items() if key != "coinsurance_basis_points"}
    if "coinsurance_basis_points" in answers:
        values["coinsurance_percent"] = str(Decimal(answers["coinsurance_basis_points"]) / 100)
    if "deductible_applies" in answers:
        values["deductible_applicability"] = "APPLIES" if answers["deductible_applies"] else "DOES_NOT_APPLY"
    return values
