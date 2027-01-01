"""Keep current, bound evidence available across prospective service inquiries."""
from __future__ import annotations

import hashlib
import json
import re

from app.insurance.stedi_benefits.fields import _stedi_entries, _procedure, _benefit_notes
from app.insurance.stedi_benefits.linked import same_member_and_medical_plan
from app.insurance.prebooking_271 import _scope, _atomic_rows, _compatible_dates

ESTIMATION_REFERENCE_BASES = {"bcbstx_rate_fallback", "bcbstx_published_reference", "prior_contract_reference", "medicare_fee_benchmark",
                              "clinic_cash_schedule_reference", "tic_published_reference", "historical_adjudicated_reference"}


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


def inquiry_categories(line: dict, pos: str | None = None) -> set[str]:
    """Use the existing clinical catalogue's authorized eligibility STCs."""
    from app.insurance import cpt_rules
    service = cpt_rules.service_definition(line["code"])
    categories = {category for category in (service.get("service_type"), *(service.get("eligibility_service_types") or ()))
                  if category and category != "30"}
    if service["family"] in {"nerve_conduction", "needle_emg", "standalone_emg"}:
        categories.add("98")  # Stedi maps neurological procedures 95700–96020 to STC 98.
    if pos in {"02", "10"} and service["group"] == "visit":
        categories.add("9")
    return categories


def remote_benefit_row(row: dict, pos: str) -> bool:
    positions = {str(value.get("code")) for value in row.get("placesOfService") or [] if isinstance(value, dict)}
    explicit_remote = any(re.search(r"\b(?:virtual visits?|telemedicine|telehealth|e-?visit)\b", note, re.I)
                          for note in _benefit_notes([row.get("messages"), row.get("additionalInformation")]))
    return (pos in {"02", "10"} and (not positions or pos in positions)
            and (explicit_remote or bool(_procedure(row) and pos in positions)))


def remote_payload(payload: dict, procedure_payload: dict | None, code: str, pos: str | None) -> dict | None:
    """Select a returned remote category with explicit financial scope."""
    if pos not in {"02", "10"} or not code.startswith("992"):
        return None
    if procedure_payload and any(_procedure(row) == code and row.get("code") in {"A", "B"}
                                 and remote_benefit_row(row, pos) for row in _stedi_entries(procedure_payload)):
        return None
    services = payload.get("_service_payloads") or {}
    for candidate in (services.get("9"), procedure_payload, payload, *services.values()):
        if candidate and (candidate is payload or same_member_and_medical_plan(payload, candidate)) and any(
                row.get("code") in {"A", "B"} and "9" in (row.get("serviceTypeCodes") or [])
                and remote_benefit_row(row, pos) for row in _stedi_entries(candidate)):
            return candidate
    return None


def returned_remote_category(result: dict | None) -> set[str]:
    """Avoid asking again for remote cost shares already present in bound replies."""
    rows = ((result or {}).get("_pricing_scope") or {}).get("priced_rows") or {}
    remote = [row.get("benefits") or {} for row in rows.values() if str(row.get("code") or "").startswith("992")]
    if remote and all(terms.get("resolved_service_type") == "9" and terms.get("copay_cents") is not None
                      and terms.get("coinsurance_percent") is not None and not terms.get("source_errors")
                      and not any("conditional" in reason.lower() or "copay or coinsurance" in reason.lower()
                                  for reason in terms.get("review_reasons") or []) for terms in remote):
        return {"9"}
    return set()


def reuse_office_category(response: dict, payload: dict, details: dict, payer: dict, provider: dict,
                          day: str, lines: list[dict], context: dict | None) -> None:
    """A verified retained office response already answered the scoped inquiry."""
    from app.insurance import prebooking, prebooking_payer_selection

    plan = response.get("retained_request_scope") or {}
    if (not plan.get("office_only") or plan != prebooking_payer_selection.office_visit_scope(
            lines, context, provisional=False) or not bound_service_reply(payload, payload, details, payer, provider["npi"])):
        return
    if prebooking.confirmed_service_category(payload, "98", day, lines, provider, context, explicit_date=True):
        payload.setdefault("_service_payloads", {})["98"] = {key: value for key, value in payload.items()
                                                               if key != "_service_payloads"}


