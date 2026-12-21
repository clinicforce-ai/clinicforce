"""Resolve prospective accumulator scope before the shared cent calculation."""
from __future__ import annotations

import re
from decimal import Decimal

from app.insurance.stedi_benefits.accumulator_evidence import IN_NETWORK, LEVELS, OUT_OF_NETWORK, SHARED, balance, nonbinding_oop_floor
from app.insurance.stedi_benefits.fields import _benefit_notes, _network_indicator, _procedure, _stedi_entries, oop_plan_association
from app.insurance.stedi_benefits.selection import select_benefit_rows
from app.insurance.stedi_benefits.status import dated_rows


def apply(terms: dict, payload: dict, stc: str, code: str, day: str, rules: dict) -> None:
    """Require an explicit household rule before choosing between competing balances."""
    tier = terms.get("network_status")
    if tier not in {"in_network", "out_of_network"}:
        return
    selected = select_benefit_rows(payload, stc, tier == "in_network", procedure_code=code,
        service_date=day, selected_ids=None, provider_out_of_network_verified=tier == "out_of_network",
        office_service_types=rules.get("office_service_types"), place_of_service=rules.get("place_of_service"),
        office_visit=code.startswith("992"), include_all_accumulator_tiers=True,
        visit_context=rules.get("visit_context"), provider_npi=rules.get("provider_npi"),
        provider_specialties=rules.get("provider_specialties"))
    category = selected.service_type_code
    entries, _ = dated_rows(payload, selected.entries, day)
    for kind, eb, missing in (
        ("deductible", "C", "Confirm the remaining individual deductible that applies to this visit."),
        ("oop", "G", "Confirm the remaining individual out-of-pocket maximum."),
    ):
        candidates = []
        for row in entries:
            if row.get("code") != eb:
                continue
            level = LEVELS.get(str(row.get("coverageLevelCode") or row.get("coverageLevel") or "").upper())
            services = row.get("serviceTypeCodes") or []
            proc = _procedure(row)
            specificity = (3 if proc == code else 0 if proc
                           else 2 if category != "30" and category in services else 1 if "30" in services else 0)
            if level and specificity:
                candidates.append((level, specificity, _network_indicator(row), row))
        by_tier = {}
        scoped_rows = {}
        for tier_name, network in (("in_network", IN_NETWORK), ("out_of_network", OUT_OF_NETWORK)):
            by_tier[tier_name] = {}
            scoped_rows[tier_name] = {}
            for level in ("individual", "family"):
                eligible = [((score, int(indicator in network)), row)
                            for row_level, score, indicator, row in candidates
                            if row_level == level and indicator in network | SHARED]
                if not eligible:
                    continue
                top = max(rank for rank, _ in eligible)
                selected_rows = [row for rank, row in eligible if rank == top]
                ranked_balance = balance(selected_rows)
                general_rows = [row for rank, row in eligible if rank[0] == 1 and rank[1] == top[1]]
                general = balance(general_rows)
                # Only supplement the same accumulator when its independently
                # returned remaining value agrees. A service-specific balance
                # with a different amount must retain its own scope.
                if (top[0] > 1 and not ranked_balance["conflict"] and not general["conflict"]
                        and ranked_balance["remaining_cents"] is not None
                        and ranked_balance["remaining_cents"] == general["remaining_cents"]
                        and ranked_balance["annual_cents"] in {None, general["annual_cents"]}
                        and not any(_benefit_notes([row.get("messages"), row.get("additionalInformation")])
                                    for row in selected_rows)):
                    ranked_balance = {**general, **{key: value for key, value in ranked_balance.items()
                                      if value is not None and key not in {"annual_period", "evidence_ids", "source_id"}},
                                      "evidence_ids": list(dict.fromkeys(general["evidence_ids"] + ranked_balance["evidence_ids"]))}
                    ranked_balance["source_id"] = general["source_id"]
                    selected_rows = general_rows
                scoped_rows[tier_name][level] = selected_rows
                by_tier[tier_name][level] = ranked_balance
        terms.setdefault("accumulator_evidence", {})[kind] = by_tier
        if kind == "deductible" and terms.get("deductible_applies") is False:
            continue
        scoped = scoped_rows[tier]
        individual, family = (by_tier[tier].get(level, {}) for level in ("individual", "family"))
        ind, ind_id, ind_conflict = (individual.get(key) for key in ("remaining_cents", "source_id", "conflict"))
        fam, fam_id, fam_conflict = (family.get(key) for key in ("remaining_cents", "source_id", "conflict"))
        labels = {re.sub(r"[^a-z ]", "", note.casefold().replace("-", " ")).strip()
                  for rows in scoped.values() for row in rows
                  for note in _benefit_notes([row.get("messages"), row.get("additionalInformation")])}
        name = "deductible" if kind == "deductible" else "out of pocket"
        if f"separate procedure {name}" in labels:
            terms[f"{kind}_pool"] = f"service:cpt:{code}"
        elif f"separate service {name}" in labels and category != "30":
            terms[f"{kind}_pool"] = f"service:{category}"
        modes = set()
        if f"embedded individual {name}" in labels or f"embedded {name}" in labels:
            modes.add("embedded")
        if f"aggregate family {name}" in labels or f"nonembedded family {name}" in labels or f"non embedded family {name}" in labels:
            modes.add("aggregate")
        # An active exact clinic profile may supply a documented plan rule.
        configured = rules.get(f"{kind}_family_rule")
        if kind == "oop" and terms.get("individual_oop_limit_not_applicable") is True:
            modes.add("aggregate")
        if configured in {"embedded", "aggregate"}:
            modes.add(configured)
        published = (rules.get("_prebooking_family_rules") or {}).get(f"{code}:{kind}:{tier}") or {}
        if published.get("year") == day[:4] and published.get("pos") == rules.get("place_of_service"):
            if published.get("mode") in {"embedded", "aggregate"}:
                modes.add(published["mode"])
                terms.setdefault("accumulator_rule_sources", {})[kind] = published.get("sources")
            elif published.get("mode") == "conflict":
                modes.update({"embedded", "aggregate"})
        mode = next(iter(modes), None)
        if (kind == "oop" and tier == "in_network" and ind_conflict and not modes
                and not family and not terms.get("separate_copay_limit")
                and not terms.get("individual_oop_limit_not_applicable")):
            rows = [row for level, _, indicator, row in candidates
                    if level == "individual" and indicator in IN_NETWORK | SHARED]
            # This proof applies only to unqualified, general medical rows
            # within the same plan and compatible benefit dates.
            from itertools import combinations
            from app.insurance.prebooking_271 import _compatible_dates
            conflict_ids = set(terms.get("oop_remaining_conflict_ids") or []) | set(terms.get("oop_annual_conflict_ids") or [])
            if (rows and len({row.get("plan_index") for row in rows}) == 1
                    and conflict_ids <= {row["evidence_path"] for row in rows}
                    and all(set(row.get("serviceTypeCodes") or []) == {"30"} and not _procedure(row)
                            and not row.get("placesOfService")
                            and not _benefit_notes([row.get("messages"), row.get("additionalInformation")])
                            for row in rows)
                    and all(_compatible_dates(left, right) for left, right in combinations(rows, 2))
                    and all(oop_plan_association(row, payload) == "medical" for row in rows
                            if str(row.get("timeQualifierCode") or row.get("timeQualifier") or "").upper()
                            in {"23", "CALENDAR_YEAR", "29", "REMAINING"})):
                floor = nonbinding_oop_floor(rows)
                if floor is not None:
                    terms["oop_nonbinding_floor"] = {"cents": floor, "evidence_ids": [row["evidence_path"] for row in rows]}
                    # The same unqualified combined-tier medical limitations
                    # excluded for a unique in-network OOP balance are also
                    # immaterial when the independent bound is proven.
                    limit_ids = set(terms.get("unresolved_limit_ids") or [])
                    limit_rows = [row for row in _stedi_entries(payload) if row["evidence_path"] in limit_ids]
                    from app.insurance.stedi_benefits.fields import financial_source_errors
                    if (limit_ids and not financial_source_errors(limit_rows) and limit_ids == {row["evidence_path"] for row in limit_rows}
                            and all(row.get("code") == "F" and _network_indicator(row) in SHARED
                                    and set(row.get("serviceTypeCodes") or []) == {"30"}
                                    and not row.get("quantity") and not row.get("placesOfService")
                                    and not _procedure(row) and not _benefit_notes([row.get("messages"), row.get("additionalInformation")])
                                    and row.get("benefitAmount") not in {None, ""} for row in limit_rows)
                            and any(str(row.get("timeQualifierCode") or row.get("timeQualifier") or "").upper() in {"29", "REMAINING"}
                                    for row in limit_rows)
                            and all(Decimal(str(row["benefitAmount"])) >= Decimal(floor) / 100 for row in limit_rows
                                    if str(row.get("timeQualifierCode") or row.get("timeQualifier") or "").upper() in {"29", "REMAINING", "23", "CALENDAR_YEAR"})):
                        terms["oop_nonbinding_floor"]["nonbinding_limit_ids"] = sorted(limit_ids)

        if len(modes) > 1 or (ind_conflict and mode != "aggregate") or (fam_conflict and mode in {"aggregate", "embedded"}):
            terms[f"{kind}_balance_scope"] = "conflict"
            terms[f"{kind}_remaining_cents"] = None
            terms[f"{kind}_id"] = None
            terms["review_reasons"].append(f"Conflicting applicable {name} accumulator evidence.")
            continue
        if mode == "aggregate":
            remaining, source = fam, fam_id
            if kind == "oop":
                terms["oop_annual_cents"] = family.get("annual_cents")
                terms["oop_annual_id"] = family.get("annual_source_id")
        elif mode == "embedded" and ind is not None and fam is not None:
            remaining, source = min(ind, fam), f"{ind_id}+{fam_id}"
        elif mode == "embedded" and (ind == 0 or fam == 0):
            remaining, source = 0, ind_id if ind == 0 else fam_id
        elif mode == "embedded":
            remaining, source = None, None
        elif (kind == "oop" and tier == "in_network" and fam == 0 and fam_id and not fam_conflict
              and type(family.get("annual_cents")) is int and family["annual_cents"] > 0
              and family.get("annual_source_id") and family.get("network_scope") == "tier"
              and family.get("accumulated_cents") in {None, family["annual_cents"]}
              and not terms.get("separate_copay_limit")
              and not terms.get("oop_remaining_conflict_ids") and not terms.get("oop_annual_conflict_ids")
              and exact_office_medical_limit(scoped.get("family", []), entries,
                   payload, code, category, rules.get("place_of_service"))):
            # The family medical ceiling applies under either household
            # structure. Once exhausted, every covered member has zero
            # remaining applicable medical cost sharing for this scope.
            remaining, source = 0, fam_id
            terms["oop_annual_cents"] = family["annual_cents"]
            terms["oop_annual_id"] = family["annual_source_id"]
            mode = "family_limit_met"
        elif (kind == "oop" and tier == "in_network" and ind == 0
              and type(individual.get("annual_cents")) is int and individual["annual_cents"] > 0
              and terms.get("oop_id") == ind_id and terms.get("oop_remaining_cents") == 0
              and (terms.get("oop_annual_cents") == individual["annual_cents"]
                   or exact_office_medical_limit(scoped.get("individual", []), entries,
                        payload, code, category, rules.get("place_of_service")))
              and not terms.get("separate_copay_limit") and not terms.get("individual_oop_limit_not_applicable")
              and not terms.get("oop_remaining_conflict_ids") and not terms.get("oop_annual_conflict_ids")
              and all(oop_plan_association(row, payload) == "medical" for row in scoped.get("individual", []))):
            # The payer supplied a positive individual medical maximum and an
            # exhausted balance for this member in the verified network. That
            # individual ceiling controls covered cost sharing independently of
            # the family's remaining balance. Retain the family evidence; do
            # not infer how an aggregate family deductible works.
            remaining, source = ind, ind_id
            terms["oop_annual_cents"] = individual["annual_cents"]
            terms["oop_annual_id"] = individual.get("annual_source_id")
            mode = "individual_limit_met"
        else:
            # Explicit individual remaining evidence stays usable in the
            # absence of a household rule unless a competing positive family
            # remaining could reduce what the member would pay.
            if ind is not None and fam is not None and fam != ind:
                terms[f"{kind}_balance_scope"] = "family_rule_unverified"
                terms[f"{kind}_remaining_cents"] = None
                terms[f"{kind}_id"] = None
                terms["review_reasons"].append(f"Confirm whether the family or individual {name} controls this service.")
                continue
            if ind is None:
                if fam is not None:
                    terms[f"{kind}_balance_scope"] = "family_rule_unverified"
                    terms[f"{kind}_remaining_cents"] = None
                    terms[f"{kind}_id"] = None
                    terms["review_reasons"].append(f"Confirm which family {name} rule applies to this service.")
                continue
            remaining, source = ind, ind_id
        terms[f"{kind}_remaining_cents"] = remaining
        terms[f"{kind}_id"] = source
        terms[f"{kind}_balance_scope"] = mode or "individual"
        if kind == "oop" and source and mode in {None, "individual_limit_met"}:
            _reconcile_individual_oop(terms, individual, scoped.get("individual", []), entries)
        if source and all("30" in (row.get("serviceTypeCodes") or []) and not _procedure(row)
                for level_rows in scoped.values() for row in level_rows if row["evidence_path"] in source.split("+")):
            terms[f"{kind}_pool"] = f"medical:{tier}:{mode or 'individual'}"
        terms["review_reasons"] = [reason for reason in terms["review_reasons"] if reason != missing]
        if remaining is None:
            terms["review_reasons"].append(f"Confirm the remaining {mode} {name} for this service.")
        elif kind == "deductible" and remaining == 0:
            terms["deductible_applicability"] = "ALREADY_MET"
    terms["requires_review"] = bool(terms["review_reasons"])




