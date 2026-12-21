"""Prospective collection decisions and approved self-pay prices."""

from __future__ import annotations

from app.insurance import practice_prices, prebooking_benefit_review, prebooking_booking, prebooking_library, prebooking_medicare, prebooking_scenarios
from app.insurance import insurance_product, network_participation, prebooking_collection, prebooking_payer_call, prebooking_plan_identity, stedi_payers
from app.logs.collection_audit import collection_event
from psycopg import Error as DatabaseError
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
            or any(str(row.get(key) or "").upper() in {"CP", "E", "HN", "HS", "MA", "MB", "MC", "MH", "MI", "MP", "QM"}
                   or any(word in str(row.get(key) or "").upper() for word in ("MEDICARE", "MEDICAID", "CHIP"))
                   for row in statuses for key in ("insuranceType", "insuranceTypeCode")))


def quote(practice_id: str, service_date: str, selected: list[dict], *,
          include_items: bool = False, reference: bool = False) -> dict | None:
    """Use only an active, complete, unambiguous clinic cash schedule."""
    if not selected:
        return None
    config = prebooking_library.cash_document(practice_id, service_date, reference=True) if reference else practice_prices.current(practice_id, service_date)
    if not reference and config is None and network_participation.is_nmct_practice(practice_id):
        alias = (network_participation.NMCT_REGISTERED_PRACTICE_ID
                 if practice_id == network_participation.NMCT_PRACTICE_ID
                 else network_participation.NMCT_PRACTICE_ID)
        config = practice_prices.current(alias, service_date)
    active_schedule = bool(config)
    if not reference and include_items and not config:
        config = prebooking_library.cash_document(practice_id, service_date)
    if not config:
        return None
    result = {"available_codes": [], "price_range": {"mode": "services", "service_issues": [],
        "lines": [{"id": line["id"], "code": line["code"], "units": line["units"],
                   "modifiers": line.get("modifiers") or []} for line in selected]}}
    practice_prices.apply(result, config)
    cash = result.get("cash_quote") or {}
    if not reference and include_items and cash.get("complete") is not True and active_schedule:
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
    """Resolve what may be collected independently of estimated insured liability."""
    result = dict(result)
    secondary = result.pop("_secondary_contact", None)
    recovery = result.pop("_financial_recovery", {})
    independent_office = result.pop("_independent_office", None)
    pos = result.get("place_of_service")
    payment_preference = result.pop("payment_preference", "insurance")
    collection = result["collection"] = dict(result.get("collection") or {})
    medicare_evidence = prebooking_medicare.apply_scheduling(result)
    advance_proof = collection.pop("_evidence_advance", None) or {}
    result.pop("_research_arrival_rule", None)
    scenario = result.pop("_selected_arrival_scenario", None)
    result.pop("_unresolved_service_categories", None)
    def finish() -> dict:
        result["booking_readiness"] = prebooking_booking.assess(result, result.pop("_pricing_scope", {}), payment_preference, selected, payload or {}, service_date)
        basis = collection["basis"]
        if (basis == "claim_after_service" and collection.get("amount_cents") == 0
                and result.get("patient_min_cents") == result.get("patient_max_cents") == 0
                and (result.get("coverage") or {}).get("status") == "active_today"
                and not result.get("financial_gaps") and not result.get("collection_blocker")):
            basis = collection["basis"] = "verified_zero_share"
            collection["reason"] = "Applicable current benefits establish a zero patient share for the selected services. No upfront payment is due."
        deferred = collection["amount_cents"] is None or basis in {"claim_after_service", "provisional_service_plan"}
        if deferred:
            collection["amount_cents"] = 0
        collection["decision"] = ("protected" if qmb or payer_protected else
                                  "self_pay" if basis == "clinic_self_pay" else
                                  "deposit" if basis in {"refundable_clinic_deposit", "refundable_reference_advance", "medicare_verified_office_advance"} else
                                  "partial" if basis == "covered_oon_share" or basis in {"office_copay", "independent_component", "diagnostic_day_copay"}
                                      and result.get("patient_max_cents") is None else
                                  "deferred" if deferred else "insured")
        status = (result.get("coverage") or {}).get("status")
        result["eligibility_verification"] = {
            "active_today": "verified_active", "inactive_today": "verified_inactive",
            "payer_rejected": "rejected",
        }.get(status, "unverified")
        low, high = result.get("patient_min_cents"), result.get("patient_max_cents")
        invariant_share = collection.pop("_invariant_share_cents", None)
        collection["estimated_patient_responsibility_cents"] = (
            collection["amount_cents"] if collection["decision"] == "self_pay" else
            invariant_share if basis == "invariant_service_share" and result["eligibility_verification"] == "verified_active"
                and type(invariant_share) is int else
            high + (collection.get("balance_billing_cents") or 0) if result["eligibility_verification"] == "verified_active"
                and (result.get("estimate_status") in {"priced", "conditional"} or basis == "out_of_pocket_limit")
                and type(high) is int and low == high else None)
        result.setdefault("financial_gaps", [])
        if (collection["decision"] == "deferred" and result["eligibility_verification"] != "verified_active"
                and not result["financial_gaps"] and result.get("recovery_reason")):
            result["financial_gaps"] = [result["recovery_reason"]]
        if result.get("benefit_review") is not None:
            result["benefit_review"] = {**result["benefit_review"], **prebooking_benefit_review.completeness(result)}
        needs_reconciliation = collection["decision"] in {"deferred", "deposit"} or (
            collection["decision"] == "partial" and bool(result.get("financial_gaps")))
        result["payer_call"] = (prebooking_payer_call.guidance(result, payer, selected, service_date, payload,
            practice_id=practice_id, secondary=secondary, pos=pos, medicare=medicare_evidence)
            if needs_reconciliation else None)
        result["next_steps"] = (prebooking_payer_call.next_steps(result, result["payer_call"],
            uncertain=bool(recovery.get("uncertain_submission"))) if needs_reconciliation else [])
        if deferred and not prebooking_benefit_review.mark_unresolved_eligibility(result):
            collection["reason"] = f"Collect $0 upfront. {str(collection['reason']).rstrip('.')}. Reconcile after claim processing."
        collection_event("prebooking_collection_decided", practice_id=practice_id, stage="prebooking",
                         outcome=collection["decision"], basis=collection["basis"],
                         reason_code=result.get("recovery_reason"), amount_cents=collection["amount_cents"], count=len(result.get("check_ids") or []))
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
        collection.update(amount_cents=0, basis="qmb_protection", components=None,
            reason="The payer reports QMB protection. Medicare cost sharing cannot be collected for the protected services.")
        return finish()
    if prebooking_medicare.hold_collection(result, collection, medicare_evidence):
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
    identity_problem = result.get("recovery_reason") in {"patient_identity", "identity_not_found", "identity_conflict", "identity_source_unavailable"}
    unnamed = "patient_given_name" in result and not (result.get("patient_given_name") and result.get("patient_family_name"))
    if payment_preference != "self_pay" and (identity_problem or unnamed):
        collection.update(amount_cents=None, basis="clinic_identity_deferral" if identity_problem else "clinic_claim_deferral", components=None,
            reason=(result.get("coverage") or {}).get("message") or
            "ClinicForce could not match one patient and policy from the available records.")
        return finish()
    if payment_preference == "self_pay" and not (protected or result.get("collection_blocker")):
        try:
            reference = (quote(practice_id, service_date, selected, include_items=True)
                         or quote(practice_id, service_date, selected, include_items=True, reference=True))
        except Exception:
            reference = None
        if reference:
            result["self_pay_items"] = reference.pop("items")
            result["cash_reference"] = reference
            collection.update(amount_cents=reference["amount_cents"], basis="clinic_self_pay",
                components=None, reason="The patient chose self-pay. ClinicForce used the clinic’s approved cash schedule for all planned services.")
            return finish()
        result["recovery_reason"] = "clinic_cash_price"
        collection.update(amount_cents=None, basis="clinic_price_unavailable_deferral", components=None,
            reason="The clinic’s approved self-pay schedule does not price every planned service.")
        return finish()
    from app.insurance.prebooking_benefit_review import unresolved_zero_component
    if unresolved_zero_component(result):
        collection.update(amount_cents=None, basis="clinic_claim_deferral", components=None,
            reason="The payer reports no collectible fixed copay, but the remaining insured share is unresolved.")
        return finish()
    if collection["amount_cents"] is None:
        blocker = result.get("collection_blocker")
        reference = []
        complete = False
        cigna_reference = None
        if selected and (result.get("_pricing_scope") or result.get("place_of_service")):
            try:
                from app.insurance import prebooking_reference_pricing
                # Preserve the separately labelled POS 11 reference for the
                # existing no-values Cigna pricing path.
                if (not (protected or payer_protected or met_oop or blocker) and payload
                        and recovery.get("stop_reason") not in {"request_deadline", "tool_budget_exhausted"}):
                    cigna_reference = prebooking_reference_pricing.cigna_no_value_deposit(
                        result, practice_id, payer, service_date, selected, payload, recovery)
                if not cigna_reference:
                    reference, complete = prebooking_reference_pricing.references(result, practice_id, service_date, selected)
            except (RuntimeError, ValueError, KeyError, TypeError, OSError, DatabaseError):
                pass
        if cigna_reference:
            result["pricing_reference_lines"] = cigna_reference["deposit_lines"]
            collection.update(amount_cents=None, basis="clinic_claim_deferral", components=None,
                reason="The applicable clinic Cigna agreement limits collection to permitted member cost sharing and prohibits covered-service deposits. Verify the member's plan, provider participation and applicable financial terms.")
            collection_event("prebooking_arrival_rule", stage="prebooking", source="payer_collection_guide",
                outcome="rejected", reason_code="covered_service_deposit_prohibited")
            return finish()
        if reference:
            result["pricing_reference_lines"] = reference
        if independent_office and reference and not (protected or payer_protected or met_oop):
            try:
                office_advance = _approved_oon_office_component(
                    result, independent_office, practice_id, payer, recovery, selected, reference, payload)
            except (RuntimeError, ValueError, KeyError, TypeError, AttributeError, DatabaseError):
                office_advance = None
            if office_advance is not None:
                collection.update(amount_cents=office_advance, basis="refundable_reference_advance", components=None,
                    reason="Collect only the supported office copay as a refundable advance. "
                           "Apply it to the processed claim and refund any excess. Other planned service responsibility remains unresolved.")
                result["patient_min_cents"] = result["patient_max_cents"] = None
                collection_event("prebooking_arrival_rule", stage="prebooking", source="clinic_policy",
                    outcome="accepted", reason_code="independent_oon_office_copay", amount_cents=office_advance)
                return finish()
        if complete and reference and not (protected or payer_protected or blocker or met_oop):
            try:
                oon_deposit = _approved_oon_office_reference(result, practice_id, payer, recovery, selected, reference, payload)
            except (RuntimeError, ValueError, KeyError, TypeError, AttributeError, DatabaseError):
                oon_deposit = None
            if oon_deposit is not None:
                result["deposit_lines"] = reference
                collection_event("prebooking_arrival_rule", stage="prebooking", source="clinic_policy",
                                 outcome="accepted", reason_code="nmct_oon_office_reference_20261218", amount_cents=oon_deposit)
                collection.update(amount_cents=oon_deposit, basis="refundable_clinic_deposit", components=None,
                    reason="Collect the clinic-approved refundable reference advance for this planned out-of-network physician-office visit. Disclose the nonparticipating status to the patient before payment. Apply the deposit to the processed claim and refund any excess.")
                return finish()
        if scenario and not (protected or payer_protected or met_oop or advance_proof) and (
                not blocker or scenario.get("partial_service_coverage") and blocker == "ClinicForce could not establish coverage for every planned service."):
            if decision := prebooking_scenarios.collection_amount(scenario, selected):
                collection.update(decision)
                return finish()
        if (complete and reference and all(line["amount_cents"] > 0 for line in reference)
                and sum(line["amount_cents"] for line in reference) <= 100_000_000
                and not (protected or payer_protected or met_oop or blocker)
                and _deposit_permitted(result, practice_id, payer, recovery, selected, payload, service_date)):
            reference_total = sum(line["amount_cents"] for line in reference)
            advance = advance_proof.get("amount_cents")
            method = advance_proof.get("method")
            reasons = {"diagnostic_day_copay": "Collect one payer-reported diagnostic copay",
                       "percentage_reference_floor": "Collect the conservative coinsurance estimate using the sourced amounts for the selected services"}
            from app.insurance import prebooking_knowledge
            blue_cross_member_share = prebooking_knowledge.nmct_blue_cross_member_share(payer, practice_id, result.get("network_status"))
            if (type(advance) is int and 0 <= advance <= reference_total and method in reasons
                    and (not blue_cross_member_share or method == "diagnostic_day_copay")):
                basis = "diagnostic_day_copay" if blue_cross_member_share else "refundable_reference_advance"
                reason = ("Collect one independently supported diagnostic copay, less verified prior payments. Reconcile the remaining share after claim processing."
                          if blue_cross_member_share else f"{reasons[method]}, less verified prior payments, as a refundable advance. Apply it to the processed claim and refund any excess.")
                collection.update(amount_cents=advance, basis=basis, components=None, reason=reason)
                collection_event("prebooking_arrival_rule", stage="prebooking", source="clinic_policy", outcome="accepted",
                    reason_code=method, amount_cents=advance, evidence_paths=advance_proof.get("evidence_ids") or [])
            else:
                if blue_cross_member_share or prebooking_knowledge.member_estimate_source(payer):
                    collection.update(basis="clinic_claim_deferral", components=None,
                        reason=("The clinic’s signed Blue Cross agreement limits covered-service collection to outstanding member cost sharing. The approved fee is available for planning."
                                if blue_cross_member_share else "The applicable payer requires a supported estimate of member responsibility and verification of the out-of-pocket limit before collecting beyond a copay. The fee reference alone does not establish that amount."))
                    collection_event("prebooking_arrival_rule", stage="prebooking", source="payer_collection_guide",
                        outcome="rejected", reason_code="member_estimate_required_for_fee_only_advance")
                else:
                    result["deposit_lines"] = reference
                    collection.update(amount_cents=reference_total, basis="refundable_clinic_deposit", components=None,
                        reason="Collect a refundable clinic deposit. Apply it to the processed claim and refund any excess.")
        else:
            collection.update(basis="clinic_claim_deferral", components=None,
                reason=blocker or unresolved_reason or "The applicable patient share remains unverified.")
    collection.setdefault("basis", "insured_benefits")
    return finish()