def diagnostic_payload(primary: dict, current: dict, code: str) -> dict | None:
    """Use neurological STC 98 only for explicit diagnostic procedure benefits."""
    from app.insurance import cpt_rules
    if cpt_rules.service_definition(code)["family"] not in {"nerve_conduction", "needle_emg", "standalone_emg"}:
        return None
    def diagnostic(row):
        return any(re.search(r"\b(?:nerve conduction|electrodiagnostic|diagnostic medical procedure|EMG|NCS)\b", note, re.I)
                   for note in _benefit_notes([row.get("messages"), row.get("additionalInformation")]))
    financial = [row for row in _stedi_entries(current) if row.get("code") in {"A", "B"}]
    if any(_procedure(row) == code or diagnostic(row) or "73" in (row.get("serviceTypeCodes") or [])
           and not _benefit_notes([row.get("messages"), row.get("additionalInformation")]) for row in financial):
        return None
    candidate = (primary.get("_service_payloads") or {}).get("98")
    if candidate and same_member_and_medical_plan(primary, candidate) and any(
            row.get("code") in {"A", "B"} and "98" in (row.get("serviceTypeCodes") or [])
            and diagnostic(row) for row in _stedi_entries(candidate)):
        return candidate
    return None


def merge_category_evidence(existing: dict | None, fresh: dict, category: str, *, recover_cost_sharing: bool = True) -> dict:
    """Retain genuinely new rows from a verified same-plan service response.

    Callers validate member, payer, provider, date, and applicable service scope.
    Equal scoped values are duplicates; differing values remain available to the
    deterministic selector as conflicting evidence.
    """
    if not existing:
        return fresh
    if not same_member_and_medical_plan(existing, fresh):
        return existing
    def key(row):
        return (_scope(row), row.get("benefitAmount"), row.get("benefitPercent", row.get("percent")),
                json.dumps(row.get("dates") or {}, sort_keys=True), row.get("status"),
                json.dumps(row.get("quantity"), sort_keys=True), row.get("authOrCertIndicator"))
    present = {key(row) for row in _stedi_entries(existing)}
    linked = list(existing.get("_prebooking_linked_rows") or [])
    receipt_scope = signature(fresh)[:16]
    for row in _stedi_entries(fresh):
        if _procedure(row) or category not in (row.get("serviceTypeCodes") or []):
            continue
        if row.get("code") in {"A", "B"} and not recover_cost_sharing and not any(
                _scope(row) == _scope(prior) for prior in _stedi_entries(existing)):
            continue
        if key(row) not in present:
            linked.append({**row, "evidence_path": f"inquiry:{receipt_scope}:{row['evidence_path']}"})
            present.add(key(row))
    return {**existing, "_prebooking_linked_rows": linked}


def with_general_accumulators(primary: dict, selected: dict, day: str | None = None) -> dict:
    """Carry general limits across independently bound service and procedure receipts."""
    from app.insurance import commercial, prebooking_271, prebooking_recovery

    if not same_member_and_medical_plan(primary, selected):
        return selected
    receipts = [primary]
    if day:
        receipts.extend((primary.get("_service_payloads") or {}).values())
        receipts.extend((primary.get("_procedure_payloads") or {}).values())
    existing = _stedi_entries(selected)
    linked = list(selected.get("_prebooking_linked_rows") or [])
    for receipt in receipts:
        if receipt is selected or not same_member_and_medical_plan(selected, receipt):
            continue
        if day:
            if (not (receipt.get("provider") or {}).get("npi")
                    or (receipt.get("provider") or {}).get("npi") != (selected.get("provider") or {}).get("npi")
                    or receipt.get("_prebooking_raw_conflicts") or prebooking_recovery.warning_actions(receipt)
                    or prebooking_271.rejection_rows(receipt)):
                continue
            terms = commercial.normalize_stedi_271(receipt, "30", False, service_date=day)
            if (terms.get("active") is not True or terms.get("service_date_matches") is False
                    or any(terms.get(k) for k in ("coverage_dates_invalid", "coverage_status_conflict",
                                                   "source_errors", "historical_only", "has_secondary"))):
                continue
        prefix = "primary" if receipt is primary else "inquiry:" + signature(receipt)[:16]
        for row in _stedi_entries(receipt):
            if (row.get("code") not in {"C", "G"} or _procedure(row)
                    or "30" not in (row.get("serviceTypeCodes") or [])):
                continue
            if any(_scope(row) == _scope(other) and row.get("benefitAmount") == other.get("benefitAmount")
                   and _compatible_dates(row, other) for other in existing):
                continue
            bound = {**row, "evidence_path": f"{prefix}:{row['evidence_path']}"}
            linked.append(bound)
            existing.append(bound)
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


