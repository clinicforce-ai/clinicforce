"""Keep current, bound evidence available across prospective service inquiries."""
from __future__ import annotations

import hashlib
import json

from app.insurance.stedi_benefits.fields import _stedi_entries, _procedure
from app.insurance.stedi_benefits.linked import same_member_and_medical_plan
from app.insurance.prebooking_271 import _scope, _atomic_rows, _compatible_dates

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


def inquiry_categories(line: dict) -> set[str]:
    """Use the existing clinical catalogue's authorized eligibility STCs."""
    from app.insurance import cpt_rules
    service = cpt_rules.service_definition(line["code"])
    return {category for category in (service.get("service_type"), *(service.get("eligibility_service_types") or ()))
            if category and category != "30"}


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


def with_general_accumulators(primary: dict, selected: dict) -> dict:
    if primary is selected or not same_member_and_medical_plan(primary, selected):
        return selected
    existing = _stedi_entries(selected)
    linked = list(selected.get("_prebooking_linked_rows") or [])
    for row in _stedi_entries(primary):
        if (row.get("code") not in {"C", "G"} or _procedure(row)
                or "30" not in (row.get("serviceTypeCodes") or [])):
            continue
        # Preserve a general balance even if the targeted response has only
        # a service-level balance. Do not duplicate identical general rows.
        if any(_scope(row) == _scope(other) and row.get("benefitAmount") == other.get("benefitAmount")
               and _compatible_dates(row, other) for other in existing):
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
    if not pos_rows:
        return None
    terms = commercial.normalize_stedi_271(fresh, visit_estimate.service_type(code, {}) or "30",
        False, service_date=day, procedure_code=code, place_of_service=pos, provider_npi=npi)
    if (terms.get("active") is not True or (terms.get("service_date_matches") is not True and
                (terms.get("service_date_matches") is False or day != prebooking_bootstrap.today()))
            or any(terms.get(key) for key in ("coverage_status_conflict", "coverage_dates_invalid", "source_errors"))):
        return None
    category = visit_estimate.service_type(code, {})
    if category:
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
    categories = sorted({category for line in lines for category in inquiry_categories(line)})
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
