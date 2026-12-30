"""Map an unsaved visit estimate to the shared collection decision."""

from __future__ import annotations

from datetime import datetime, timezone
import re

from psycopg import Error as DatabaseError

from app.core import staff_store
from app.insurance import (collection_guidance, commercial_store, contract_requirements, encounter_summary,
                           identity, network_participation, visit_estimate)
from app.insurance.collection.requirements import _cleared_with_source
from app.insurance.collection.office_copay import visit_copay_amount
from app.insurance.stedi_benefits.fields import _stedi_entries, _dates_apply


def _terms(benefits: dict) -> dict:
    return {key: benefits.get(key) for key in ("copay_cents", "coinsurance_percent",
            "deductible_annual_cents", "deductible_remaining_cents", "oop_annual_cents",
            "oop_remaining_cents", "deductible_applicability", "authorization_signal",
            "referral_signal", "resolved_service_type")}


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
                            ready: bool, *, payer_name: str = "", billing_protection: dict | None = None) -> dict:
    missing = {"amount_cents": None, "basis": "needs_review", "reason":
               "ClinicForce did not calculate one patient share for these services or find an applicable fixed office copay in the insurer's reply.",
               "components": None}
    office_copay_candidate = (network_participation.is_nmct_practice(practice_id)
        and benefits.get("active") is True and identity.patient_benefits_bound(comparison)
        and network_participation.verified_in_network(benefits)
        and price.get("mode") == "services" and len(lines) == 1
        and len(price.get("lines") or []) == 1
        and price["lines"][0].get("id") == lines[0]["id"]
        and visit_estimate.clinical_group(lines[0]["code"]) == "visit")
    visit_copay = visit_copay_amount(price, benefits)
    if not ready and not office_copay_candidate and visit_copay is None:
        return missing
    policy = configured_policy(practice_id, payer_id)
    evidence = {"benefits": benefits, "identity": comparison, "price_range": price, "payer": payer_name,
                "codes": lines, "selected_ids": [row["id"] for row in lines],
                "network_evidence": network_evidence, "payment_mode": "insurance",
                "billing_protection": billing_protection or {},
                "service_selection_status": "confirmed",
                "plan_details": {"stedi": benefits.get("plan_details") or {}},
                "nmct_fixed_office_copay_advance_enabled": office_copay_candidate,
                "collection_policy": policy}
    try:
        guidance = collection_guidance.build(evidence)
        summary = encounter_summary.build({**evidence, "collection_guidance": guidance})
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        return {**missing, "reason": "The clinic collection formula could not be completed; review the payer check and clinic policy."}
    independent_copay = (guidance.get("basis") == "office_copay" and office_copay_candidate
                         or visit_copay is not None and guidance.get("amount_cents") == visit_copay
                         and guidance.get("basis") in {"office_copay", "diagnostic_day_copay"})
    amount = (summary.get("collect_today_cents") if not summary.get("integrity_error")
              and (summary.get("complete") or independent_copay) else None)
    components = summary.get("components") or {}
    complete_components = (summary.get("complete") and len(components) == 5
                           and all(type(value) is int for value in components.values()))
    return {"amount_cents": amount, "basis": guidance.get("basis") or "needs_review",
            "reason": guidance.get("reason") or missing["reason"],
            "components": components if complete_components else None}


def operational_blocker(benefits: dict, price: dict) -> str | None:
    if benefits.get("has_secondary") or benefits.get("reported_secondary_payer"):
        return "The payer reports another policy that can affect the patient balance."
    if any(benefits.get(key) for key in ("source_errors", "coverage_dates_invalid", "coverage_status_conflict")):
        return "The payer’s coverage evidence for this visit is incomplete or conflicting."
    if any(terms.get(key) for terms in [benefits, *(row.get("benefits") or {} for row in price.get("lines") or [])]
           for key in ("oop_remaining_conflict_ids", "oop_annual_conflict_ids")):
        return "The payer returned conflicting out-of-pocket balances for the planned services."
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
    for row in _stedi_entries(payload):
        if not _dates_apply(row.get("dates") or {}, service_date):
            continue
        if any(re.fullmatch(r"(?:QMB STATUS[: ]+NOT QMB|NOT (?:A )?QUALIFIED MEDICARE BENEFICIARY)[.]?",
                            str(note).strip(), re.I) for note in row.get("messages") or []):
            return {"status": "not_qmb", "identity_binding": comparison["binding"],
                    "reference": row["evidence_path"], "verified_at": datetime.now(timezone.utc).isoformat()}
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
