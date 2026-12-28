"""Map an unsaved visit estimate to the shared collection decision."""

from __future__ import annotations

from datetime import datetime, timezone
import re

from psycopg import Error as DatabaseError

from app.core import staff_store
from app.insurance import (collection_guidance, commercial_store, contract_requirements, encounter_summary,
                           identity, network_participation, prebooking_copay, prebooking_knowledge, visit_estimate)
from app.insurance.collection.requirements import _cleared_with_source
from app.insurance.prebooking_evidence import (ESTIMATION_REFERENCE_BASES, nonbinding_family_bound,
                                               nonbinding_oop_conflict, office_collection_benefits)
from app.insurance.stedi_benefits.fields import _stedi_entries, _dates_apply, _procedure
from app.insurance.stedi_benefits.status import dated_rows

PUBLIC_NONCOVERAGE_BLOCKER = "The official plan excludes routine out-of-network coverage for the selected service."
POTENTIAL_OOP_ZERO_BLOCKER = ("The payer reports a potentially controlling exhausted out-of-pocket limit. "
                              "Confirm which individual or family limit governs before collecting.")

UNRESOLVED_SERVICE_LIMIT_BLOCKER = ("The payer reports an unresolved benefit limit for the planned service. "
                                    "Confirm whether the service is covered and which remaining limit applies before collecting.")

def _terms(benefits: dict, code: str = "") -> dict:
    values = {key: benefits.get(key) for key in ("copay_cents", "coinsurance_percent",
              "deductible_annual_cents", "deductible_remaining_cents", "oop_annual_cents",
              "oop_remaining_cents", "copay_remaining_cents", "copay_family_remaining_cents", "separate_copay_limit",
              "deductible_applicability", "deductible_default_source", "authorization_signal",
              "referral_signal", "resolved_service_type", "accumulator_evidence", "oop_balance_scope", "deductible_balance_scope", "service_coverage_confirmed", "service_noncovered_public", "prospective_public_plan_rule")}
    values["copay_scope"] = prebooking_copay.scope(benefits, code) if code else None
    if benefits.get("oop_balance_scope") == "aggregate":
        values["oop_scope"] = "family"
    return values

def _unresolved_collection() -> dict:
    return {"amount_cents": None, "basis": "needs_review", "reason":
            "The amount to collect has not been calculated. Review the missing payer benefit, provider network or selected CPT price below.",
            "components": None}

def configured_policy(practice_id: str, payer_id: str) -> dict:
    if not payer_id:
        return {}
    connections = [row for row in commercial_store.list_connections(practice_id)
                   if row.get("stedi_payer_id") == payer_id]
    if len(connections) != 1:
        return {}
    policy = (connections[0].get("rules") or {}).get("collection_policy")
    if (isinstance(policy, dict) and policy.get("mode") in {
            "defer_to_claim", "collect_verified_copay", "collect_supported_advance"}
            and all(policy.get(key) for key in ("approved_by", "approved_at", "reference"))):
        return policy
    return {}