def _approved_oon_office_component(result: dict, component: dict, practice_id: str, payer: dict,
                                   recovery: dict, selected: list[dict], reference: list[dict],
                                   payload: dict | None) -> int | None:
    """Bound a refundable office-only advance across both benefit tiers."""
    blocker = result.get("collection_blocker")
    if blocker not in (None, "ClinicForce could not establish coverage for every planned service.",
                       prebooking_collection.UNRESOLVED_SERVICE_LIMIT_BLOCKER):
        return None
    rows = (component.get("_pricing_scope") or {}).get("priced_rows") or {}
    office = [line for line in selected if line.get("code") in _OFFICE_CODES]
    if (len(selected) < 2 or len(office) != 1 or set(rows) != {office[0]["id"]}
            or component.get("qmb_protected") or component.get("cost_share_protected")
            or component.get("deposit_protected") or component.get("original_medicare")
            or component.get("plan_type") not in {"PPO", "POS", "EPO", "HMO"}):
        return None
    line = rows[office[0]["id"]]
    terms = line.get("benefits") or {}
    copay = terms.get("copay_cents")
    if (type(copay) is not int or copay <= 0 or terms.get("copay_period") not in {"VISIT", "27"}
            or str(terms.get("coinsurance_percent")) not in {"0", "0.0", "0.00"}
            or terms.get("deductible_applies") is True or terms.get("source_errors")
            or terms.get("separate_copay_limit") or terms.get("cost_share") in {"coinsurance", "cumulative"}
            or any(terms.get(f"{name}_signal") == "required" for name in ("authorization", "referral"))):
        return None
    options = terms.get("reported_options") or []
    selected_row = next((row for row in options if terms.get("copay_id") and row.get("id") == terms["copay_id"]), {})
    label = str(selected_row.get("payer_note") or "").strip().casefold()
    if (label not in {"specialist", "specialist visit", "specialist office visit", "physician office visit specialist"}
            or selected_row.get("network") != "OUT_OF_NETWORK"):
        return None
    applicable = [row for row in options if row.get("kind") == "copay" and row.get("service_type_code") == "98"
                  and row.get("procedure_code") in {None, "", office[0]["code"]}
                  and str(row.get("payer_note") or "").strip().casefold() == label]
    # The selected row can be the date-bound raw mirror. Prove both tiers
    # from one structured plan and schedule without inheriting its raw metadata.
    scopes = {}
    for row in applicable:
        dates = row.get("effective_dates") or {}
        if (row.get("plan_index") is not None and row.get("coverage_level") in {"INDIVIDUAL", "IND"}
                and (not dates or dates == selected_row.get("effective_dates"))):
            scope = (row["plan_index"], tuple(sorted(dates.items())))
            scopes.setdefault(scope, set()).add(row.get("network"))
    if (sum({"IN_NETWORK", "OUT_OF_NETWORK"} <= tiers for tiers in scopes.values()) != 1
            or any(row.get("amount_cents") != copay or row.get("time_period") not in {"VISIT", "27"}
                   or (row.get("places_of_service") and "11" not in row["places_of_service"])
                   or row.get("diagnosis_scoped") or row.get("quantity") for row in applicable)):
        return None
    balances = (terms.get("accumulator_evidence") or {}).get("oop") or {}
    caps = [(balances.get(tier) or {}).get(level) or {}
            for tier in ("in_network", "out_of_network") for level in ("individual", "family")]
    if any(type(cap.get("remaining_cents")) is not int or cap["remaining_cents"] < copay
           or cap.get("conflict") or cap.get("network_scope") != "tier" or not cap.get("evidence_ids") for cap in caps):
        return None
    fee = next((row for row in reference if row.get("code") == office[0]["code"]
                and row.get("units") == 1 and type(row.get("amount_cents")) is int), None)
    if not fee:
        return None
    projection = {**component, "coverage": result.get("coverage"), "patient_registration": result.get("patient_registration"),
                  "recovery_pending": result.get("recovery_pending"), "recovery_reason": result.get("recovery_reason"),
                  "financial_gaps": [gap for gap in component.get("financial_gaps") or [] if gap != "out_of_pocket"]}
    cap = min(copay, fee["amount_cents"], line["allowed_cents"] if type(line.get("allowed_cents")) is int else copay)
    return _approved_oon_office_reference(projection, practice_id, payer, recovery, office, [{**fee, "amount_cents": cap}],
                                          prebooking_plan_identity.corroborated_specialist_card(payload, copay))