def nonbinding_oop_conflict(terms: dict, maximum_charge: int) -> tuple[int | None, list[str]]:
    proof = terms.get("oop_nonbinding_floor") or {}
    floor = proof.get("cents")
    if (terms.get("network_status") not in {"in_network", "out_of_network"} or terms.get("oop_balance_scope") != "conflict"
            or terms.get("separate_copay_limit") or type(floor) is not int
            or not proof.get("evidence_ids") or floor < maximum_charge):
        return None, []
    issues = [reason for reason in terms.get("review_reasons") or []
              if reason.startswith(("The payer returned conflicting remaining individual out-of-pocket",
                                    "The payer returned a conflicting annual individual out-of-pocket"))
              or reason in {"Conflicting applicable out of pocket accumulator evidence.",
                            "Confirm the remaining individual out-of-pocket maximum."}]
    if proof.get("nonbinding_limit_ids"):
        issues.append("Review the payer's benefit limits before estimating patient cost.")
    return floor, issues


def office_collection_benefits(benefits: dict, terms: dict) -> dict:
    """Keep an independent office balance valid despite an unrelated annual disclosure."""
    from app.insurance.benefit_review import annual_oop_conflict_with_known_remaining

    if (terms.get("active") is not True or terms.get("service_date_matches") is False
            or terms.get("network_status") != benefits.get("network_status") or terms.get("source_errors")
            or benefits.get("oop_remaining_conflict_ids") or terms.get("oop_remaining_conflict_ids")
            or terms.get("oop_balance_scope") in {"conflict", "family_rule_unverified", "family_fallback"}):
        return benefits
    reasons = benefits.get("review_reasons") or []
    return {**benefits, "review_reasons": [reason for reason in reasons
                        if not annual_oop_conflict_with_known_remaining(reason, terms)]}