def _prospective_collection(practice_id: str, payer_id: str, benefits: dict, comparison: dict,
                            price: dict, lines: list[dict], network_evidence: dict | None,
                            ready: bool, *, payer_name: str = "", billing_protection: dict | None = None,
                            medicare_assignment: bool = False, review: dict | None = None, place_of_service: str | None = None, service_date: str = "") -> dict:
    missing = {"amount_cents": None, "basis": "needs_review", "reason":
               "ClinicForce did not calculate one patient share for these services or find an applicable fixed office copay in the insurer's reply.",
               "components": None}
    in_network = network_participation.verified_in_network(benefits)
    out_of_network = network_participation.verified_out_of_network(benefits)
    blue_cross_member_share = prebooking_knowledge.nmct_blue_cross_member_share(
        {"stediId": payer_id, "displayName": payer_name}, practice_id, "in_network" if in_network else None)
    office_copay_candidate = (network_participation.is_nmct_practice(practice_id)
        and benefits.get("active") is True and identity.patient_benefits_bound(comparison)
        and (in_network or out_of_network)
        and price.get("mode") == "services" and len(lines) == 1
        and len(price.get("lines") or []) == 1
        and price["lines"][0].get("id") == lines[0]["id"]
        and visit_estimate.clinical_group(lines[0]["code"]) == "visit")
    # Prospective daily copays require an independently established OOP cap.
    from app.insurance.collection.office_copay import diagnostic_copay_scope, diagnostic_day_copay_amount
    from app.insurance.benefit_review import selected_service_blocker
    diagnostic_rows = price.get("lines") or []
    diagnostic_amount = diagnostic_day_copay_amount(price, diagnostic_rows, {}, [], prospective=True)
    diagnostic_copay_candidate = (network_participation.is_nmct_practice(practice_id)
        and benefits.get("active") is True and identity.patient_benefits_bound(comparison)
        and in_network and not price.get("conditional") and not price.get("service_issues")
        and bool(lines) and [row.get("id") for row in diagnostic_rows] == [row["id"] for row in lines]
        and diagnostic_copay_scope(diagnostic_rows)
        and selected_service_blocker("in_network", comparison, diagnostic_rows) is None
        and all(not row.get("conditions") for row in diagnostic_rows)
        and bool(diagnostic_amount))
    from app.insurance.prebooking_invariants import invariant_single_service
    invariant = (invariant_single_service(price) if not ready and network_participation.is_nmct_practice(practice_id)
        and benefits.get("active") is True and identity.patient_benefits_bound(comparison)
        and (in_network or out_of_network) and len(lines) == 1 and len(diagnostic_rows) == 1
        and diagnostic_rows[0].get("id") == lines[0]["id"] else None)
    from app.insurance.prebooking_percentage_floor import percentage_reference_floor
    percentage_floor = (percentage_reference_floor(price) if not ready and in_network and benefits.get("active") is True
                        and identity.patient_benefits_bound(comparison) and [row.get("id") for row in diagnostic_rows] == [row["id"] for row in lines]
                        and selected_service_blocker("in_network", comparison, diagnostic_rows) is None else None)
    if not ready and not office_copay_candidate and not diagnostic_copay_candidate and not invariant and not percentage_floor:
        return missing
    if office_copay_candidate:
        row = price["lines"][0]
        terms = row.get("benefits") or {}
        benefits = office_collection_benefits(benefits, terms)
        copay = terms.get("copay_cents")
        if type(copay) is int and copay > 0 and (bound := nonbinding_family_bound(terms, "oop", copay)) is not None:
            # Either household cap permits the copay; use the bound only in this projection.
            row = {**row, "benefits": {**terms, "oop_remaining_cents": bound, "oop_balance_scope": "verified_nonbinding_visit_bound"},
                   "issues": [issue for issue in row.get("issues") or [] if issue not in {
                       "Confirm whether the family or individual out of pocket controls this service.",
                       "Confirm whether the family or individual out-of-pocket maximum controls this service.",
                       "Confirm whether the family or individual out-of-pocket limit controls this service."}]}
            price = {**price, "lines": [row]}
        if type(copay) is int and copay > 0:
            floor, immaterial = nonbinding_oop_conflict(terms, copay)
            if floor is not None:
                row = {**row, "benefits": {**terms, "oop_remaining_cents": floor,
                           "review_reasons": [reason for reason in terms.get("review_reasons") or [] if reason not in immaterial]},
                       "issues": [issue for issue in row.get("issues") or [] if issue not in immaterial]}
                price = {**price, "lines": [row]}
    priced_rows = price.get("lines") or []
    if priced_rows and all(type((row.get("calculation") or {}).get("separate_copay_calculation_balance")) is int
                           for row in priced_rows):
        benefits = {**benefits, "oop_remaining_cents": None, "separate_copay_limit": True}
        projected = []
        for row in priced_rows:
            terms = row.get("benefits") or {}
            irrelevant = {"Confirm the remaining individual out-of-pocket maximum.",
                          "Confirm whether the family or individual out of pocket controls this service.",
                          "Confirm which family out of pocket rule applies to this service."}
            projected.append({**row, "benefits": {**terms,
                "review_reasons": [reason for reason in terms.get("review_reasons") or [] if reason not in irrelevant]}})
        price = {**price, "lines": projected}
    try:
        policy = configured_policy(practice_id, payer_id)
    except (DatabaseError, RuntimeError):
        return {**missing, "reason": "The approved clinic collection policy could not be read."}
    office_copay_candidate = office_copay_candidate and (
        in_network or policy.get("allow_supported_oon_advance") is True)
    if percentage_floor:
        payment = (review or {}).get("payments") or {}
        paid = payment.get("amount_cents") if payment.get("reference") else 0
        if type(paid) is int and paid >= 0:
            missing["_evidence_advance"] = {"amount_cents": max(0, percentage_floor["amount_cents"] - paid),
                "method": "percentage_reference_floor", "evidence_ids": percentage_floor["benefit_evidence_ids"]}
    if diagnostic_copay_candidate and not policy:
        # Preserve the sourced cap for the later clinic-wide deposit safeguards.
        payment = (review or {}).get("payments") or {}
        paid = payment.get("amount_cents") if payment.get("reference") else 0
        if type(paid) is int and paid >= 0:
            missing["_evidence_advance"] = {"amount_cents": diagnostic_amount,
                "method": "diagnostic_day_copay", "evidence_ids": [(diagnostic_rows[0].get("benefits") or {}).get("copay_id")]}
    diagnostic_copay_candidate = diagnostic_copay_candidate and policy.get("mode") in {
        "collect_verified_copay", "collect_supported_advance"}
    invariant = invariant if invariant and (in_network or policy.get("allow_supported_oon_advance") is True) else None
    if not ready and not office_copay_candidate and not diagnostic_copay_candidate and not invariant:
        return missing
    evidence = {"prebooking": True, "benefits": benefits, "identity": comparison, "price_range": price, "payer": payer_name,
                "codes": lines, "selected_ids": [row["id"] for row in lines],
                "network_evidence": network_evidence, "payment_mode": "insurance", "place_of_service": place_of_service,
                "billing_protection": billing_protection or {},
                "prebooking_medicare_assignment": medicare_assignment,
                "service_selection_status": "confirmed",
                "plan_details": {"stedi": benefits.get("plan_details") or {}},
                "nmct_fixed_office_copay_advance_enabled": office_copay_candidate and in_network,
                "collection_policy": policy, "service_date": service_date}
    try:
        guidance = collection_guidance.build(evidence, review)
        summary = encounter_summary.build({**evidence, "collection_guidance": guidance}, review)
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        return {**missing, "reason": "The clinic collection formula could not be completed; review the payer check and clinic policy."}
    if office_copay_candidate and in_network and not summary.get("integrity_error"):
        if advance := prebooking_copay.office_advance(evidence, review):
            return advance
    independent_copay = guidance.get("basis") == "office_copay" and office_copay_candidate
    independent_diagnostic = guidance.get("basis") == "diagnostic_day_copay" and diagnostic_copay_candidate
    if invariant and (summary.get("collect_today_cents") is None or guidance.get("basis") == "claim_after_service"):
        # Project the invariant total while preserving the incomplete price and unspecified components.
        share = invariant["amount_cents"]
        row = price["lines"][0]
        projected_price = {**price, "complete": True, "patient_min_cents": share, "patient_max_cents": share,
                           "lines": [{**row, "calculation": {"patient_cents": share,
                                                     "plan_cents": row["allowed_cents"] - share}}]}
        projected = {**evidence, "price_range": projected_price}
        try:
            verified = collection_guidance.build(projected, review)
            summary_verified = encounter_summary.build({**projected, "collection_guidance": verified}, review)
        except (ValueError, TypeError, KeyError, AttributeError, IndexError):
            summary_verified, verified = {}, {}
        paid = summary_verified.get("payments_verified_cents") or 0
        if (not summary_verified.get("integrity_error") and type(paid) is int and paid >= 0
                and verified.get("basis") in {"patient_obligations", "anticipated_services", "office_copay", "out_of_pocket_limit"}
                and type(summary_verified.get("collect_today_cents")) is int
                and summary_verified["collect_today_cents"] == max(0, share - paid)):
            if (blue_cross_member_share and share > paid and row.get("allowed_basis") in ESTIMATION_REFERENCE_BASES
                    and verified.get("basis") != "office_copay"):
                return {**missing, "_contract_gap": "clinic_rate",
                        "reason": "Verify the contracted allowance before collecting the estimated member share under the clinic’s signed Blue Cross agreement."}
            return {"amount_cents": summary_verified["collect_today_cents"], "basis": "invariant_service_share",
                    "reason": "All evidence-supported financial interpretations produce the same visit share. The applicable clinic collection policy permits this amount after verified prior payments.",
                    "components": None, "_invariant_share_cents": share}
    if out_of_network and not ready and not independent_copay:
        return missing
    covered_share = price.get("patient_min_cents")
    collected = summary.get("collect_today_cents")
    oon_advance = (ready and network_participation.verified_out_of_network(benefits)
                   and guidance.get("basis") == "anticipated_services" and policy.get("allow_supported_oon_advance") is True
                   and type(covered_share) is int and covered_share == price.get("patient_max_cents")
                   and type(collected) is int and collected == max(0, covered_share - (summary.get("payments_verified_cents") or 0)))
    amount = (collected if not summary.get("integrity_error")
              and (summary.get("complete") or independent_copay or independent_diagnostic or oon_advance) else None)
    proof = (price["lines"][0].get("arrival_office_scope_floor") if office_copay_candidate
             and in_network and not price.get("conditional") and not price.get("service_issues") else None)
    if (amount is None and proof and not summary.get("integrity_error")
            and policy.get("mode") != "defer_to_claim"
            and (policy.get("mode") in {"collect_supported_advance", "collect_verified_copay"}
                 or benefits.get("network_source") == "clinic_library_contract")
            and not (billing_protection or {}).get("status") == "qmb"
            and not any(benefits.get(key) for key in ("has_secondary", "reported_secondary_payer",
                "resolved_secondary", "source_errors", "coverage_status_conflict", "coverage_dates_invalid"))
            and benefits.get("qmb_status") != "protected"):
        floor, ceiling = proof["minimum_cents"], proof["maximum_cents"]
        paid = summary.get("payments_verified_cents") or 0
        if type(paid) is int and paid >= 0:
            if floor == ceiling == 0:
                return {"amount_cents": 0, "basis": "invariant_service_share", "components": None,
                        "_invariant_share_cents": 0,
                        "reason": "Every applicable office benefit reports zero copay, deductible and coinsurance."}
            if floor > 0:
                office_terms = price["lines"][0].get("benefits") or {}
                return {"amount_cents": floor if type(office_terms.get("oop_remaining_cents")) is int and office_terms["oop_remaining_cents"] > 0 else max(0, floor - paid), "basis": "office_copay", "components": None,
                        "reason": "The smallest independently supported office copay is collected once. "
                                  "Reconcile any difference between the reported office and specialty terms after claim processing."}
    components = summary.get("components") or {}
    complete_components = ((summary.get("complete") or oon_advance) and len(components) == 5
                           and all(type(value) is int for value in components.values()))
    basis = guidance.get("basis") or "needs_review"
    reason = guidance.get("reason") or missing["reason"]
    office_terms = (price["lines"][0].get("benefits") or {}) if office_copay_candidate else {}
    if (type(amount) is int and amount > 0 and basis == "office_copay" and in_network
            and not ready and policy.get("mode") == "collect_supported_advance"
            and office_terms.get("oop_remaining_cents") is None and not office_terms.get("separate_copay_limit")
            and not office_terms.get("oop_remaining_conflict_ids") and not office_terms.get("oop_annual_conflict_ids")):
        if blue_cross_member_share:
            return {**missing, "_contract_gap": "out_of_pocket",
                    "reason": "Verify the applicable out-of-pocket balance before collecting the reported office copay."}
        basis = "refundable_reference_advance"
        reason = ("Collect the reported fixed office copay as a refundable advance under the approved clinic policy. "
                  "The applicable out-of-pocket balance is unverified. Apply the advance to the processed claim and refund any excess.")
        complete_components = False
    elif type(amount) is int and amount > 0 and basis == "diagnostic_day_copay" and not blue_cross_member_share:
        if any(row.get("allowed_basis") in ESTIMATION_REFERENCE_BASES for row in diagnostic_rows):
            basis = "refundable_reference_advance"
            reason = ("Collect one payer-reported diagnostic copay as a refundable advance. The clinic approved pricing "
                      "reference applies to the planned services. Reconcile the processed claim and refund any excess.")
            complete_components = False
    elif (type(amount) is int and amount > 0 and basis in {"patient_obligations", "anticipated_services"}
            and any(row.get("allowed_basis") in ESTIMATION_REFERENCE_BASES for row in price.get("lines") or [])
            and (components.get("deductible_cents") != 0 or components.get("coinsurance_cents") != 0
                 or any(row.get("allowed_basis") == "prior_contract_reference" for row in price.get("lines") or []))):
        if blue_cross_member_share:
            return {**missing, "_contract_gap": "clinic_rate",
                    "reason": "Verify the contracted allowance before collecting the estimated member share under the clinic’s signed Blue Cross agreement."}
        basis = "refundable_reference_advance"
        reason = "Collect the calculated share as a refundable advance. An approved fee reference was used. Reconcile the advance after claim processing."
    return {**(missing if amount is None else {}), "amount_cents": amount, "basis": basis, "reason": reason,
            "components": components if complete_components else None}

