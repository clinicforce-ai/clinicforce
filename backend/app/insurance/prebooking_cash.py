"""Prospective collection decisions and approved self-pay prices."""

from __future__ import annotations

from app.insurance import practice_prices, prebooking_benefit_review, prebooking_booking, prebooking_library, prebooking_medicare, prebooking_scenarios
from app.insurance import cpt_rules, insurance_product, network_participation, prebooking_collection, prebooking_payer_call, stedi_payers
from app.logs.collection_audit import collection_event
from app.insurance.prebooking_oon_advance import _approved_oon_office_component, _approved_oon_office_reference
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
          include_items: bool = False, reference: bool = False, four_areas: bool = False) -> dict | None:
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
    review = None
    if four_areas:
        package = practice_prices.unique_named_package(config, "Comprehensive Full Study - Arms & Legs")
        if not package or reference or not include_items:
            return None
        review = {"cash_selection": package["code"], "_cash_package_scope": "four_limbs"}
    practice_prices.apply(result, config, review)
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
    commercial_copay = collection.pop("_commercial_copay", False)
    copay_only = collection.pop("_copay_only", False)
    refundable_copay = collection.pop("_refundable_copay", False)
    provisional_office_copay = collection.pop("_provisional_office_copay", False)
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
                                  "hold" if basis == "out_of_network_service_excluded" else
                                  "self_pay" if basis == "clinic_self_pay" else
                                  "deposit" if basis in {"refundable_clinic_deposit", "refundable_reference_advance", "medicare_verified_office_advance"} else
                                  "partial" if copay_only or basis == "covered_oon_share" or basis in {"office_copay", "independent_component", "diagnostic_day_copay"}
                                      and result.get("patient_max_cents") is None else
                                  "deferred" if deferred else "insured")
        status = (result.get("coverage") or {}).get("status")
        result["eligibility_verification"] = {
            "active_today": "verified_active", "inactive_today": "verified_inactive",
            "payer_rejected": "rejected",
        }.get(status, "unverified")
        low, high = result.get("patient_min_cents"), result.get("patient_max_cents")
        invariant_share = collection.pop("_invariant_share_cents", None)
        remaining_gaps = set(result.get("financial_gaps") or [])
        reference_unresolved = deferred and result.get("estimate_status") == "conditional" and "clinic_rate" in remaining_gaps
        # A calculated primary-plan amount is only a model while protection,
        # coordination or selected-service coverage could change member liability.
        liability_unresolved = bool(remaining_gaps & {"billing_protection", "secondary_coverage", "service_coverage"})
        if liability_unresolved and result.get("estimate_status") == "priced" and not (qmb or payer_protected):
            result["estimate_status"] = "conditional"
        collection["estimated_patient_responsibility_cents"] = (
            collection["amount_cents"] if collection["decision"] == "self_pay" else
            invariant_share if basis == "invariant_service_share" and result["eligibility_verification"] == "verified_active"
                and type(invariant_share) is int and not liability_unresolved else
            high + (collection.get("balance_billing_cents") or 0) if result["eligibility_verification"] == "verified_active"
                and (result.get("estimate_status") in {"priced", "conditional"} or basis == "out_of_pocket_limit")
                and type(high) is int and low == high and not (reference_unresolved or liability_unresolved) else None)
        result.setdefault("financial_gaps", [])
        if (collection["decision"] == "deferred" and result["eligibility_verification"] != "verified_active"
                and not result["financial_gaps"] and result.get("recovery_reason")):
            result["financial_gaps"] = [result["recovery_reason"]]
        if result.get("benefit_review") is not None:
            result["benefit_review"] = {**result["benefit_review"], **prebooking_benefit_review.completeness(result)}
        # The verified office copay remains collectible without the full claim allowance.
        reference_only_gap = (basis == "office_copay" and collection["amount_cents"] > 0
                              and remaining_gaps == {"clinic_rate"} and not result.get("collection_blocker"))
        needs_reconciliation = collection["decision"] in {"deferred", "deposit"} or (
            collection["decision"] == "partial" and bool(remaining_gaps) and not reference_only_gap
            and not (refundable_copay and remaining_gaps <= {"deductible", "out_of_pocket"})
            and not (commercial_copay and remaining_gaps <= {"secondary_coverage", "clinic_rate", "deductible"}))
        result["payer_call"] = (prebooking_payer_call.guidance(result, payer, selected, service_date, payload,
            practice_id=practice_id, secondary=secondary, pos=pos, medicare=medicare_evidence)
            if needs_reconciliation else None)
        result["next_steps"] = (prebooking_payer_call.next_steps(result, result["payer_call"],
            uncertain=bool(recovery.get("uncertain_submission"))) if needs_reconciliation else [])
        if (result.get("benefit_review") or {}).get("home_plan_checks"):
            from app.insurance import prebooking_home_plan
            readiness = result["booking_readiness"]
            readiness["reasons"] = prebooking_home_plan.scheduling_reasons(result, readiness["reasons"])
        if basis == "out_of_network_service_excluded":
            result["next_steps"] = [{"why": "service_noncovered", "action": "Offer the patient an in-network provider or ask whether they explicitly elect self-pay at the clinic’s approved quote.",
                                     "value_to_check": "Patient payment preference or documented payer authorization for an out-of-network exception"}]
        elif (deferred and result.get("deposit_protected") and not result.get("collection_blocker")
              and insurance_product.is_medicare_advantage([result.get("plan_name") or ""])
              and not benefits.get("qmb_status") and not result.get("qmb_clearance")
              and type(high) is int and high > 0 and high == low):
            collection["reason"] = ("Collect $0 upfront. Stedi did not report this Medicare Advantage member's QMB status. "
                                    "The office copay remains conditional until billing protection is verified.")
        elif deferred and not prebooking_benefit_review.mark_unresolved_eligibility(result):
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
    four_areas = result.pop("_four_area_self_pay", False)
    if (four_areas and payment_preference == "self_pay" and not protected and not result.get("collection_blocker")
            and selected and all(row.get("units") == 1 and not row.get("modifiers") for row in selected)):
        try:
            package = quote(practice_id, service_date, selected, include_items=True, four_areas=True)
        except Exception:
            package = None
        if package:
            result["self_pay_items"] = package.pop("items")
            result.update(cash_reference=package, planning_question=None, patient_question=None)
            collection.update(amount_cents=package["amount_cents"], basis="clinic_self_pay", components=None,
                reason="The clinic’s Comprehensive Full Study – Arms & Legs package covers the four-area EMG and focused visit.")
            return finish()
    if result.get('planning_provisional'):
        scope = result.get("_pricing_scope") or {}
        if (not protected and payment_preference == "insurance" and not result.get("collection_blocker")
                and not result.get("financial_gaps") and collection.get("basis") == "diagnostic_day_copay"
                and type(collection.get("amount_cents")) is int and collection["amount_cents"] > 0
                and scope.get("fixed_diagnostic_day_copay") == collection["amount_cents"]
                and result.get("patient_min_cents") == result.get("patient_max_cents") == collection["amount_cents"]
                and (result.get("coverage") or {}).get("status") == "active_today"
                and result.get("network_status") == "in_network"
                and result.get("patient_given_name") and result.get("patient_family_name")
                and {(row["code"], row["units"]) for row in selected}
                    == {(row["code"], row["units"]) for row in result["lines"]}):
            result.update(planning_question=None, patient_question=None, estimate_status="conditional")
            return finish()
        diagnostic_plan = cpt_rules.diagnostic_scenario(selected)
        if diagnostic_plan:
            result.update(planning_question=None, patient_question=None)
        else:
            question = result.get("planning_question") or "What testing is listed on your order, including the number of nerve conduction studies if shown?"
            result["planning_question"] = question
            if not result.get("patient_question"):
                result["patient_question"] = question
        combined = scope.get("combined_copay")
        if (combined and payment_preference == "insurance" and not protected
                and collection.get("amount_cents") == combined["arrival_cents"]
                and (result.get("coverage") or {}).get("status") == "active_today"
                and result.get("network_status") == "in_network"
                and result.get("patient_given_name") and result.get("patient_family_name")
                and {(row["code"], row["units"]) for row in selected}
                    == {(row["code"], row["units"]) for row in result["lines"]}):
            return finish()
        if (provisional_office_copay and collection.get("basis") == "independent_component"
                and type(collection.get("amount_cents")) is int and collection["amount_cents"] > 0
                and (result.get("coverage") or {}).get("status") == "active_today"
                and result.get("network_status") == "in_network" and not protected
                and result.get("patient_given_name") and result.get("patient_family_name")):
            result.update(patient_min_cents=None, patient_max_cents=None, plan_total_cents=None,
                          estimate_status="conditional")
            collection["reason"] = ("Collect the independently verified office-visit copay only. "
                                    "The diagnostic cost sharing remains unresolved.")
        else:
            collection.update(amount_cents=None, basis='provisional_service_plan', components=None,
                reason=('No independently supported diagnostic payment was established for these services.' if diagnostic_plan else 'Confirm the planned EMG/NCS scope from the order before collecting.'))
            result['estimate_status'] = 'conditional' if result.get('patient_max_cents') is not None else 'needs_review'
        return finish()
    identity_problem = result.get("recovery_reason") in {"patient_identity", "birth_date_mismatch", "identity_not_found", "identity_conflict", "identity_source_unavailable"}
    unnamed = "patient_given_name" in result and not (result.get("patient_given_name") and result.get("patient_family_name"))
    if payment_preference != "self_pay" and (identity_problem or unnamed):
        collection.update(amount_cents=None, basis="clinic_identity_deferral" if identity_problem else "clinic_claim_deferral", components=None,
            reason=(result.get("coverage") or {}).get("message") or
            "ClinicForce could not match one patient and policy from the available records.")
        return finish()
    if (payment_preference == "self_pay" and not protected and (not result.get("collection_blocker") or
            result.get("collection_blocker") == prebooking_collection.PUBLIC_NONCOVERAGE_BLOCKER
            and prebooking_benefit_review.public_noncoverage(result))):
        try:
            reference = quote(practice_id, service_date, selected, include_items=True)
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
    if payment_preference != "self_pay" and prebooking_benefit_review.public_noncoverage(result):
        result.update(estimate_status="needs_review", allowed_total_cents=None, plan_total_cents=None,
                      patient_min_cents=None, patient_max_cents=None, financial_gaps=["service_noncovered"])
        collection.update(amount_cents=None, basis="out_of_network_service_excluded", components=None,
            reason="The member’s medical plan is active. The official plan excludes the selected routine out-of-network service. Hold insured collection until the patient elects an approved self-pay quote or a payer-authorized exception is documented.")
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
        office_component = independent_office or (result if len(selected) == 1 else None)
        if office_component and reference and not (protected or payer_protected or met_oop):
            try:
                office_advance = _approved_oon_office_component(
                    result, office_component, practice_id, payer, recovery, selected, reference, payload)
            except (RuntimeError, ValueError, KeyError, TypeError, AttributeError, DatabaseError):
                office_advance = None
            if office_advance is not None:
                collection.update(amount_cents=office_advance, basis="refundable_reference_advance", components=None,
                    reason="Collect only the supported office copay as a refundable advance. "
                           "Apply it to the processed claim and refund any excess. The remaining insured responsibility is unresolved.")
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
        if scenario and not (protected or payer_protected or met_oop) and (not advance_proof or scenario.get("basis") == "contracted") and (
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
            if (type(advance) is int and 0 <= advance and (advance <= reference_total or method == "diagnostic_day_copay") and method in reasons
                    and (not blue_cross_member_share or method == "diagnostic_day_copay")):
                basis = "diagnostic_day_copay" if blue_cross_member_share else "refundable_reference_advance"
                reason = ("Collect one independently supported diagnostic copay, in full. Reconcile the remaining share after claim processing."
                          if method == "diagnostic_day_copay" else f"{reasons[method]}, less verified prior payments, as a refundable advance. Apply it to the processed claim and refund any excess.")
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