def exact_office_medical_limit(scoped: list[dict], entries: list[dict], payload: dict,
                                   code: str, category: str, pos: str | None) -> bool:
    """A named plan may report a general or applicable office medical ceiling."""
    if (pos != "11" or category not in {"98", "BY"} or not scoped
            or code not in {str(value) for value in (*range(99202, 99206), *range(99212, 99216))}):
        return False
    plans = {row.get("plan_index") for row in scoped}
    if len(plans) != 1 or None in plans:
        return False
    # The annual and remaining rows are from the very same selected office
    # category, plan, actual tier and setting. They do not stand in for a
    # missing plan-wide annual value or a different family's accumulator.
    general = all(set(row.get("serviceTypeCodes") or []) == {"30"} for row in scoped)
    scope = "30" if general else category
    if any(row.get("code") != "G" or set(row.get("serviceTypeCodes") or []) != {scope}
            or _procedure(row) or _network_indicator(row) not in IN_NETWORK
            or row.get("diagnosis") or row.get("quantity")
            or row.get("placesOfService") and {str(place.get("code")) for place in row["placesOfService"] if isinstance(place, dict)} != {pos}
            for row in scoped):
        return False
    for row in scoped:
        labels = [label.strip() for note in _benefit_notes([row.get("messages"), row.get("additionalInformation")])
                  for label in note.split(";") if label.strip()]
        if general:
            if any(not re.fullmatch(r"(?:embedded individual|aggregate family|non[- ]?embedded family) out[- ]of[- ]pocket(?: (?:limit|maximum))?", label, re.I) for label in labels):
                return False
            continue
        office = [label for label in labels if re.fullmatch(
            r"(?:OFFICE VISIT|PHYSICIAN OFFICE VISIT|SPECIALIST(?: OFFICE VISIT)?|PHY VISIT - SPECIALIST)"
            r"(?:\s*-\s*PROFESSIONAL)?", label, re.I)]
        # A shared office/diagnostic professional limit includes the office
        # when both categories are explicitly named. A diagnostic-only limit
        # cannot cap an office service even if the STC is 98.
        other = [label for label in labels if label not in office]
        if other and not (office and all(re.fullmatch(
                r"DIAGNOSTIC MEDICAL PROCEDURE\s*-\s*PROFESSIONAL", label, re.I) for label in other)):
            return False
    active_medical = {row.get("plan_index") for row in entries
            if "30" in (row.get("serviceTypeCodes") or []) and row.get("code") in {"1", "status"}
            and (row["code"] == "1" or str(row.get("status") or "").upper() in {"ACTIVE_COVERAGE", "ACTIVE"})
            and oop_plan_association(row, payload) == "medical"}
    return active_medical == plans