def operational_blocker(benefits: dict, price: dict, collection: dict | None = None) -> str | None:
    if (benefits.get("has_secondary") or benefits.get("reported_secondary_payer")) and not (collection or {}).get("_commercial_copay"):
        return "The payer reports another policy that can affect the patient balance."
    if any(benefits.get(key) for key in ("source_errors", "coverage_dates_invalid", "coverage_status_conflict")):
        return "The payer’s coverage evidence for this visit is incomplete or conflicting."
    scoped_terms = [row.get("benefits") or benefits for row in price.get("lines") or []] or [benefits]
    if any(terms.get("service_noncoverage_conflict") for terms in scoped_terms):
        return "Applicable payer coverage or authorization conflicts with the published service exclusion. Reconcile the evidence before collecting."
    if any(terms.get("service_noncovered_public") for terms in scoped_terms):
        return PUBLIC_NONCOVERAGE_BLOCKER
    from app.insurance.prebooking_evidence import nonbinding_oop_conflict
    rows = price.get("lines") or []
    amount = (collection or {}).get("amount_cents")
    for index, terms in enumerate(scoped_terms):
        if terms.get("separate_copay_limit"):
            continue
        line_share = ((rows[index].get("calculation") or {}).get("patient_cents") if rows else None)
        if (type(amount) is int and amount > 0 and terms.get("oop_remaining_cents") == 0
                and (len(scoped_terms) == 1 or type(line_share) is int and line_share > 0)):
            return "The payer reports an exhausted applicable out-of-pocket limit. Positive collection is not supported."
        if (type(terms.get("oop_remaining_cents")) is int and
                terms.get("oop_balance_scope") not in {"family_rule_unverified", "conflict", "family_fallback"}):
            continue
        levels = (((terms.get("accumulator_evidence") or {}).get("oop") or {})
                  .get(terms.get("network_status")) or {})
        if any(row.get("remaining_cents") == 0 or 0 in (row.get("remaining_candidates_cents") or [])
               for row in levels.values()):
            return POTENTIAL_OOP_ZERO_BLOCKER
    fixed = len(rows) == 1 and (collection or {}).get("basis") == "office_copay" and type(amount) is int
    invariant = (collection or {}).get("basis") == "invariant_service_share"
    if invariant:
        from app.insurance.prebooking_invariants import invariant_single_service
        invariant = bool(invariant_single_service(price))
    office_scope = (rows[0].get("arrival_office_scope_floor") if len(rows) == 1 else None)
    if (office_scope and type(amount) is int and type(office_scope.get("minimum_cents")) is int
            and 0 <= amount <= office_scope["minimum_cents"]
            and (collection or {}).get("basis") in {"office_copay", "invariant_service_share"}):
        invariant = True
    # A deposit cannot override an unresolved service limit.
    if amount is None and any(set(terms.get("unresolved_limit_ids") or []) -
            set((terms.get("oop_nonbinding_floor") or {}).get("nonbinding_limit_ids") or [])
            for terms in scoped_terms):
        return UNRESOLVED_SERVICE_LIMIT_BLOCKER
    total = sum(row.get("allowed_cents") or 0 for row in rows)
    for index, terms in enumerate(scoped_terms):
        if invariant:
            continue
        if rows and price.get("complete") and type(((rows[index].get("calculation") or {}).get("household_accumulator_calculation_bounds") or {}).get("oop_remaining_cents")) is int:
            continue
        if not (terms.get("oop_remaining_conflict_ids") or
                terms.get("oop_annual_conflict_ids") and type(terms.get("oop_remaining_cents")) is not int):
            continue
        maximum = terms.get("copay_cents") if fixed else total if price.get("complete") else None
        if type(maximum) is not int or nonbinding_oop_conflict(terms, maximum)[0] is None:
            return "The payer returned conflicting out-of-pocket balances for the planned services."
    if any(terms.get("diagnosis_unverified_ids") for terms in scoped_terms):
        return "The payer qualifies the financial or authorization terms by diagnosis. Verify the diagnosis for the selected service before collecting."
    for kind in ("authorization", "referral"):
        rows = [row.get("benefits") or {} for row in price.get("lines") or []]
        if not rows:
            rows = [benefits]
        for terms in rows:
            requirement = (terms.get("requirements") or {}).get(kind) or {}
            if requirement.get("status") in {"denied", "expired"} or (
                    (requirement.get("required") == "required" or terms.get(f"{kind}_signal") == "required")
                    and not _cleared_with_source(requirement)):
                return f"The payer requires {kind} and ClinicForce found no current approval for this service."
    return None

