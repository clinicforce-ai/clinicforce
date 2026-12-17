"""Prospective collection decisions and approved self-pay prices."""

from __future__ import annotations

from app.insurance import practice_prices, prebooking_library
from app.insurance import insurance_product, network_participation, prebooking_payer_call, stedi_payers
from app.logs.collection_audit import collection_event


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


def quote(practice_id: str, service_date: str, selected: list[dict], *,
          include_items: bool = False) -> dict | None:
    """Use only an active, complete, unambiguous clinic cash schedule."""
    if not selected:
        return None
    config = practice_prices.current(practice_id, service_date)
    if config is None and network_participation.is_nmct_practice(practice_id):
        alias = (network_participation.NMCT_REGISTERED_PRACTICE_ID
                 if practice_id == network_participation.NMCT_PRACTICE_ID
                 else network_participation.NMCT_PRACTICE_ID)
        config = practice_prices.current(alias, service_date)
    active_schedule = bool(config)
    if include_items and not config:
        config = prebooking_library.cash_document(practice_id, service_date)
    if not config:
        return None
    result = {"available_codes": [], "price_range": {"mode": "services", "service_issues": [],
        "lines": [{"id": line["id"], "code": line["code"], "units": line["units"],
                   "modifiers": line.get("modifiers") or []} for line in selected]}}
    practice_prices.apply(result, config)
    cash = result.get("cash_quote") or {}
    if include_items and cash.get("complete") is not True and active_schedule:
        document = prebooking_library.cash_document(practice_id, service_date)
        if document:
            existing = {(row.get("code"), row.get("modifier", "")) for row in config["rows"]}
            additions = [row for row in document["rows"] if (row.get("code"), row.get("modifier", "")) not in existing]
            if additions:
                practice_prices.apply(result, {**config, "rows": [*config["rows"], *additions]})
                cash = result.get("cash_quote") or {}
    amount = cash.get("min_cents")
    if (cash.get("complete") is not True or type(amount) is not int
            or not 0 <= amount <= 100_000_000 or amount != cash.get("max_cents")):
        return None
    answer = {"amount_cents": amount, "source": str(cash.get("source") or config["filename"]),
              "basis": "clinic_cash_schedule", "scope": "full_visit"}
    if include_items:
        price = result["price_range"]
        items = [{"code": row["code"], "units": row["units"],
                  "amount_cents": row.get("cash_cents") or 0} for row in price["lines"]]
        items.extend({"code": row["code"], "units": 1, "amount_cents": row["amount_cents"]}
                     for row in price.get("cash_packages") or [])
        if sum(row["amount_cents"] for row in items) != amount:
            return None
        answer["items"] = items
    return answer