def _approved_oon_office_reference(result: dict, practice_id: str, payer: dict, recovery: dict,
                                   selected: list[dict], reference: list[dict], payload: dict | None) -> int | None:
    """NMCT's 2026-12-18 limited prospective commercial office deposit approval.

    The fee reference funds a refundable advance; it is not the insurer's
    allowance or permission to balance bill. Facility, diagnostic, emergency,
    public-program and other protected or unresolved service scopes are excluded.
    """
    from app.insurance import identity
    from app.insurance.prebooking_knowledge import member_estimate_source
    gaps = set(result.get("financial_gaps") or [])
    if member_estimate_source(payer) and result.get("network_status") == "out_of_network":
        collection_event("prebooking_arrival_rule", stage="prebooking", source="payer_collection_guide",
                         outcome="rejected", reason_code="member_estimate_required_for_fee_only_advance")
        return None
    if (not network_participation.is_nmct_practice(practice_id) or len(selected) != 1 or len(reference) != 1
            or selected[0].get("code") not in _OFFICE_CODES or selected[0].get("units") != 1 or selected[0].get("modifiers")
            or result.get("place_of_service") != "11" or result.get("network_status") != "out_of_network"
            or (result.get("coverage") or {}).get("status") != "active_today" or not result.get("patient_registration")
            or not result.get("plan_name") or not result.get("network_evidence") or result.get("collection_blocker")
            or result.get("recovery_pending") or recovery.get("uncertain_submission")
            or recovery.get("stop_reason") in {"request_deadline", "tool_budget_exhausted"}
            or result.get("recovery_reason") == "uncertain_submission" or not "payer_allowance" in gaps
            or not gaps <= {"payer_allowance", "deductible", "cost_sharing"}
            or "cigna" in str(payer.get("displayName") or "").casefold()):
        return None
    if payload:
        from app.insurance.stedi_benefits.fields import _benefit_notes, _procedure, _stedi_entries
        import re
        restriction = re.compile(r"\b(?:do not collect|no (?:advance )?payment (?:is )?(?:due|required) at (?:the )?(?:time of service|visit)|"
                                 r"(?:advance collection|balance billing) (?:is )?(?:prohibited|not permitted)|"
                                 r"(?:member|patient) (?:is )?(?:cost[- ]share|billing) protected)\b", re.I)
        if any(payload.get(key) for key in ("_prebooking_card_financial_conflict", "_prebooking_raw_conflicts")):
            return None
        replies = [payload, *(payload.get("_service_payloads") or {}).values(), *(payload.get("_procedure_payloads") or {}).values()]
        for reply in replies:
            for row in _stedi_entries(reply):
                procedure = _procedure(row)
                if procedure and procedure != selected[0]["code"] or not procedure and not {"30", "98"}.intersection(row.get("serviceTypeCodes") or []):
                    continue
                notes = " ".join(_benefit_notes([row.get("messages"), row.get("additionalInformation")]))
                if restriction.search(notes):
                    return None
    scoped = result.get("_pricing_scope") or {}
    benefits, review = scoped.get("benefits") or {}, scoped.get("review") or {}
    if (benefits.get("active") is not True or benefits.get("service_date_matches") is False
            or not network_participation.verified_out_of_network(benefits)
            or not identity.patient_benefits_bound(scoped.get("comparison") or {})
            or any(benefits.get(key) for key in ("has_secondary", "reported_secondary_payer", "resolved_secondary",
                "source_errors", "coverage_status_conflict", "coverage_dates_invalid", "historical_only"))
            or benefits.get("qmb_status") == "protected" or (review.get("billing_protection") or {}).get("status") == "qmb"):
        return None
    line = (scoped.get("priced_rows") or {}).get(selected[0]["id"]) or {}
    terms, fee = line.get("benefits") or {}, reference[0]
    amount = fee.get("amount_cents")
    if (line.get("code") != selected[0]["code"] or line.get("units") != 1 or line.get("conditions")
            or terms.get("active") is not True or terms.get("network_status") != "out_of_network"
            or terms.get("source_errors") or terms.get("diagnosis_unverified_ids")
            or terms.get("separate_copay_limit") or terms.get("unresolved_limit_ids")
            or fee.get("code") != line["code"] or fee.get("units") != 1 or not fee.get("source")
            or type(amount) is not int or not 0 < amount <= 100_000_000
            or terms.get("copay_cents") == 0 and str(terms.get("coinsurance_percent")) in {"0", "0.0", "0.00"}
               and (terms.get("deductible_applies") is False or terms.get("deductible_remaining_cents") == 0)):
        return None
    # All applicable returned OON household limits must permit the advance.
    levels = ((terms.get("accumulator_evidence") or {}).get("oop") or {}).get("out_of_network") or {}
    caps = [row.get("remaining_cents") for row in levels.values()]
    if (not caps or any(type(value) is not int or value < amount for value in caps)
            or any(row.get("conflict") or not row.get("evidence_ids") for row in levels.values())
            or terms.get("oop_balance_scope") in {"family_rule_unverified", "conflict", "family_fallback"}
               and not {"individual", "family"} <= levels.keys()
            or type(terms.get("oop_remaining_cents")) is int and terms["oop_remaining_cents"] < amount):
        return None
    try:
        policy = prebooking_collection.configured_policy(practice_id, payer.get("stediId") or "")
    except (DatabaseError, RuntimeError, ValueError, TypeError):
        return None
    if policy.get("mode") in {"defer_to_claim", "collect_verified_copay"} or policy.get("allow_supported_oon_advance") is False:
        return None
    payment = review.get("payments") or {}
    paid = payment.get("amount_cents") if payment.get("reference") else 0
    return max(0, amount - paid) if type(paid) is int and paid >= 0 else None