def separate_copay_bound(terms: dict, encounter_upper: int) -> int | None:
    """Resolve a pure copay using the payer's separate copay accumulator.

    Keep the general cost-sharing balance unchanged. If distinct household
    limits could govern, both must permit the complete prospective charge.
    """
    individual = terms.get("copay_remaining_cents")
    family = terms.get("copay_family_remaining_cents")
    if (terms.get("network_status") not in {"in_network", "out_of_network"} or not terms.get("separate_copay_limit")
            or terms.get("deductible_applies") is not False or str(terms.get("coinsurance_percent")) not in {"0", "0.0", "0.00"}
            or type(terms.get("copay_cents")) is not int or type(individual) is not int or not terms.get("copay_limit_ids")):
        return None
    household = (((terms.get("accumulator_evidence") or {}).get("oop") or {}).get(terms.get("network_status")) or {}).get("family")
    if not household and not terms.get("copay_family_limit_ids"):
        return individual
    if type(family) is not int:
        return None
    if individual == family or min(individual, family) >= encounter_upper:
        return min(individual, family)
    return None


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
    # A pure one-line copay can never exceed its own amount, even when
    # the allowance is much larger. Retain the encounter bound for bundles.
    copay_upper = min(upper, terms["copay_cents"] * selected[0]["units"]) if len(selected) == 1 and type(terms.get("copay_cents")) is int else upper
    copay_cap = separate_copay_bound(terms, copay_upper)
    if copay_cap is not None and (len(selected) == 1 or copay_cap >= upper):
        return {"oop_remaining_cents": copay_cap, "separate_copay_limit": False}, [
            "Confirm the remaining individual out-of-pocket maximum.",
            "Confirm whether the family or individual out of pocket controls this service.",
            "Confirm which family out of pocket rule applies to this service."]
    for kind, name in (("oop", "out of pocket"), ("deductible", "deductible")):
        if kind == "deductible" and (terms.get("deductible_applies") is not True or terms.get("cost_share_sequence") != "deductible_first"):
            continue
        bound = nonbinding_family_bound(terms, kind, upper)
        if bound is not None:
            values[f"{kind}_remaining_cents"] = bound
            issues.append(f"Confirm whether the family or individual {name} controls this service.")
    from app.insurance import prebooking_category_limits
    if category := prebooking_category_limits.nonbinding_floor(terms, upper):
        values["oop_remaining_cents"] = category[0]
        issues.append("Confirm the remaining individual out-of-pocket maximum.")
    floor, ignored = nonbinding_oop_conflict(terms, upper)
    if floor is not None:
        values["oop_remaining_cents"] = floor
        issues.extend(ignored)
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
                         and line.get('allowed_basis') in ESTIMATION_REFERENCE_BASES | {'clinic_contract', 'payer_fee_schedule', 'aetna_fee_schedule'})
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
    from app.insurance import prebooking_copay
    """Give Bedrock the actual selected terms and rejected line reasons."""
    facts = []
    priced = list(((result or {}).get("_pricing_scope") or {}).get("priced_rows", {}).values())
    for index, line in enumerate((result or {}).get("lines") or []):
        matched = priced[index] if index < len(priced) and all(priced[index].get(key) == line.get(key) for key in ("code", "units")) else {}
        terms = matched.get("benefits") or line.get("benefits") or {}
        facts.append({"copay_scope": prebooking_copay.scope(terms, line.get("code")) if line.get("code") else None,
                      "line_id": matched.get("id"), "code": line.get("code"), "units": line.get("units"),
                      "allowed_cents": line.get("allowed_cents"), "patient_cents": line.get("patient_cents"),
                      "rate_basis": line.get("rate_basis"), "issues": line.get("issues") or [],
                      "arrival_cost_share_range": matched.get("arrival_cost_share_range"),
                      "arrival_percentage_floor": matched.get("arrival_percentage_floor"),
                      "arrival_office_scope_floor": matched.get("arrival_office_scope_floor"),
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
    if tool in {"review_home_plan_benefits", "research_plan_documents", "find_public_documents", "read_public_document", "read_payer_knowledge"}:
        return "checking_payer_rules"
    if tool in {"check_payer_coordination", "verify_secondary_benefits"}:
        return "checking_secondary_coverage"
    return "recovering_eligibility"


def bind_cpt(reply: dict, primary: dict, details: dict, payer: dict,
              npi: str, day: str, line: dict, pos: str) -> dict | None:
    from app.insurance import commercial, prebooking, prebooking_271, prebooking_recovery, prebooking_requirements, visit_estimate, prebooking_bootstrap

    fresh = prebooking_recovery.payload_of(reply)
    if (reply.get("outcome") != "complete"
            or not prebooking_requirements.same_payer(fresh, payer)
            or (fresh.get("provider") or {}).get("npi") != npi
            or not prebooking.matches_identity(fresh, details)
            or not same_member_and_medical_plan(primary, fresh)
            or prebooking_recovery.warning_actions(fresh)
            or prebooking.evaluate(fresh, details, day)["status"] != "active_today"):
        return None
    fresh = prebooking_271.recover(fresh, details, npi) or fresh
    code = line["code"]
    if line.get("modifiers"):
        return None  # The Stedi JSON procedure inquiry does not accept modifiers.
    pos_rows = [row for row in _stedi_entries(fresh)
                if _procedure(row) == code and row.get("code") in {"1", "status", "A", "B", "C", "D", "G", "I"}
                and (not row.get("placesOfService") or any(
                    place.get("code") == pos for place in row["placesOfService"] if isinstance(place, dict)))]
    from app.insurance import stedi_cpt_authorization
    authorization = stedi_cpt_authorization.authorization_only(fresh, code, pos, day)
    from app.insurance.stedi_benefits.diagnostic_scope import diagnostic_row
    named = [row for row in _stedi_entries(fresh) if diagnostic_row(row, code)
             and row.get("code") in {"A", "B", "C", "F", "I"}
             and any(place.get("code") == pos for place in row.get("placesOfService") or [] if isinstance(place, dict))]
    if not pos_rows and not authorization and not named:
        return None
    terms = commercial.normalize_stedi_271(fresh, visit_estimate.service_type(code, {}) or "30",
        False, service_date=day, procedure_code=code, place_of_service=pos, provider_npi=npi,
        visit_context={"prebooking": True, "diagnoses": (details.get("verified_diagnoses_by_code") or {}).get(code, details.get("verified_diagnoses") or [])})
    if (terms.get("active") is not True or (terms.get("service_date_matches") is not True and
                (terms.get("service_date_matches") is False or day != prebooking_bootstrap.today()))
            or any(terms.get(key) for key in ("coverage_status_conflict", "coverage_dates_invalid", "source_errors"))):
        return None
    category = visit_estimate.service_type(code, {})
    if authorization:
        fresh = {**fresh, "_prebooking_cpt_authorization": authorization}
    if category and not named:
        scoped = (primary.get("_service_payloads") or {}).get(category) or primary
        # An exact CPT status response may omit all financial terms. Keep the
        # independently matched category's terms; a specific CPT financial row
        # replaces them only for the corresponding financial scope.
        fresh = merge_category_evidence(fresh, scoped, category,
            recover_cost_sharing=not any(row.get("code") in {"A", "B"} for row in pos_rows))
    return {**fresh, "_service_payloads": {"30": primary}}


def bound_service_reply(primary: dict, fresh: dict, details: dict, payer: dict, npi: str) -> bool:
    from app.insurance import prebooking, prebooking_requirements, prebooking_recovery
    return (prebooking.matches_identity(fresh, details) and same_member_and_medical_plan(primary, fresh)
            and prebooking_requirements.same_payer(fresh, payer) and (fresh.get("provider") or {}).get("npi") == npi
            and not prebooking_recovery.warning_actions(fresh))


async def recover_dated_scope(client, details: dict, payer: dict, provider: dict, payload: dict,
                              day: str, lines: list[dict], context: dict | None, ids: list[str]) -> dict | None:
    """Investigate a future-date general response that omitted usable visit dates."""
    from app.insurance import commercial, prebooking, prebooking_agent, prebooking_recovery, prebooking_runtime, stedi_payers
    if (stedi_payers.original_medicare_route(payer) or commercial.eligibility_errors(payload)
            or not bound_service_reply(payload, payload, details, payer, provider["npi"])):
        return None
    categories = sorted({category for line in lines for category in inquiry_categories(line, (context or {}).get("place_of_service"))})
    attempted: set[str] = set()
    execution = prebooking_runtime.current.get()

    def pending():
        return [category for category in categories if category not in attempted]

    async def check():
        selected = (execution.arguments.get("category") if execution else None) or pending()[0]
        attempted.add(selected)
        reply = await prebooking_recovery.check(client, details, payer, provider, day, ids, selected)
        fresh = prebooking_recovery.payload_of(reply)
        if prebooking_recovery.failure_kind(reply) == "uncertain_submission":
            attempted.update(categories)
        if (reply.get("outcome") == "complete" and bound_service_reply(payload, fresh, details, payer, provider["npi"])
                and prebooking.evaluate(fresh, details, day)["status"] == "active_today"
                and prebooking.confirmed_service_category(fresh, selected, day, lines, provider, context, explicit_date=True)):
            return {**reply, "payload": {**fresh, "_service_payloads": {selected: fresh}}}
        return None

    return await prebooking_agent.Recovery(max_actions=len(categories), stage="eligibility").run(
        lambda: {"targeted_category_inquiry": check} if pending() else {},
        lambda: {"cause": "visit_date", "tool_inputs": {"targeted_category_inquiry": {"category": pending()}}},
        revision=lambda _: ",".join(pending()))

def checkpoint_binding(practice_id: str, details: dict, context: dict | None, payer: dict, provider: dict,
                       day: str, lines: list[dict], primary: dict) -> dict:
    """Bind continuation to the exact request scope and original payer reply."""
    scope = [practice_id, [details.get(key) for key in ("member_id", "birth_date", "given_name", "family_name")],
             payer.get("stediId"), provider.get("npi"), context, day, lines]
    def digest(value):
        return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()
    # Linked reconstruction metadata can reference the same primary object.
    # Hash only the payer's original response fields, never the linked graph.
    receipt = {key: value for key, value in primary.items() if not key.startswith("_")}
    return {"request_scope_digest": digest(scope), "primary_digest": digest(receipt)}


def checkpoint_matches(saved: dict, binding: dict, primary: dict) -> bool:
    prior = saved.get("evidence")
    # A patient-bound receipt without a plan name can resume its own recovery.
    # A new request scope must never inherit completed tools from another one.
    return (isinstance(prior, dict)
            and saved.get("request_scope_digest", binding["request_scope_digest"]) == binding["request_scope_digest"]
            and (saved.get("primary_digest") == binding["primary_digest"] or same_member_and_medical_plan(primary, prior)))
