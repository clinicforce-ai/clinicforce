"""Resolve prospective accumulator scope before the shared cent calculation."""
from __future__ import annotations

import re

from app.insurance.stedi_benefits.fields import _benefit_notes, _network_indicator, _procedure, _stedi_cents
from app.insurance.stedi_benefits.selection import select_benefit_rows

_PERIODS = {"23": "annual", "CALENDAR_YEAR": "annual", "24": "used",
            "YEAR_TO_DATE": "used", "29": "remaining", "REMAINING": "remaining"}
_LEVELS = {"IND": "individual", "INDIVIDUAL": "individual", "FAM": "family", "FAMILY": "family"}
_SHARED = {"W", "IN_AND_OUT_OF_NETWORK"}
_IN = {"Y", "YES", "IN_NETWORK"}
_OUT = {"N", "NO", "OUT_OF_NETWORK"}


def _balance(rows: list[dict]) -> tuple[int | None, str | None, bool]:
    periods: dict[str, list[dict]] = {}
    for row in rows:
        period = str(row.get("timeQualifierCode") or row.get("timeQualifier") or "").upper()
        if period in _PERIODS:
            periods.setdefault(_PERIODS[period], []).append(row)
    values = {period: {_stedi_cents(row.get("benefitAmount")) for row in group}
              for period, group in periods.items()}
    if any(len(candidates) != 1 or None in candidates for candidates in values.values()):
        return None, None, True
    amounts = {period: next(iter(candidates)) for period, candidates in values.items()}
    annual, used, remaining = (amounts.get(key) for key in ("annual", "used", "remaining"))
    derived = annual - used if annual is not None and used is not None else None
    if (derived is not None and (derived < 0 or remaining is not None and remaining != derived)
            or annual is not None and remaining is not None and remaining > annual):
        return None, None, True
    if remaining is not None:
        return remaining, periods["remaining"][0]["evidence_path"], False
    if derived is not None:
        return derived, "+".join(periods[p][0]["evidence_path"] for p in ("annual", "used")), False
    return None, None, False


def apply(terms: dict, payload: dict, stc: str, code: str, day: str, rules: dict) -> None:
    """Require an explicit household rule before choosing between competing balances."""
    tier = terms.get("network_status")
    if tier not in {"in_network", "out_of_network"} or terms.get("family_oop_zero_applies") is True:
        return
    network = _IN if tier == "in_network" else _OUT
    selected = select_benefit_rows(payload, stc, tier == "in_network", procedure_code=code,
        service_date=day, selected_ids=None, provider_out_of_network_verified=tier == "out_of_network",
        office_service_types=rules.get("office_service_types"), place_of_service=rules.get("place_of_service"),
        visit_context=rules.get("visit_context"), provider_npi=rules.get("provider_npi"),
        provider_specialties=rules.get("provider_specialties"))
    category = selected.service_type_code
    for kind, eb, missing in (
        ("deductible", "C", "Confirm the remaining individual deductible that applies to this visit."),
        ("oop", "G", "Confirm the remaining individual out-of-pocket maximum."),
    ):
        if kind == "deductible" and terms.get("deductible_applies") is False:
            continue
        rows = []
        for row in selected.entries:
            if row.get("code") != eb or _network_indicator(row) not in network | _SHARED:
                continue
            level = _LEVELS.get(str(row.get("coverageLevelCode") or row.get("coverageLevel") or "").upper())
            services = row.get("serviceTypeCodes") or []
            specificity = (3 if _procedure(row) == code else 0 if _procedure(row)
                           else 2 if category in services and category != "30" else 1 if "30" in services else 0)
            if level and specificity:
                rows.append((level, (specificity, int(_network_indicator(row) in network)), row))
        scoped = {}
        for level in ("individual", "family"):
            eligible = [(rank, row) for row_level, rank, row in rows if row_level == level]
            if eligible:
                top = max(rank for rank, _ in eligible)
                scoped[level] = [row for rank, row in eligible if rank == top]
        ind, ind_id, ind_conflict = _balance(scoped.get("individual", []))
        fam, fam_id, fam_conflict = _balance(scoped.get("family", []))
        labels = {re.sub(r"[^a-z ]", "", note.casefold()).strip()
                  for _, _, row in rows for note in _benefit_notes([row.get("messages"), row.get("additionalInformation")])}
        name = "deductible" if kind == "deductible" else "out of pocket"
        if f"separate service {name}" in labels and category != "30":
            terms[f"{kind}_pool"] = f"service:{category}"
        modes = set()
        if f"embedded individual {name}" in labels or f"embedded {name}" in labels:
            modes.add("embedded")
        if f"aggregate family {name}" in labels or f"nonembedded family {name}" in labels:
            modes.add("aggregate")
        # An active exact clinic profile may supply a documented plan rule.
        configured = rules.get(f"{kind}_family_rule")
        if configured in {"embedded", "aggregate"}:
            modes.add(configured)
        current = terms.get(f"{kind}_remaining_cents")
        if len(modes) > 1 or ind_conflict or fam_conflict and modes:
            terms["review_reasons"].append(f"Conflicting applicable {name} accumulator evidence.")
            continue
        mode = next(iter(modes), None)
        if mode == "aggregate":
            balance, source = fam, fam_id
        elif mode == "embedded" and ind is not None and fam is not None:
            balance, source = min(ind, fam), f"{ind_id}+{fam_id}"
        elif mode == "embedded" and (ind == 0 or fam == 0):
            balance, source = 0, ind_id if ind == 0 else fam_id
        elif mode == "embedded" and kind == "oop" and ind is not None and not scoped.get("family"):
            balance, source = ind, ind_id
        elif mode == "embedded":
            balance, source = None, None
        else:
            # Explicit individual remaining evidence stays usable in the
            # absence of a household rule unless a competing positive family
            # balance could reduce what the member would pay.
            if ind is not None and fam is not None and fam > 0 and fam != ind:
                terms["review_reasons"].append(f"Confirm whether the family or individual {name} controls this service.")
                continue
            if current is not None or ind is None:
                continue
            balance, source = ind, ind_id
        terms[f"{kind}_remaining_cents"] = balance
        terms[f"{kind}_id"] = source
        terms[f"{kind}_balance_scope"] = mode or "individual"
        terms["review_reasons"] = [reason for reason in terms["review_reasons"] if reason != missing]
        if balance is None:
            terms["review_reasons"].append(f"Confirm the remaining {mode} {name} for this service.")
        elif kind == "deductible" and balance == 0:
            terms["deductible_applicability"] = "ALREADY_MET"
    terms["requires_review"] = bool(terms["review_reasons"])