def apply_calculation_rules(terms: dict, rules: dict, issues: list[str]) -> None:
    sequence = terms.get("cost_share_sequence")
    if terms.get("cost_share_sequence_conflict") or sequence and rules.get("cost_share_sequence") not in {None, sequence}:
        issues.append("Confirm the conflicting order of deductible and copay.")
    elif sequence:
        rules["cost_share_sequence"] = sequence
    if terms.get("cumulative_cost_share") and rules.get("cost_share") == "payer_returned":
        rules["cost_share"] = "cumulative"
    if (terms.get("deductible_applies") is False or terms.get("deductible_remaining_cents") == 0
            and terms.get("deductible_balance_scope") not in {"conflict", "family_rule_unverified"}):
        if terms.get("copay_cents") in {None, 0} and terms.get("coinsurance_percent") in {"0", "0.0", "0.00"}:
            missing = "Confirm the remaining individual out-of-pocket maximum."
            issues[:] = [issue for issue in issues if issue != missing]


def _reconcile_individual_oop(terms: dict, individual: dict, scoped: list[dict], entries: list[dict]) -> None:
    """Retain source conflicts but clear material flags when ranked rows agree."""
    from app.insurance.prebooking_271 import _scope, _compatible_dates
    from app.insurance.stedi_benefits.fields import _stedi_cents
    if individual.get("conflict") or not scoped:
        return
    by_id = {row["evidence_path"]: row for row in entries}
    for period in ("remaining", "annual"):
        amount = individual.get(f"{period}_cents")
        reference = individual.get("source_id" if period == "remaining" else "annual_source_id")
        conflict_key = f"oop_{period}_conflict_ids"
        conflicts = terms.get(conflict_key) or []
        chosen = by_id.get(reference)
        if type(amount) is not int or not chosen or not conflicts:
            continue
        # Reconcile equivalent rows, including a linked general 271 that
        # repeats the same amount with an omitted date field. Distinct scopes
        # or genuinely different values remain a payer dependency.
        equivalent = all((row := by_id.get(key)) and _scope(row) == _scope(chosen)
                         and _compatible_dates(row, chosen) and _stedi_cents(row.get("benefitAmount")) == amount
                         for key in conflicts)
        # A separate combined-tier ceiling may legitimately exceed the
        # in-network ceiling. Both snapshots must reconcile, and the shared
        # remaining amount must not be more restrictive for the visit.
        distinct_tier = False
        if not equivalent and period == "annual" and terms.get("network_status") == "in_network":
            shared = [row for row in entries if row.get("code") == "G"
                      and _network_indicator(row) in SHARED and _scope(row)[:2] == _scope(chosen)[:2]
                      and row.get("plan_index") == chosen.get("plan_index")
                      and _scope(row)[4:7] == _scope(chosen)[4:7] and _compatible_dates(row, chosen)
                      and (_scope(row)[7] == _scope(chosen)[7] or not _scope(chosen)[7]
                           and _scope(row)[7] == ("combined",))]
            combined = balance(shared)
            distinct_tier = (not combined["conflict"] and type(combined["annual_cents"]) is int
                             and combined["annual_cents"] >= amount
                             and type(combined["remaining_cents"]) is int
                             and type(individual.get("remaining_cents")) is int
                             and combined["remaining_cents"] >= individual["remaining_cents"]
                             and all((row := by_id.get(key)) and (_scope(row) == _scope(chosen)
                                     and _stedi_cents(row.get("benefitAmount")) == amount or row in shared)
                                     for key in conflicts))
        if not (equivalent or distinct_tier):
            continue
        terms[f"reconciled_{conflict_key}"] = list(conflicts)
        terms[conflict_key] = []
        if period == "annual":
            terms["oop_annual_cents"], terms["oop_annual_id"] = amount, reference
        prefix = "The payer returned conflicting remaining individual out-of-pocket" if period == "remaining" else "The payer returned a conflicting annual individual out-of-pocket"
        terms["review_reasons"] = [reason for reason in terms["review_reasons"] if not reason.startswith(prefix)]
