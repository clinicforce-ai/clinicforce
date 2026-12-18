"""Keep current, bound evidence available across prospective service inquiries."""
from __future__ import annotations

import hashlib
import json

from app.insurance.stedi_benefits.fields import _stedi_entries, _procedure
from app.insurance.stedi_benefits.linked import same_member_and_medical_plan
from app.insurance.prebooking_271 import _scope, _atomic_rows

ESTIMATION_REFERENCE_BASES = {"bcbstx_rate_fallback", "prior_contract_reference", "medicare_fee_benchmark",
                              "clinic_cash_schedule_reference", "tic_published_reference"}


def signature(payload: dict) -> str:
    """Ignore receipt IDs, ordering and request echoes when detecting repeated benefits."""
    primary = {key: value for key, value in payload.items() if not key.startswith("_prebooking_")}
    rows = []
    for whole in _stedi_entries(primary):
        for row in _atomic_rows(whole):
            dates = {key: value for key, value in (row.get("dates") or {}).items() if key != "service"}
            rows.append((_scope(row), row.get("benefitAmount"), row.get("benefitPercent", row.get("percent")),
                         row.get("status"), dates, row.get("quantity"), row.get("authOrCertIndicator"),
                         row.get("insuranceType"), row.get("additionalInformation")))
    data = sorted({json.dumps(row, sort_keys=True, default=str) for row in rows})
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def with_general_accumulators(primary: dict, selected: dict) -> dict:
    if primary is selected or not same_member_and_medical_plan(primary, selected):
        return selected
    existing = _stedi_entries(selected)
    linked = []
    for row in _stedi_entries(primary):
        if (row.get("code") not in {"C", "G"} or _procedure(row)
                or "30" not in (row.get("serviceTypeCodes") or [])):
            continue
        # Preserve a general balance even if the targeted response has only
        # a service-level balance. Do not duplicate identical general rows.
        if any(_scope(row) == _scope(other) and row.get("benefitAmount") == other.get("benefitAmount")
               and row.get("dates") == other.get("dates") for other in existing):
            continue
        linked.append({**row, "evidence_path": "primary:" + row["evidence_path"]})
    return {**selected, "_prebooking_linked_rows": linked}


def independent_after_unresolved(line: dict, terms: dict, preceding: list[dict],
                                  deductible_used: int, oop_used: int) -> bool:
    """A preceding uncertain charge cannot change a provably independent share."""
    unresolved = [row for row in preceding if row.get("calculation") is None]
    allowed = line.get("allowed_cents")
    if (terms.get("network_status") != "in_network" or type(allowed) is not int
            or any(type(row.get("allowed_cents")) is not int for row in unresolved)):
        return False
    upper = sum(row["allowed_cents"] for row in unresolved)
    oop = terms.get("oop_remaining_cents")
    if oop == 0:
        return True
    if type(oop) is not int or oop - oop_used < upper + allowed:
        return False
    deductible = terms.get("deductible_remaining_cents")
    if not (terms.get("deductible_applies") is False or deductible == 0
            or terms.get("deductible_applies") is True and type(deductible) is int
            and deductible - deductible_used >= upper + allowed
            and terms.get("cost_share_sequence") == "deductible_first"):
        return False
    if terms.get("copay_cents") == 0 or str(terms.get("copay_period")).upper() in {"SERVICE", "PROCEDURE"}:
        return True
    category = (terms.get("prospective_public_plan_rule") or {}).get("category")
    return bool(category and all(
        (row["benefits"].get("prospective_public_plan_rule") or {}).get("category") not in {None, category}
        for row in unresolved))


def nonbinding_family_bound(terms: dict, kind: str, maximum_charge: int) -> int | None:
    """Prove that either household rule produces the same cost for this charge.

    The lower bound is a calculation input only; the actual remaining family
    or individual amount and household rule stay unresolved in payer evidence.
    """
    if terms.get(f"{kind}_balance_scope") != "family_rule_unverified" or maximum_charge < 0:
        return None
    tier = terms.get("network_status")
    levels = ((terms.get("accumulator_evidence") or {}).get(kind) or {}).get(tier) or {}
    balances = [levels.get(level) or {} for level in ("individual", "family")]
    if any(row.get("conflict") or type(row.get("remaining_cents")) is not int for row in balances):
        return None
    lower = min(row["remaining_cents"] for row in balances)
    return lower if lower >= maximum_charge else None