def _explicit_commercial_status(payload: dict | None, service_date: str | None = None) -> bool:
    """A missing marketing name does not negate an explicit commercial medical type."""
    from app.insurance.stedi_benefits.fields import _stedi_entries
    rows = [row for row in _stedi_entries(payload or {}) if "30" in (row.get("serviceTypeCodes") or [])
            and (row.get("code") == "1" or row.get("code") == "status"
                 and str(row.get("status") or "").upper() in {"ACTIVE", "ACTIVE_COVERAGE"})]
    if service_date:
        from app.insurance.stedi_benefits.status import dated_rows
        try:
            rows, invalid = dated_rows(payload or {}, rows, service_date)
        except (IndexError, KeyError, TypeError, ValueError):
            return False
        if invalid:
            return False
    return (bool(rows) and len({row.get("plan_index") for row in rows}) == 1
            and all(any(str(row.get(key) or "").upper() in {"C1", "COMMERCIAL"}
                        for key in ("insuranceType", "insuranceTypeCode")) for row in rows))

def _deposit_permitted(result: dict, practice_id: str, payer: dict, recovery: dict, selected: list[dict],
                       payload: dict | None = None, service_date: str | None = None) -> bool:
    """Use the approved clinic policy only when collection protections are resolved."""
    if "plan_product" in (result.get("financial_gaps") or []) and not _explicit_commercial_status(payload, service_date):
        collection_event("prebooking_arrival_rule", stage="prebooking", source="clinic_policy",
                         outcome="rejected", reason_code="commercial_product_family_unverified")
        return False
    if (not selected or recovery.get("uncertain_submission") or result.get("recovery_pending")
            or "cigna" in str(payer.get("displayName") or "").casefold()
            or result.get("place_of_service") not in {"11", "02", "10"}
            or result.get("recovery_reason") == "uncertain_submission"
            or (result.get("coverage") or {}).get("status") != "active_today"
            or result.get("network_status") != "in_network"
            or not result.get("patient_registration")
            or not result.get("network_evidence")
            or result.get("financial_gaps") and set(result["financial_gaps"]) & {
                "billing_protection", "network_tier", "provider_network", "secondary_coverage",
                "service_coverage", "payer_requirements", "payer_cost_estimator", "clinic_collection_policy", "referral", "authorization"}
            or any(row.get("conditions") for row in result.get("lines") or [])
            or not network_participation.is_nmct_practice(practice_id)):
        return False
    try:
        policy = prebooking_collection.configured_policy(practice_id, payer.get("stediId") or "")
    except (DatabaseError, RuntimeError, ValueError, TypeError):
        return False
    return policy.get("mode") not in {"defer_to_claim", "collect_verified_copay"}