def finalize(result: dict, practice_id: str, payer: dict, service_date: str,
             selected: list[dict], payload: dict | None = None) -> dict:
    """Finalize a supported amount or keep collection on hold."""
    result = dict(result)
    secondary = result.pop("_secondary_contact", None)
    recovery = result.pop("_financial_recovery", {})
    pos = result.get("place_of_service")
    payment_preference = result.pop("payment_preference", "insurance")
    collection = dict(result.get("collection") or {})
    result["collection"] = collection

    def finish() -> dict:
        basis = collection["basis"]
        deferred = collection["amount_cents"] is None or basis in {"claim_after_service", "provisional_service_plan"}
        if deferred:
            collection["amount_cents"] = None
        collection["decision"] = ("protected" if qmb or payer_protected else
                                  "self_pay" if basis == "clinic_self_pay" else
                                  "partial" if basis == "covered_oon_share" or basis in {"office_copay", "independent_component"}
                                      and result.get("patient_max_cents") is None else
                                  "deferred" if deferred else "insured")
        status = (result.get("coverage") or {}).get("status")
        result["eligibility_verification"] = {
            "active_today": "verified_active", "inactive_today": "verified_inactive",
            "payer_rejected": "rejected",
        }.get(status, "unverified")
        low, high = result.get("patient_min_cents"), result.get("patient_max_cents")
        collection["estimated_patient_responsibility_cents"] = (
            collection["amount_cents"] if collection["decision"] == "self_pay" else
            high + (collection.get("balance_billing_cents") or 0) if collection["decision"] == "insured" and result["eligibility_verification"] == "verified_active"
                and (result.get("estimate_status") == "priced" or basis == "out_of_pocket_limit")
                and type(high) is int and low == high else None)
        result.setdefault("financial_gaps", [])
        result["payer_call"] = (prebooking_payer_call.guidance(result, payer, selected, service_date, payload,
            practice_id=practice_id, secondary=secondary, pos=pos)
            if collection["decision"] == "deferred" and not recovery.get("uncertain_submission") else None)
        result["next_steps"] = (prebooking_payer_call.next_steps(result, result["payer_call"],
            uncertain=bool(recovery.get("uncertain_submission"))) if collection["decision"] == "deferred" else [])
        collection_event("prebooking_collection_decided", practice_id=practice_id, stage="prebooking",
                         outcome=collection["decision"], basis=basis,
                         reason_code=result.get("recovery_reason"), count=len(result.get("check_ids") or []))
        return result

    if type(collection.get("amount_cents")) is not int or not 0 <= collection["amount_cents"] <= 100_000_000:
        collection["amount_cents"] = None
    unresolved_reason = str(collection.get("reason") or "").strip()
    benefits = result.get("benefits") or {}
    product = f"{payer.get('displayName') or ''} {result.get('plan_name') or ''}".casefold()
    protected = (result.get("qmb_protected") or result.get("deposit_protected") or result.get("original_medicare")
                 or stedi_payers.original_medicare_route(payer)
                 or any(word in product for word in ("medicare", "medicaid", "dual eligible", "d-snp", "chip"))
                 or benefits.get("qmb_status") == "protected" or benefits.get("has_secondary"))
    qmb = bool(result.get("qmb_protected") or benefits.get("qmb_status") == "protected")
    payer_protected = result.get("cost_share_protected") is True
    if payer_protected:
        result.update(patient_min_cents=None, patient_max_cents=None, plan_total_cents=None,
                      lines=[{**line, "patient_cents": None} for line in result.get("lines") or []])
        collection.update(amount_cents=0, basis="payer_cost_share_protected", components=None,
            reason="The payer reports that Medicaid protects this member from medical copays, coinsurance and deductibles.")
        return finish()
    if qmb:
        if result.get("patient_max_cents") != 0:
            result.update(patient_min_cents=None, patient_max_cents=None, plan_total_cents=None,
                          lines=[{**line, "patient_cents": None} for line in result.get("lines") or []])
        collection.update(amount_cents=0, basis="clinic_claim_deferral", components=None,
            reason="The payer reports QMB protection. Medicare cost sharing cannot be collected for the protected services.")
        return finish()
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
        collection.update(amount_cents=None, basis="needs_review", components=None,
            reason="Stedi reports no remaining in-network out-of-pocket balance. ClinicForce needs applicable service evidence before determining what to collect.")
    if result.get('planning_provisional'):
        collection.update(amount_cents=None, basis='provisional_service_plan', components=None,
            reason='Confirm the planned EMG/NCS scope from the order before collecting.')
        result['estimate_status'] = 'conditional' if result.get('patient_max_cents') is not None else 'needs_review'
        result["patient_question"] = "What testing is listed on your order, including the number of nerve conduction studies if shown?"
        return finish()
    if payment_preference != "self_pay" and "patient_given_name" in result and not (result.get("patient_given_name") and result.get("patient_family_name")):
        collection.update(amount_cents=None, basis="clinic_identity_deferral", components=None,
            reason=(result.get("coverage") or {}).get("message") or
            "ClinicForce could not match one patient and policy from the available records.")
        return finish()
    if payment_preference == "self_pay" and not (protected or result.get("collection_blocker")):
        try:
            reference = quote(practice_id, service_date, selected, include_items=True)
        except Exception:
            reference = None
        if reference:
            result["self_pay_items"] = reference.pop("items")
            result["cash_reference"] = reference
            collection.update(amount_cents=reference["amount_cents"], basis="clinic_self_pay",
                components=None, reason="The patient chose self-pay. ClinicForce used the clinic’s active cash price for all planned services.")
            return finish()
        result["recovery_reason"] = "clinic_cash_price"
        collection.update(amount_cents=None, basis="clinic_price_unavailable_deferral", components=None,
            reason="The clinic’s approved self-pay schedule does not price every planned service.")
        return finish()
    if collection["amount_cents"] is None:
        blocker = result.get("collection_blocker")
        collection.update(basis="needs_review", components=None,
            reason=blocker or unresolved_reason or "The payer or clinic has not supplied the evidence needed to set the collection amount.")
    collection.setdefault("basis", "insured_benefits")
    return finish()
