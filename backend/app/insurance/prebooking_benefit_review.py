"""Identify material and display-only evidence gaps without guessing plan terms."""

from __future__ import annotations


def completeness(estimate: dict | None) -> dict[str, list[str] | bool]:
    current = estimate or {}
    missing = set()
    conflicts = set()
    for line in current.get("lines") or []:
        terms = line.get("benefits") or {}
        accumulators = terms.get("accumulator_evidence") or {}
        for kind in ("oop", "deductible"):
            if terms.get(f"{kind}_balance_scope") == "family_rule_unverified":
                missing.add(f"applicable_{kind}_family_rule")
        for kind, tiers in accumulators.items():
            for tier, levels in tiers.items():
                for level, amounts in levels.items():
                    scope = f"{kind}_{tier}_{level}"
                    if amounts.get("conflict"):
                        conflicts.add(scope)
                    if amounts.get("remaining_cents") is not None and amounts.get("annual_cents") is None:
                        missing.add(f"{scope}_annual")
        if current.get("network_status") in {"in_network", "out_of_network"}:
            if terms.get("oop_remaining_cents") is not None and terms.get("oop_annual_cents") is None:
                missing.add("applicable_oop_annual")
            if (terms.get("deductible_remaining_cents") is not None and terms.get("deductible_annual_cents") is None
                    and terms.get("deductible_applicability") != "DOES_NOT_APPLY"):
                missing.add("applicable_deductible_annual")
    return {"missing_fields": sorted(missing), "conflicting_accumulators": sorted(conflicts),
            "insured_estimate_resolved": type(current.get("patient_min_cents")) is int
            and current.get("patient_min_cents") == current.get("patient_max_cents")
            and not {"payer_allowance", "diagnosis_applicability"}.intersection(current.get("financial_gaps") or []),
            "collection_supported": (current.get("collection") or {}).get("amount_cents") is not None
            and (current.get("collection") or {}).get("basis") not in {"clinic_claim_deferral", "clinic_identity_deferral"}}
