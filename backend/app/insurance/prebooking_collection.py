"""Map an unsaved visit estimate to the shared collection decision."""

from __future__ import annotations

from datetime import datetime, timezone
import re

from psycopg import Error as DatabaseError

from app.core import staff_store
from app.insurance import (collection_guidance, commercial_store, contract_requirements, encounter_summary,
                           identity, network_participation, visit_estimate)
from app.insurance.collection.requirements import _cleared_with_source
from app.insurance.stedi_benefits.fields import _stedi_entries, _dates_apply, _procedure
from app.insurance.stedi_benefits.status import dated_rows


def _terms(benefits: dict) -> dict:
    values = {key: benefits.get(key) for key in ("copay_cents", "coinsurance_percent",
              "deductible_annual_cents", "deductible_remaining_cents", "oop_annual_cents",
              "oop_remaining_cents", "copay_remaining_cents", "copay_family_remaining_cents", "separate_copay_limit",
              "deductible_applicability", "authorization_signal",
              "referral_signal", "resolved_service_type", "accumulator_evidence", "oop_balance_scope", "deductible_balance_scope")}
    if benefits.get("oop_balance_scope") == "aggregate":
        values["oop_scope"] = "family"
    return values


def _unresolved_collection() -> dict:
    return {"amount_cents": None, "basis": "needs_review", "reason":
            "The amount to collect has not been calculated. Review the missing payer benefit, provider network or selected CPT price below.",
            "components": None}


