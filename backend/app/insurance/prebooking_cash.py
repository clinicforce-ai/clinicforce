"""Unsaved, clinic-approved refundable deposit from exact dated cash prices."""

from __future__ import annotations

from app.insurance import practice_prices
from app.insurance import insurance_product, network_participation, prebooking_resolution, stedi_payers


_OFFICE_CODES = {str(code) for code in (*range(99202, 99206), *range(99212, 99216))}


def public_program_reported(payload: dict, product: dict) -> bool:
    """Detect Medicare/Medicaid medical statuses even under a commercial payer brand."""
    names = product.get("names") or []
    family = insurance_product.classify(names, payer_id=str(payload.get("payerId") or ""))
    statuses = [row for row in payload.get("benefitsInformation") or [] if isinstance(row, dict)]
    statuses += [row for plan in payload.get("plans") or [] if isinstance(plan, dict)
                 and isinstance(plan.get("benefits"), dict)
                 for row in plan["benefits"].get("statuses") or [] if isinstance(row, dict)]
    return (family.startswith(("medicare_", "original_medicare")) or family == "medicaid"
            or bool(product.get("medicare_ppo_evidence") or product.get("medicare_hmo_evidence"))
            or any(any(word in str(row.get("insuranceType") or row.get("insuranceTypeCode") or "").upper()
                       for word in ("MEDICARE", "MEDICAID", "CHIP")) for row in statuses))


def quote(practice_id: str, service_date: str, selected: list[dict]) -> dict | None:
    """Use only an active, complete, unambiguous clinic cash schedule."""
    if not selected:
        return None
    config = practice_prices.current(practice_id, service_date)
    if not config:
        return None
    result = {"available_codes": [], "price_range": {"mode": "services", "service_issues": [],
        "lines": [{"id": line["id"], "code": line["code"], "units": line["units"],
                   "modifiers": line.get("modifiers") or []} for line in selected]}}
    practice_prices.apply(result, config)
    cash = result.get("cash_quote") or {}
    amount = cash.get("min_cents")
    if (cash.get("complete") is not True or type(amount) is not int
            or not 0 <= amount <= 100_000_000 or amount != cash.get("max_cents")):
        return None
    return {"amount_cents": amount, "source": str(cash.get("source") or config["filename"]),
            "basis": "clinic_cash_schedule", "scope": "full_visit"}


def finalize(result: dict, practice_id: str, payer: dict, service_date: str,
             selected: list[dict]) -> dict:
    """Keep insured liability distinct from a refundable clinic advance."""
    collection = result.get("collection") or {}
    benefits = result.get("benefits") or {}
    product = f"{payer.get('displayName') or ''} {result.get('plan_name') or ''}".casefold()
    protected = (result.get("deposit_protected") or result.get("original_medicare")
                 or stedi_payers.original_medicare_route(payer)
                 or any(word in product for word in ("medicare", "medicaid", "dual eligible", "d-snp", "chip"))
                 or benefits.get("qmb_status") == "protected" or benefits.get("has_secondary"))
    if (collection.get("amount_cents") is None and not protected and selected
            and network_participation.is_nmct_practice(practice_id)
            and (result.get("coverage") or {}).get("status") != "inactive_today"):
        try:
            reference = quote(practice_id, service_date, selected)
            if reference is None:
                office = [line for line in selected if str(line.get("code")) in _OFFICE_CODES]
                if len(office) == 1:
                    reference = quote(practice_id, service_date, office)
                    if reference:
                        reference["scope"] = "office_component"
        except Exception:
            reference = None
            result.setdefault("issues", []).append("The clinic cash schedule could not be read for a refundable deposit.")
        if reference is not None:
            result["cash_reference"] = reference
            collection.update(amount_cents=reference["amount_cents"],
                basis="refundable_clinic_deposit", components=None,
                reason=("Collect a refundable clinic deposit for the selected services" if reference["scope"] == "full_visit"
                        else "Collect a refundable clinic deposit for the planned office visit; other planned services are not priced")
                + f" using {reference['source']}. This is not the insured patient share. Apply it to the processed claim and refund any excess.")
    result["next_steps"] = prebooking_resolution.steps(result)
    return result
