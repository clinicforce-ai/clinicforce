"""Calculate from missing member balances confirmed in the exact payer call."""
from __future__ import annotations

from app.insurance import commercial, prebooking_invariants

_BALANCES = ("deductible_remaining_cents", "oop_remaining_cents")
_UNVERIFIED = {"family_fallback", "family_rule_unverified", "conflict"}
_MISSING_BALANCES = {"Remaining individual deductible and out-of-pocket values are required.",
                     "The applicable remaining out-of-pocket balance is required.",
                     "Resolve the preceding service before allocating the remaining visit balances."}


def resolved_balance_issue(reason: str) -> bool:
    return (reason in _MISSING_BALANCES or reason.startswith((
        "Confirm the remaining individual deductible", "Confirm the remaining individual out-of-pocket",
        "The insurer did not return enough applicable benefit terms", "ClinicForce did not complete the selected service price calculation"
    )))


def scope(lines: list[dict]) -> dict | None:
    """Retain the bound calculator inputs for a completed staff estimate."""
    if not lines or len(lines) > 30:
        return None
    charged_deductible = []
    terms = [line.get("benefits") or {} for line in lines]
    for line, benefit in zip(lines, terms):
        if (line.get("conditions") or (line.get("rate_resolution") or {}).get("status") != "RESOLVED"
                or line.get("allowed_basis") not in prebooking_invariants._EXACT_RATE_BASES
                or type(line.get("unit_allowed_cents")) is not int or not line.get("rate_id")
                or benefit.get("active") is not True or benefit.get("coverage_level") != "individual"
                or benefit.get("network_status") != "in_network" or benefit.get("separate_copay_limit")
                or benefit.get("excluded_service_evidence_ids") or benefit.get("unresolved_limit_ids")
                or benefit.get("diagnosis_unverified_ids") or benefit.get("source_errors")
                or benefit.get("cost_share_sequence_conflict")
                or benefit.get("oop_balance_scope") in _UNVERIFIED
                or benefit.get("deductible_balance_scope") in _UNVERIFIED
                or benefit.get("oop_remaining_conflict_ids") or benefit.get("oop_annual_conflict_ids")
                or benefit.get("deductible_applies") not in {True, False}
                or any(reason not in _MISSING_BALANCES
                       and not reason.startswith(prebooking_invariants._ARITHMETIC_REASONS)
                       for reason in line.get("issues") or [])
                or type(benefit.get("oop_remaining_cents")) is int and not benefit.get("oop_id")
                or benefit.get("deductible_applies") and type(benefit.get("deductible_remaining_cents")) is int
                   and not benefit.get("deductible_id")
                or not benefit.get("copay_id") or not benefit.get("coinsurance_id")
                or benefit.get("copay_cents") is None or benefit.get("coinsurance_percent") is None):
            return None
        if benefit["deductible_applies"]:
            charged_deductible.append(benefit)
    oop_values = {benefit.get("oop_remaining_cents") for benefit in terms}
    ded_values = {benefit.get("deductible_remaining_cents") for benefit in charged_deductible}
    if len(oop_values) > 1 or len(ded_values) > 1:
        return None
    for pool, groups in (("oop", terms), ("deductible", charged_deductible)):
        keys = {benefit.get(f"{pool}_pool") or benefit.get(f"{pool}_id") for benefit in groups}
        if len(groups) > 1 and (len(keys) != 1 or None in keys):
            return None
    visit_copays = {benefit["copay_id"] for benefit in terms if benefit["copay_cents"]
                    and str(benefit.get("copay_period") or "").upper() in {"VISIT", "27", "DAY", "7"}}
    if len(visit_copays) > 1:
        return None
    needed = [field for field, values in zip(_BALANCES, (ded_values, oop_values)) if values == {None}]
    if not needed:
        return None
    snapshot = {"fields": needed, "lines": [
        {key: line[key] for key in ("id", "code", "units", "unit_allowed_cents", "rate_id")} | {
            "rules": line.get("_arrival_scenario_rules") or {},
            "terms": {key: benefit.get(key) for key in (*_BALANCES, "deductible_applies", "copay_cents",
                "coinsurance_percent", "copay_id", "copay_period", "cost_share_sequence")}}
        for line, benefit in zip(lines, terms)]}
    # Prove all other calculator inputs are available before asking staff to call.
    return snapshot if calculate(snapshot, dict.fromkeys(needed, 1)) is not None else None


def calculate(snapshot: dict, answers: dict) -> list[dict] | None:
    """Use shared cent arithmetic and consume each visit accumulator once."""
    deductible_used, oop_used = 0, 0
    copays_used = set()
    rows = []
    try:
        for line in snapshot["lines"]:
            terms = line["terms"]
            deductible = terms["deductible_remaining_cents"]
            oop = terms["oop_remaining_cents"]
            if deductible is None:
                deductible = answers.get("deductible_remaining_cents", 0)
            if oop is None:
                oop = answers["oop_remaining_cents"]
            copay = terms["copay_cents"]
            period = str(terms.get("copay_period") or "").upper()
            if copay and period not in {"PROCEDURE", "SERVICE", "VISIT", "27", "DAY", "7"}:
                return None
            visit_copay = period in {"VISIT", "27", "DAY", "7"}
            if visit_copay and terms["copay_id"] in copays_used:
                copay = 0
            if period in {"PROCEDURE", "SERVICE"}:
                copay *= line["units"]
            calculation = commercial.estimate([{"code": line["code"], "units": line["units"],
                "allowed_cents": line["unit_allowed_cents"], "rate_id": line["rate_id"]}],
                {"active": True, "coverage_level": "individual", "network_status": "in_network",
                 "oop_remaining_cents": max(0, oop - oop_used), "deductible_applies": terms["deductible_applies"],
                 "deductible_remaining_cents": max(0, deductible - deductible_used),
                 "copay_cents": copay, "coinsurance_percent": terms["coinsurance_percent"]},
                {**line["rules"], "cost_share_sequence": terms.get("cost_share_sequence") or line["rules"].get("cost_share_sequence")})
            if visit_copay:
                copays_used.add(terms["copay_id"])
            deductible_used += calculation["charged_deductible_cents"]
            oop_used += calculation["patient_cents"]
            rows.append({"code": line["code"], "units": line["units"], **calculation})
    except (commercial.CommercialError, KeyError, ValueError, TypeError, ArithmeticError):
        return None
    return rows
