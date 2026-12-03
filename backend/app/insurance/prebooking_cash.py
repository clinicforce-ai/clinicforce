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
    if config is None and network_participation.is_nmct_practice(practice_id):
        alias = (network_participation.NMCT_REGISTERED_PRACTICE_ID
                 if practice_id == network_participation.NMCT_PRACTICE_ID
                 else network_participation.NMCT_PRACTICE_ID)
        config = practice_prices.current(alias, service_date)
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
    met_oop = (collection.get("amount_cents") is None
               and (result.get("coverage") or {}).get("status") == "active_today"
               and result.get("network_status") == "in_network"
               and type(benefits.get("oop_remaining_cents")) is int
               and benefits["oop_remaining_cents"] == 0)
    office = (result.get("lines") or [None])[0] if len(result.get("lines") or []) == 1 else None
    office_terms = (office or {}).get("benefits") or {}
    office_only = (len(selected) == 1 and str(selected[0].get("code")) in _OFFICE_CODES
                   and selected[0].get("units") == 1 and office
                   and str(office.get("code")) == str(selected[0]["code"])
                   and office.get("role") == "visit")
    no_conflict = (not (office or {}).get("conditions")
                   and office_terms.get("oop_remaining_cents") in (None, 0)
                   and not any(any(word in str(issue).casefold() for word in
                       ("out-of-pocket", "not covered", "noncovered", "excluded", "coverage conflict"))
                       for issue in [*(result.get("issues") or []), *((office or {}).get("issues") or [])]))
    if met_oop and office_only and no_conflict:
        collection.update(amount_cents=0, basis="clinic_zero_oop_deferral", components=None,
            reason="Collect $0 upfront for this in-network office visit: Stedi reports no remaining in-network out-of-pocket balance. The insured claim and final patient share remain unverified.")
    if (collection.get("amount_cents") is None and not protected and selected
            and network_participation.is_nmct_practice(practice_id)
            and not met_oop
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