def qmb_clearance(payload: dict, benefits: dict, comparison: dict, service_date: str) -> dict | None:
    if (benefits.get("qmb_status") == "protected" or benefits.get("active") is not True
            or benefits.get("service_date_matches") is False or not identity.patient_benefits_bound(comparison)
            or not comparison.get("binding")):
        return None
    from app.insurance.stedi_benefits.qmb import explicit_clearance_ids
    references = explicit_clearance_ids(payload, service_date)
    if references:
        return {"status": "not_qmb", "identity_binding": comparison["binding"],
                "reference": references[0], "service_date": service_date, "verified_at": datetime.now(timezone.utc).isoformat()}
    return None


def has_qmb_history(payload: dict) -> bool:
    return any(str(row.get("insuranceType") or row.get("insuranceTypeCode") or "").upper()
               in {"QM", "QUALIFIED_MEDICARE_BENEFICIARY"} for row in _stedi_entries(payload))


def contract_blocker(result: dict, benefits: dict, comparison: dict, practice_id: str,
                     provider: dict, source: dict, day: str) -> str | None:
    """Apply structured, clinic-scoped procedure rules before authorizing collection."""
    product = benefits.get("plan_details") or {}
    if (not product.get("names") or not identity.patient_benefits_bound(comparison)
            or not network_participation.verified_in_network(benefits) or not provider.get("place_of_service")):
        return None
    network = result.get("network_evidence") or {}
    try:
        stored = commercial_store.list_cpt_requirements(practice_id)
        document = staff_store.get_library(network["document_id"], practice_id) if network.get("document_id") else None
        context = {"stored_rules": stored, "service_date": day, "payer_verified": True,
                   "payer_names": [result["payer"], (result.get("stedi_payer") or {}).get("id")],
                   "plans": product["names"], "network": network.get("network_name"),
                   "rendering_npi": provider.get("rendering_npi"), "billing_npi": provider.get("billing_npi"),
                   "tin": provider.get("tin"), "group_number": product.get("group_number"),
                   "plan_number": product.get("plan_number"), "member_id": source.get("member_id"),
                   "location_id": provider.get("location_id"), "pos": provider["place_of_service"]}
        requirements = contract_requirements.evaluate(
            {**result, "benefits": benefits, "identity": comparison, "benefit_source": "Stedi"},
            context, [document] if document else [], include_procedures=False)
    except (ValueError, TypeError, KeyError, RuntimeError, DatabaseError):
        return None
    from app.insurance.requirements.uhc_texas import prospective_ppo_office
    if network_participation.is_nmct_practice(practice_id):
        prospective_ppo_office({**result, "identity": comparison}, benefits, context, requirements)
    result["requirement_evidence"] = requirements
    authorization, referral = requirements["authorization"], requirements["referral"]
    if authorization["status"] == "Required" and authorization.get("approval_status") != "Verified":
        return "The applicable clinic or payer rule requires prior authorization for this planned service."
    if referral["status"] == "Required" and referral.get("referral_obtained") != "YES":
        return "The applicable clinic or payer rule requires a referral for this planned service."
    return None