def _diagnostic_copay_scope(rows: list[dict]) -> bool:
    for row in rows:
        terms = row.get("benefits") or {}
        if (terms.get("active") is not True or terms.get("network_status") != "in_network"
                or terms.get("copay_period") not in {"DAY", "VISIT", "7", "27"}
                or str(terms.get("coinsurance_percent")) not in {"0", "0.0", "0.00"}):
            return False
        selected = [item for item in terms.get("reported_options") or []
                    if item.get("id") == terms.get("copay_id") and item.get("kind") == "copay"]
        if len(selected) != 1:
            return False
        source = selected[0]
        if (source.get("network") not in {"IN_NETWORK", "Y"} or source.get("diagnosis_scoped")
                or source.get("procedure_code") and source["procedure_code"] != row.get("code")):
            return False
    return bool(rows)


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
                            medicare_assignment: bool = False, review: dict | None = None) -> dict:
    missing = {"amount_cents": None, "basis": "needs_review", "reason":
               "ClinicForce did not calculate one patient share for these services or find an applicable fixed office copay in the insurer's reply.",
               "components": None}
    in_network = network_participation.verified_in_network(benefits)
    out_of_network = network_participation.verified_out_of_network(benefits)
    office_copay_candidate = (network_participation.is_nmct_practice(practice_id)
        and benefits.get("active") is True and identity.patient_benefits_bound(comparison)
        and (in_network or out_of_network)
        and price.get("mode") == "services" and len(lines) == 1
        and len(price.get("lines") or []) == 1
        and price["lines"][0].get("id") == lines[0]["id"]
        and visit_estimate.clinical_group(lines[0]["code"]) == "visit")
    # Use the same service-bound daily copay proof as booked visits. The
    # prospective path must independently establish the applicable OOP cap.
    from app.insurance.collection.office_copay import diagnostic_day_copay_amount
    diagnostic_rows = price.get("lines") or []
    diagnostic_copay_candidate = (network_participation.is_nmct_practice(practice_id)
        and benefits.get("active") is True and identity.patient_benefits_bound(comparison)
        and in_network and not price.get("conditional") and not price.get("service_issues")
        and bool(lines) and [row.get("id") for row in diagnostic_rows] == [row["id"] for row in lines]
        and _diagnostic_copay_scope(diagnostic_rows)
        and all(not row.get("conditions") and not (row.get("benefits") or {}).get("diagnosis_unverified_ids")
                and type((row.get("benefits") or {}).get("oop_remaining_cents")) is int
                and not (row.get("benefits") or {}).get("separate_copay_limit")
                and (row.get("benefits") or {}).get("oop_balance_scope") not in
                    {"family_rule_unverified", "family_fallback", "conflict"} for row in diagnostic_rows)
        and bool(diagnostic_day_copay_amount(price, diagnostic_rows, {}, [])))
    from app.insurance.prebooking_invariants import invariant_single_service
    invariant = (invariant_single_service(price) if not ready and network_participation.is_nmct_practice(practice_id)
        and benefits.get("active") is True and identity.patient_benefits_bound(comparison)
        and (in_network or out_of_network) and len(lines) == 1 and len(diagnostic_rows) == 1
        and diagnostic_rows[0].get("id") == lines[0]["id"] else None)
    if not ready and not office_copay_candidate and not diagnostic_copay_candidate and not invariant:
        return missing
    if office_copay_candidate:
        from app.insurance.prebooking_evidence import nonbinding_family_bound, nonbinding_oop_conflict
        row = price["lines"][0]
        terms = row.get("benefits") or {}
        copay = terms.get("copay_cents")
        if type(copay) is int and copay > 0 and (bound := nonbinding_family_bound(terms, "oop", copay)) is not None:
            # Either actual household cap permits this fixed copay. Use the
            # proven bound only in the collection projection.
            row = {**row, "benefits": {**terms, "oop_remaining_cents": bound},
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
    # The selected-service calculator proved that a separate copay bucket
    # controls these charges. Keep the general medical limit in the returned
    # payer facts, but prevent it from triggering a zero-collection override.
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
    diagnostic_copay_candidate = diagnostic_copay_candidate and policy.get("mode") in {
        "collect_verified_copay", "collect_supported_advance"}
    invariant = invariant if invariant and (in_network or policy.get("allow_supported_oon_advance") is True) else None
    if not ready and not office_copay_candidate and not diagnostic_copay_candidate and not invariant:
        return missing
    evidence = {"prebooking": True, "benefits": benefits, "identity": comparison, "price_range": price, "payer": payer_name,
                "codes": lines, "selected_ids": [row["id"] for row in lines],
                "network_evidence": network_evidence, "payment_mode": "insurance",
                "billing_protection": billing_protection or {},
                "prebooking_medicare_assignment": medicare_assignment,
                "service_selection_status": "confirmed",
                "plan_details": {"stedi": benefits.get("plan_details") or {}},
                "nmct_fixed_office_copay_advance_enabled": office_copay_candidate and in_network,
                "collection_policy": policy}
    try:
        guidance = collection_guidance.build(evidence, review)
        summary = encounter_summary.build({**evidence, "collection_guidance": guidance}, review)
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        return {**missing, "reason": "The clinic collection formula could not be completed; review the payer check and clinic policy."}
    independent_copay = guidance.get("basis") == "office_copay" and office_copay_candidate
    independent_diagnostic = guidance.get("basis") == "diagnostic_day_copay" and diagnostic_copay_candidate
    if invariant and (summary.get("collect_today_cents") is None or guidance.get("basis") == "claim_after_service"):
        # The proof establishes the same total under every supported interpretation.
        # Project only that total into the existing policy and summary pipeline;
        # preserve the original incomplete price and leave components unspecified.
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
    components = summary.get("components") or {}
    complete_components = ((summary.get("complete") or oon_advance) and len(components) == 5
                           and all(type(value) is int for value in components.values()))
    basis = guidance.get("basis") or "needs_review"
    reason = guidance.get("reason") or missing["reason"]
    if (type(amount) is int and amount > 0 and basis in {"patient_obligations", "anticipated_services"}
            and any(row.get("allowed_basis") == "prior_contract_reference" for row in price.get("lines") or [])):
        basis = "refundable_reference_advance"
        reason = "Collect the calculated share as a refundable advance. An approved fee reference was used. Reconcile the advance after claim processing."
    return {"amount_cents": amount, "basis": basis, "reason": reason,
            "components": components if complete_components else None}


def operational_blocker(benefits: dict, price: dict, collection: dict | None = None) -> str | None:
    if benefits.get("has_secondary") or benefits.get("reported_secondary_payer"):
        return "The payer reports another policy that can affect the patient balance."
    if any(benefits.get(key) for key in ("source_errors", "coverage_dates_invalid", "coverage_status_conflict")):
        return "The payer’s coverage evidence for this visit is incomplete or conflicting."
    scoped_terms = [row.get("benefits") or benefits for row in price.get("lines") or []] or [benefits]
    from app.insurance.prebooking_evidence import nonbinding_oop_conflict
    rows = price.get("lines") or []
    amount = (collection or {}).get("amount_cents")
    fixed = len(rows) == 1 and (collection or {}).get("basis") == "office_copay" and type(amount) is int
    invariant = (collection or {}).get("basis") == "invariant_service_share"
    if invariant:
        from app.insurance.prebooking_invariants import invariant_single_service
        invariant = bool(invariant_single_service(price))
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
                "reference": references[0], "verified_at": datetime.now(timezone.utc).isoformat()}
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
    authorization, referral = requirements["authorization"], requirements["referral"]
    if authorization["status"] == "Required" and authorization.get("approval_status") != "Verified":
        return "The applicable clinic or payer rule requires prior authorization for this planned service."
    if referral["status"] == "Required" and referral.get("referral_obtained") != "YES":
        return "The applicable clinic or payer rule requires a referral for this planned service."
    return None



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
