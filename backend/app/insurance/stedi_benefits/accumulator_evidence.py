"""Source-scoped amounts for an individual or family accumulator."""
from __future__ import annotations

from app.insurance.stedi_benefits.fields import _network_indicator, _stedi_cents

_PERIODS = {
    "23": "annual", "CALENDAR_YEAR": "annual", "22": "benefit_year", "SERVICE_YEAR": "benefit_year",
    "24": "accumulated", "YEAR_TO_DATE": "accumulated", "29": "remaining", "REMAINING": "remaining",
}
LEVELS = {"IND": "individual", "INDIVIDUAL": "individual", "FAM": "family", "FAMILY": "family"}
SHARED = {"W", "IN_AND_OUT_OF_NETWORK"}
IN_NETWORK = {"Y", "YES", "IN_NETWORK"}
OUT_OF_NETWORK = {"N", "NO", "OUT_OF_NETWORK"}


def balance(rows: list[dict]) -> dict:
    """Use a returned remaining amount or derive one within one calendar period."""
    periods: dict[str, list[dict]] = {}
    for row in rows:
        qualifier = str(row.get("timeQualifierCode") or row.get("timeQualifier") or "").upper()
        if period := _PERIODS.get(qualifier):
            periods.setdefault(period, []).append(row)
    values = {period: {_stedi_cents(row.get("benefitAmount")) for row in group}
              for period, group in periods.items()}
    conflict = any(len(amounts) != 1 or None in amounts for amounts in values.values())
    amounts = {period: next(iter(candidates)) for period, candidates in values.items()
               if len(candidates) == 1 and None not in candidates}
    annual, accumulated, remaining = (amounts.get(key) for key in ("annual", "accumulated", "remaining"))
    benefit_year = amounts.get("benefit_year")
    derived = annual - accumulated if annual is not None and accumulated is not None else None
    if (derived is not None and (derived < 0 or remaining is not None and derived != remaining)
            or annual is not None and remaining is not None and remaining > annual
            or benefit_year is not None and remaining is not None and remaining > benefit_year):
        conflict = True
    ids = [row["evidence_path"] for group in periods.values() for row in group]
    source = None
    if not conflict:
        if remaining is not None:
            source = periods["remaining"][0]["evidence_path"]
        elif derived is not None:
            remaining = derived
            source = "+".join(periods[p][0]["evidence_path"] for p in ("annual", "accumulated"))
    annual_rows = periods.get("annual") if annual is not None else periods.get("benefit_year") if benefit_year is not None else None
    remaining_options = values.get("remaining", set())
    ceilings = values.get("annual", set()) | values.get("benefit_year", set())
    spent_options = values.get("accumulated", set())
    coherent = (bool(remaining_options) and None not in remaining_options | ceilings | spent_options
                and (not ceilings or max(remaining_options) <= min(ceilings))
                and (not spent_options or len(ceilings) == 1 and
                     {next(iter(ceilings)) - amount for amount in spent_options} == remaining_options))
    return {"remaining_candidates_cents": sorted(remaining_options) if coherent else [],
            "annual_cents": annual if annual is not None else benefit_year,
            "annual_source_id": annual_rows[0]["evidence_path"] if annual_rows else None,
            "annual_period": "calendar_year" if annual is not None else "service_year" if benefit_year is not None else None,
            "accumulated_cents": accumulated, "remaining_cents": None if conflict else remaining,
            "conflict": conflict, "evidence_ids": ids, "source_id": source,
            "network_scope": "shared_tiers" if rows and all(_network_indicator(row) in SHARED for row in rows) else "tier"}


def nonbinding_oop_floor(rows: list[dict], network=IN_NETWORK) -> int | None:
    """A disputed snapshot can be immaterial when every coherent balance is high.

    Require a single calendar-year ceiling and all reported year-to-date
    amounts to reconcile exactly with the corresponding remaining candidates.
    Shared-tier balances also have to be explicitly returned.
    """
    tier = [row for row in rows if _network_indicator(row) in network]
    shared = [row for row in rows if _network_indicator(row) in SHARED]

    def values(group, period):
        return {_stedi_cents(row.get("benefitAmount")) for row in group
                if _PERIODS.get(str(row.get("timeQualifierCode") or row.get("timeQualifier") or "").upper()) == period}

    ceiling, spent, remaining = (values(tier, period) for period in ("annual", "accumulated", "remaining"))
    if len(ceiling) != 1 or not spent or not remaining or None in ceiling | spent | remaining or values(tier, "benefit_year"):
        return None
    annual = next(iter(ceiling))
    if annual <= 0 or {annual - amount for amount in spent} != remaining:
        return None
    shared_remaining = values(shared, "remaining")
    if shared and (not shared_remaining or None in shared_remaining):
        return None
    minimum = min(remaining | shared_remaining)
    return minimum if minimum >= 0 else None
