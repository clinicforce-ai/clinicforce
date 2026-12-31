"""Keep category-level limits available without converting them into procedure benefits."""
from __future__ import annotations

from app.insurance import cpt_rules, prebooking_271, prebooking_recovery
from app.insurance.stedi_benefits.accumulator_evidence import IN_NETWORK, LEVELS, OUT_OF_NETWORK, balance
from app.insurance.stedi_benefits.fields import (
    _benefit_notes, _network_indicator, _procedure, _stedi_entries, coverage_kind,
    eligibility_errors, plan_details, separate_supplementary_plan,
)
from app.insurance.stedi_benefits.linked import same_member_and_medical_plan
from app.insurance.stedi_benefits.status import dated_rows


def _category_rows(payload: dict, category: str, pos: str, day: str, tier: str) -> list[dict]:
    """Only unqualified professional limits from the same service category and setting."""
    network = IN_NETWORK if tier == "in_network" else OUT_OF_NETWORK
    rows = []
    for row in _stedi_entries(payload):
        if (row.get("code") != "G" or _procedure(row) or category not in (row.get("serviceTypeCodes") or [])
                or _network_indicator(row) not in network or coverage_kind(row, payload) != "medical"):
            continue
        places = row.get("placesOfService") or []
        if places and not any(place.get("code") == pos for place in places if isinstance(place, dict)):
            continue
        notes = _benefit_notes([row.get("messages"), row.get("additionalInformation")])
        if any(note.strip().casefold() != "professional" for note in notes):
            continue
        rows.append(row)
    applicable, invalid = dated_rows(payload, rows, day)
    return [] if invalid else applicable


def record(terms: dict, primary: dict, selected: dict, code: str, category: str, day: str, pos: str) -> None:
    """Expose a category ceiling to research and the staff screen, never as a charge."""
    definition = cpt_rules.service_definition(code)
    tier = terms.get("network_status")
    if (not definition.get("exact_cpt_only") or category != definition.get("service_type")
            or tier not in {"in_network", "out_of_network"} or not pos or not day
            or terms.get("active") is not True or terms.get("service_date_matches") is False
            or terms.get("service_coverage_confirmed") is False or terms.get("has_secondary")
            or any(terms.get(k) for k in ("coverage_dates_invalid", "coverage_status_conflict", "source_errors",
                                          "historical_only", "oop_remaining_conflict_ids", "oop_annual_conflict_ids"))
            or ((terms.get("accumulator_evidence") or {}).get("oop") or {}).get(tier)):
        return
    provider = (primary.get("provider") or {}).get("npi")
    if not provider or not same_member_and_medical_plan(primary, selected):
        return
    sources = (primary, (primary.get("_service_payloads") or {}).get(category), selected)
    evidence = {"individual": [], "family": []}
    for index, receipt in enumerate(sources):
        if not receipt or any(receipt is prior for prior in sources[:index]):
            continue
        if (receipt.get("provider") or {}).get("npi") != provider:
            continue
        if (not same_member_and_medical_plan(primary, receipt) or eligibility_errors(receipt)
                or prebooking_recovery.warning_actions(receipt) or prebooking_271.rejection_rows(receipt)
                or receipt.get("_prebooking_raw_conflicts") or separate_supplementary_plan(receipt)):
            continue
        if plan_details(primary).get("group_number") != plan_details(receipt).get("group_number"):
            continue
        from app.insurance import commercial, prebooking_evidence
        medical = commercial.normalize_stedi_271(receipt, "30", False, service_date=day)
        if (medical.get("active") is not True or medical.get("service_date_matches") is False
                or any(medical.get(k) for k in ("source_errors", "coverage_status_conflict", "has_secondary",
                                                "coverage_dates_invalid", "historical_only"))):
            continue
        prefix = "category:" + prebooking_evidence.signature(receipt)[:16]
        for row in _category_rows(receipt, category, pos, day, tier):
            level = LEVELS.get(str(row.get("coverageLevelCode") or row.get("coverageLevel") or "").upper())
            if level:
                evidence[level].append({**row, "evidence_path": f"{prefix}:{row['evidence_path']}"})
    limits = {level: balance(rows) for level, rows in evidence.items() if rows}
    if not limits or any(row["conflict"] for row in limits.values()):
        return
    terms.setdefault("accumulator_evidence", {})["category_oop"] = {tier: limits}


def nonbinding_floor(terms: dict, upper: int) -> tuple[int, list[str]] | None:
    """A covered service with supported cost sharing may use a nonbinding ceiling only."""
    if (terms.get("service_coverage_confirmed") is not True or terms.get("service_date_matches") is not True
            or terms.get("network_status") != "in_network" or not terms.get("selected_benefit_ids")
            or terms.get("oop_remaining_cents") is not None or terms.get("oop_balance_scope")
            or any(terms.get(k) for k in ("separate_copay_limit", "family_oop_zero_applies", "family_oop_id",
                                           "oop_remaining_conflict_ids", "oop_annual_conflict_ids",
                                           "oop_quarantined_ids", "oop_medical_candidate_ids", "has_secondary"))):
        return None
    levels = ((terms.get("accumulator_evidence") or {}).get("category_oop") or {}).get("in_network") or {}
    if set(levels) != {"individual", "family"}:
        return None
    if any(row.get("conflict") or not row.get("source_id") or type(row.get("remaining_cents")) is not int
           or row["remaining_cents"] < upper for row in levels.values()):
        return None
    return min(row["remaining_cents"] for row in levels.values()), [row["source_id"] for row in levels.values()]