def invariant_calculation_inputs(terms: dict, allowed: int | None, selected: list[dict], rates: list[dict]) -> tuple[dict, list[str]]:
    if type(allowed) is not int or not selected or any(type(row.get("units")) is not int or row["units"] < 1 for row in selected):
        return {}, []
    # An upper bound for the whole encounter prevents double counting shared
    # balances while the actual controlling household rule remains unknown.
    maxima = [max((rate["allowed_cents"] * row["units"] for rate in rates
                   if rate.get("code") == row.get("code") and type(rate.get("allowed_cents")) is int), default=-1)
              for row in selected]
    if any(amount < 0 for amount in maxima):
        return {}, []
    upper = sum(maxima)
    values, issues = {}, []
    for kind, name in (("oop", "out of pocket"), ("deductible", "deductible")):
        if kind == "deductible" and (terms.get("deductible_applies") is not True or terms.get("cost_share_sequence") != "deductible_first"):
            continue
        bound = nonbinding_family_bound(terms, kind, upper)
        if bound is not None:
            values[f"{kind}_remaining_cents"] = bound
            issues.append(f"Confirm whether the family or individual {name} controls this service.")
    return values, issues


_EPO_COST_SHARE_ISSUES = {
    'The insurer returned different coinsurance rows for this service. Their percentages or visit conditions differ, and the reply did not identify which one applies to this visit.',
    'Confirm which copay or coinsurance term applies, including any visit-count conditions.',
}


def full_deductible_covers_line(line: dict, terms: dict, codes: list[dict], *, deductible_used: int = 0, oop_used: int = 0, prospective: bool = False) -> bool:
    """A zero post-deductible base makes differing percentages immaterial."""
    allowed = line.get('allowed_cents')
    office_codes = {str(n) for n in (*range(99202, 99206), *range(99212, 99216))}
    legacy_office = (len(codes) == 1 and line.get('code') in office_codes
            and line.get('units') == 1 and not line.get('modifiers')
            and line.get('allowed_basis') == 'clinic_contract')
    explicit_sequence = (prospective and terms.get('cost_share_sequence') == 'deductible_first'
                         and not terms.get('cost_share_sequence_conflict')
                         and terms.get('network_status') == 'in_network'
                         and line.get('allowed_basis') in {'clinic_contract', 'payer_fee_schedule', 'aetna_fee_schedule',
                             'bcbstx_rate_fallback', 'prior_contract_reference', 'medicare_fee_benchmark', 'clinic_cash_schedule_reference', 'tic_published_reference'})
    return ((legacy_office or explicit_sequence)
            and (line.get('rate_resolution') or {}).get('status') == 'RESOLVED'
            and type(allowed) is int and allowed > 0
            and terms.get('deductible_applies') is True
            and terms.get('deductible_balance_scope') not in {'family_fallback', 'family_rule_unverified', 'conflict'}
            and terms.get('oop_balance_scope') not in {'family_fallback', 'family_rule_unverified', 'conflict'}
            and bool(terms.get('deductible_id') and terms.get('oop_id'))
            and type(terms.get('deductible_remaining_cents')) is int
            and terms['deductible_remaining_cents'] - deductible_used >= allowed
            and type(terms.get('oop_remaining_cents')) is int
            and terms['oop_remaining_cents'] - oop_used >= allowed
            and (explicit_sequence or terms.get('copay_cents') is None and terms.get('coinsurance_percent') is None)
            and bool(line['issues'])
            and set(line['issues']) <= _EPO_COST_SHARE_ISSUES)


def pricing_facts(result: dict | None) -> list[dict]:
    """Give Bedrock the actual selected terms and rejected line reasons."""
    facts = []
    priced = {row.get("code"): row for row in ((result or {}).get("_pricing_scope") or {}).get("priced_rows", {}).values()}
    for line in (result or {}).get("lines") or []:
        terms = (priced.get(line.get("code")) or {}).get("benefits") or line.get("benefits") or {}
        facts.append({"code": line.get("code"), "units": line.get("units"),
                      "allowed_cents": line.get("allowed_cents"), "patient_cents": line.get("patient_cents"),
                      "rate_basis": line.get("rate_basis"), "issues": line.get("issues") or [],
                      "terms": {key: terms.get(key) for key in (
                          "copay_cents", "coinsurance_percent", "deductible_annual_cents",
                          "deductible_remaining_cents", "deductible_applicability", "oop_annual_cents",
                          "oop_remaining_cents", "accumulator_evidence", "selected_benefit_ids",
                          "copay_id", "deductible_id", "deductible_applicability_ids", "oop_id",
                          "copay_period", "cost_share_sequence", "prospective_public_plan_rule")}})
    return facts


def progress_phase(tool: str) -> str:
    if tool in {"find_library_documents", "search_library_document", "read_clinical_library", "research_public_rates", "read_historical_claim_evidence"}:
        return "checking_clinic_pricing"
    if tool in {"discover_plan_identity", "read_financial_policy"}:
        return "searching_records"
    if tool in {"research_plan_documents", "find_public_documents", "read_public_document", "read_payer_knowledge"}:
        return "checking_payer_rules"
    if tool in {"check_payer_coordination", "verify_secondary_benefits"}:
        return "checking_secondary_coverage"
    return "recovering_eligibility"