def _covered_office_zero(payload: dict, selected: dict, terms: dict, day: str, pos: str) -> bool:
    """Use the payer's active office-service scope with a proven medical cap."""
    from app.insurance.stedi_benefits.fields import _benefit_notes, _network_indicator
    from app.insurance.stedi_benefits.selection import select_benefit_rows

    code = selected.get("code")
    category = terms.get("resolved_service_type")
    if (pos != "11" or code not in {str(value) for value in (*range(99202, 99206), *range(99212, 99216))}
            or selected.get("units") != 1 or category not in {"98", "BY"}
            or terms.get("network_status") != "in_network" or terms.get("service_date_matches") is False
            or terms.get("source_errors") or terms.get("coverage_status_conflict")
            or terms.get("coverage_dates_invalid") or terms.get("historical_only")
            or terms.get("diagnosis_unverified_ids") or terms.get("unresolved_limit_ids")
            or any(terms.get(key) == "required" for key in ("authorization_signal", "referral_signal"))
            or payload.get("_prebooking_raw_conflicts") or payload.get("_prebooking_card_financial_conflict")):
        return False
    levels = (((terms.get("accumulator_evidence") or {}).get("oop") or {}).get("in_network") or {})
    family_limit = (terms.get("oop_balance_scope") in {"family_limit_met", "aggregate", "embedded"}
                    and (levels.get("family") or {}).get("remaining_cents") == 0)
    accumulator = levels.get("family" if family_limit else "individual") or {}
    annual, remaining = accumulator.get("annual_cents"), accumulator.get("remaining_cents")
    if (type(annual) is not int or annual <= 0 or remaining != 0 or accumulator.get("conflict")
            or accumulator.get("network_scope") != "tier" or not accumulator.get("annual_source_id")
            or not accumulator.get("source_id") or accumulator.get("accumulated_cents") not in {None, annual}):
        return False
    chosen = select_benefit_rows(payload, category, True, procedure_code=code, office_visit=True,
        service_date=day, selected_ids=None, office_service_types=[category, "98", "BY", "96"],
        place_of_service=pos, visit_context={}, provider_npi=(payload.get("provider") or {}).get("npi"))
    rows, invalid = dated_rows(payload, chosen.entries, day)
    if invalid or chosen.network_conflict or chosen.diagnosis_unverified_ids:
        return False
    applicable = [row for row in rows if _procedure(row) == code or category in (row.get("serviceTypeCodes") or [])]
    # Establish coverage from an active office status or explicit ordinary
    # office financial terms under the same active medical plan.
    statuses = [row for row in applicable if not _procedure(row) and row.get("code") in {"1", "status"}
        and (row["code"] == "1" or str(row.get("status") or "").upper() in {"ACTIVE_COVERAGE", "ACTIVE"})
        and (_network_indicator(row) in {"IN_NETWORK", "Y", "YES"} or _network_indicator(row) in {"W", "IN_AND_OUT_OF_NETWORK"}
             and not _benefit_notes([row.get("messages"), row.get("additionalInformation")]))
        and str(row.get("authOrCertIndicator") or row.get("priorAuthIndicator") or "").upper()
            in {"", "N", "NO", "NOT_REQUIRED"}]
    if any(row.get("code") in {"I", "6", "7", "8", "Y"}
            or row.get("code") == "status" and str(row.get("status") or "").upper()
                in {"INACTIVE", "INACTIVE_COVERAGE", "NON_COVERED", "PENDING"} for row in applicable):
        return False
    if any(re.search(r"\b(?:referral|authorization) (?:is )?required\b", note, re.I)
        and not re.search(r"\b(?:no referral|required only for|not required)\b", note, re.I)
        for row in applicable for note in _benefit_notes([row.get("messages"), row.get("additionalInformation")])):
        return False
    cap_ids = set(accumulator.get("evidence_ids") or [])
    cap_rows = [row for row in rows if row.get("evidence_path") in cap_ids]
    if not cap_rows or len(cap_rows) != len(cap_ids):
        return False
    general_cap = all(row.get("code") == "G" and "30" in (row.get("serviceTypeCodes") or []) for row in cap_rows)
    if family_limit or not general_cap:
        from app.insurance.stedi_benefits.accumulators import exact_office_medical_limit
        if not exact_office_medical_limit(cap_rows, rows, payload, code, category, pos):
            return False
    plans = {row.get("plan_index") for row in cap_rows}
    if statuses:
        return plans == {row.get("plan_index") for row in statuses}
    from app.insurance.prebooking_invariants import ordinary_office_scope_confirmed
    return ordinary_office_scope_confirmed(payload, rows, applicable, plans, pos)


