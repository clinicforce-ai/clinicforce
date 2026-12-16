"""Unsaved, clinic-approved refundable deposit from exact dated cash prices."""

from __future__ import annotations

from app.insurance import practice_prices
from app.insurance import (insurance_product, network_participation, prebooking_reference_fees,
                           prebooking_resolution, stedi_payers)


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


def deposit_quote(practice_id: str, service_date: str, selected: list[dict]) -> dict | None:
    """Price every planned line as a refundable advance, never as insured liability."""
    exact = quote(practice_id, service_date, selected)
    if exact:
        return {**exact, "lines": []}
    if not network_participation.is_nmct_practice(practice_id):
        return None
    try:
        fees = prebooking_reference_fees.current(
            [row["code"] for row in selected] + ["99204"], service_date)
    except Exception:
        fees = {}
    baseline = quote(practice_id, service_date, [{"id": "deposit:baseline",
        "code": "99204", "units": 1, "modifiers": []}])
    minimum = (baseline or {}).get("amount_cents") or (fees.get("99204") or {}).get("unit_cents")
    if type(minimum) is not int or minimum <= 0:
        return None
    components = []
    for line in selected:
        individual = quote(practice_id, service_date, [line])
        if individual:
            amount = individual["amount_cents"]
            basis, source = "clinic_cash_schedule", individual["source"]
        elif fee := fees.get(line["code"]):
            amount = fee["unit_cents"] * line["units"]
            basis, source = fee["basis"], fee["source"]
        else:
            amount = minimum * line["units"]
            basis, source = "clinic_minimum_deposit", (baseline or {}).get("source") or "Dated clinic fee benchmark"
        components.append({"code": line["code"], "units": line["units"],
                           "amount_cents": amount, "basis": basis, "source": source})
    total = sum(row["amount_cents"] for row in components)
    if not 0 < total <= 100_000_000:
        return None
    return {"amount_cents": total, "basis": "clinic_refundable_deposit_reference",
            "source": "Dated clinic cash and fee schedules", "scope": "full_visit",
            "lines": components}


def finalize(result: dict, practice_id: str, payer: dict, service_date: str,
             selected: list[dict]) -> dict:
    """Keep insured liability distinct from a refundable clinic advance."""
    result = dict(result)
    collection = dict(result.get("collection") or {})
    result["collection"] = collection
    if type(collection.get("amount_cents")) is not int or not 0 <= collection["amount_cents"] <= 100_000_000:
        collection["amount_cents"] = None
    if "patient_given_name" in result and (not result.get("patient_given_name") or not result.get("patient_family_name")):
        collection.update(amount_cents=None, basis="needs_review", components=None,
            reason="The patient name was not returned by the insurer. Enter the first and last name from the card before using an arrival amount.")
        result["next_steps"] = prebooking_resolution.steps(result)
        return result
    unresolved_reason = str(collection.get("reason") or "").strip()
    benefits = result.get("benefits") or {}
    product = f"{payer.get('displayName') or ''} {result.get('plan_name') or ''}".casefold()
    protected = (result.get("deposit_protected") or result.get("original_medicare")
                 or stedi_payers.original_medicare_route(payer)
                 or any(word in product for word in ("medicare", "medicaid", "dual eligible", "d-snp", "chip"))
                 or benefits.get("qmb_status") == "protected" or benefits.get("has_secondary"))
    if result.get("qmb_protected") or benefits.get("qmb_status") == "protected":
        collection.update(amount_cents=0, basis="clinic_claim_deferral", components=None,
            reason="Amount to collect at the visit is $0 because the payer reports QMB protection; Medicare cost sharing cannot be collected from this patient.")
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
            reason="Amount to collect at the visit is $0 for this in-network office visit: Stedi reports no remaining in-network out-of-pocket balance. The insured claim and final patient share remain unverified.")
    if result.get('planning_provisional') and not (result.get('qmb_protected') or benefits.get('qmb_status') == 'protected'):
        collection.update(amount_cents=None, basis='provisional_service_plan', components=None,
            reason='The selected EMG/NCS extent is a provisional planning assumption. Do not collect from this scenario. Confirm the planned scope and rerun the payer check.')
        result['estimate_status'] = 'conditional' if result.get('patient_max_cents') is not None else 'needs_review'
        result['next_steps'] = prebooking_resolution.steps(result)
        return result
    if collection.get("amount_cents") is None and (protected or met_oop):
        missing_qmb = (insurance_product.is_medicare_advantage([result.get("plan_name") or ""])
                       and not result.get("qmb_protected")
                       and benefits.get("qmb_status") != "protected")
        collection.update(amount_cents=None, basis="needs_review", components=None,
            reason=("Amount to collect at the visit is undetermined. Stedi did not report this Medicare Advantage member's QMB status; the payer's office copay is a conditional estimate, not an authorized charge. "
                    if missing_qmb else "Amount to collect at the visit is undetermined. Verify Medicare or other-payer billing protections and the applicable office benefit before charging. "
                    if protected else "Amount to collect at the visit is undetermined. The reported out-of-pocket limit and selected office terms conflict or are incomplete. ")
                   + unresolved_reason)
    if collection.get("amount_cents") is None and selected and not (protected or met_oop):
        try:
            reference = deposit_quote(practice_id, service_date, selected)
        except Exception:
            reference = None
        if reference is not None:
            if reference["basis"] == "clinic_cash_schedule":
                result["cash_reference"] = {key: reference[key] for key in
                    ("amount_cents", "basis", "source", "scope")}
            result["deposit_lines"] = reference["lines"]
            collection.update(amount_cents=reference["amount_cents"],
                basis="refundable_clinic_deposit", components=None,
                reason=f"Collect a refundable clinic deposit for all selected services using {reference['source']}. This is not the insured patient share. Apply it to the processed claim and refund any excess. {unresolved_reason}".strip())
        else:
            collection.update(amount_cents=None, basis="needs_review", components=None,
                reason=("Amount to collect at the visit is undetermined because no dated clinic cash or fee reference can price this planned visit. "
                        + unresolved_reason).strip())
    result["next_steps"] = prebooking_resolution.steps(result)
    return result
