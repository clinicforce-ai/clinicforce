"""Map an unsaved visit estimate to the shared collection decision."""

from __future__ import annotations

from app.insurance import (collection_guidance, commercial_store, encounter_summary,
                           identity, network_participation, visit_estimate)


def _terms(benefits: dict) -> dict:
    return {key: benefits.get(key) for key in ("copay_cents", "coinsurance_percent",
            "deductible_annual_cents", "deductible_remaining_cents", "oop_annual_cents",
            "oop_remaining_cents", "deductible_applicability", "authorization_signal",
            "referral_signal", "resolved_service_type")}


def _unresolved_collection() -> dict:
    return {"amount_cents": None, "basis": "needs_review", "reason":
            "The amount to collect has not been calculated. Review the missing payer benefit, provider network or selected CPT price below.",
            "components": None}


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
    if not ready and not office_copay_candidate:
        return missing
    connections = [row for row in commercial_store.list_connections(practice_id)
                   if row.get("stedi_payer_id") == payer_id]
    policy = ((connections[0].get("rules") or {}).get("collection_policy") or {}) if len(connections) == 1 else {}
    policy_approved = (isinstance(policy, dict) and policy.get("mode") in {
            "defer_to_claim", "collect_verified_copay", "collect_supported_advance"}
            and all(policy.get(key) for key in ("approved_by", "approved_at", "reference")))
    evidence = {"payer": payer_name, "benefits": benefits, "identity": comparison, "price_range": price,
                "codes": lines, "selected_ids": [row["id"] for row in lines],
                "network_evidence": network_evidence, "payment_mode": "insurance",
                "service_selection_status": "confirmed",
                "plan_details": {"stedi": benefits.get("plan_details") or {}},
                "billing_protection": billing_protection or {},
                "nmct_fixed_office_copay_advance_enabled": office_copay_candidate,
                "collection_policy": policy if policy_approved else {}}
    try:
        guidance = collection_guidance.build(evidence)
        summary = encounter_summary.build({**evidence, "collection_guidance": guidance})
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        return {**missing, "reason": "The clinic collection formula could not be completed; review the payer check and clinic policy."}
    independent_copay = guidance.get("basis") == "office_copay" and office_copay_candidate
    amount = (summary.get("collect_today_cents") if not summary.get("integrity_error")
              and (summary.get("complete") or independent_copay) else None)
    components = summary.get("components") or {}
    complete_components = (summary.get("complete") and len(components) == 5
                           and all(type(value) is int for value in components.values()))
    return {"amount_cents": amount, "basis": guidance.get("basis") or "needs_review",
            "reason": guidance.get("reason") or missing["reason"],
            "components": components if complete_components else None}