def covered_zero_without_allowance(payload: dict, price: dict, lines: list[dict], day: str, pos: str | None) -> bool:
    """An exhausted applicable OOP balance makes a covered line rate-independent."""
    procedure_payloads = payload.get("_procedure_payloads") or {}
    if not pos or not lines or len(price.get("lines") or []) != len(lines):
        return False
    for selected, priced in zip(lines, price["lines"]):
        terms = priced.get("benefits") or {}
        reply = procedure_payloads.get(selected["id"]) or {}
        rows, invalid = dated_rows(reply, _stedi_entries(reply), day)
        exact = [row for row in rows if _procedure(row) == selected["code"]
                 and pos in {item.get("code") for item in row.get("placesOfService") or [] if isinstance(item, dict)}]
        if (invalid or selected["id"] != priced["id"] or selected.get("modifiers")
                or terms.get("oop_remaining_cents") != 0 or not terms.get("oop_id")
                or terms.get("oop_balance_scope") in {"conflict", "family_rule_unverified", "family_fallback"}
                or terms.get("separate_copay_limit") or terms.get("active") is not True
                or terms.get("has_secondary") or priced.get("conditions")
                or any(row.get("code") in {"I", "F", "Y"} for row in exact)):
            return False
        if not any(row.get("code") == "1" or row.get("code") == "status"
                   and str(row.get("status") or "").upper() in {"ACTIVE_COVERAGE", "ACTIVE"} for row in exact):
            if reply and any(_procedure(row) == selected["code"] and (
                    row.get("code") in {"I", "F", "6", "7", "8", "Y"} or row.get("code") == "status" and
                    str(row.get("status") or "").upper() in {"INACTIVE", "INACTIVE_COVERAGE", "NON_COVERED", "PENDING"})
                    for row in rows):
                return False
            if not _covered_office_zero(payload, selected, terms, day, pos):
                return False
    return True

