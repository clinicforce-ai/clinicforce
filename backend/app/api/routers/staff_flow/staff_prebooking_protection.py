"""Bind a pre-booking QMB verification to the returned member and product."""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import HTTPException

from app.insurance import identity, insurance_product


def bound_protection(details: dict, products: list[str], comparison: dict,
                     benefits: dict) -> dict:
    submitted = details.get("billing_protection") or {}
    if not submitted:
        return {}
    if (not insurance_product.is_medicare_advantage(products)
            or not identity.patient_benefits_bound(comparison)
            or benefits.get("active") is not True
            or benefits.get("service_date_matches") is False):
        raise HTTPException(422, "Verify one active Medicare Advantage member before using QMB evidence.")
    if submitted["status"] == "not_qmb" and benefits.get("qmb_status") == "protected":
        raise HTTPException(409, "The payer reports QMB protection; a conflicting staff check cannot authorize collection.")
    return {**submitted, "identity_binding": comparison["binding"],
            "verified_at": datetime.now(timezone.utc).isoformat()}