def payer_cost_share_protection(payload: dict, benefits: dict, comparison: dict, day: str, npi: str) -> bool:
    """Use an explicit current member cost-share protection returned by the payer."""
    if (benefits.get("active") is not True or benefits.get("service_date_matches") is False
            or not identity.patient_benefits_bound(comparison) or (payload.get("provider") or {}).get("npi") != npi
            or any(benefits.get(key) for key in ("source_errors", "coverage_status_conflict", "coverage_dates_invalid"))):
        return False
    from app.insurance.stedi_benefits.fields import _benefit_notes, coverage_kind

    rows, invalid = dated_rows(payload, _stedi_entries(payload), day)
    if invalid:
        return False
    for row in rows:
        if (row.get("code") not in {"1", "status"} or "30" not in row.get("serviceTypeCodes", [])
                or row.get("code") == "status" and row.get("status") not in {"ACTIVE", "ACTIVE_COVERAGE"}
                or coverage_kind(row, payload) != "medical"):
            continue
        statements = " ".join(_benefit_notes([row.get("messages"), row.get("additionalInformation")])).casefold()
        if ("member cannot be balanced billed for medical copayments, coinsurance or deductibles on this plan" in statements
                and re.search(r"\bmember is cost-share protected by (?:the )?state medicaid\b", statements)
                and not re.search(r"\b(?:may be|might be|verify whether|not cost-share protected)\b.{0,25}\bstate medicaid\b", statements)):
            return True
    return False
