"""Price an unscheduled visit from bound payer and clinic evidence."""
from app.api.routers.staff_flow.staff_prebooking_protection import bound_protection
from app.api.routers.commercial_flow.commercial_previsit_medicare import apply_part_b_met_deductible
from app.insurance import (commercial, cpt_rules, identity, network_participation, payer_allowance, payer_fees,
                           prebooking, prebooking_cash, prebooking_collection, prebooking_reason, stedi_payers,
                           visit_estimate, prebooking_uhc_rate_reference, prebooking_reference_pricing)
from app.insurance.prebooking_collection import _terms, _unresolved_collection, _prospective_collection
from app.insurance.prebooking_reason import append_estimate_issues
from app.insurance import prebooking_saved_financials, prebooking_secondary, prebooking_scenarios, prebooking_benefit_review
from psycopg import Error as DatabaseError
from app.insurance.stedi_benefits.payer_order import (reported_medicare_part_b_secondary,
                                                     reported_secondary_payer)

def _estimate_from_payer(practice_id: str, details: dict, context: dict | None, payer: dict,
                         provider: dict, payload: dict, service_date: str, lines: list[dict],
                         *, component_review: dict | None = None) -> dict:
    """Adapt a prospective scenario to the shared visit benefit/network/pricing rules."""
    from app.api.routers import commercial_estimator
    coverage = {"patient_first": details["given_name"], "patient_last": details["family_name"],
                "patient_birth_date": details["birth_date"], "member_id": details["member_id"],
                "subscriber_first": details.get("subscriber_given_name") or details["given_name"],
                "subscriber_last": details.get("subscriber_family_name") or details["family_name"],
                "relationship": "" if details.get("relationship") == "dependent" else "self",
                "payer_id": payer["stediId"]}
    returned_dependent = payload.get("dependent")
    if (details.get("relationship") != "dependent" and details.get("member_id")
            and isinstance(returned_dependent, dict) and returned_dependent
            and prebooking.matches_identity(payload, details)):
        subscriber = commercial.payer_person(payload.get("subscriber") or {})
        if subscriber.get("firstName") and subscriber.get("lastName"):
            coverage.update(subscriber_first=subscriber["firstName"], subscriber_last=subscriber["lastName"],
                            relationship=(returned_dependent.get("relationToSubscriberCode")
                                          or returned_dependent.get("relationToSubscriber") or ""))
    comparison = identity.compare(payload, coverage)
    benefits = commercial.normalize_stedi_271(payload, "30", False, service_date=service_date,
        provider_npi=provider["npi"], place_of_service=(context or {}).get("place_of_service"),
        visit_context={"reason": details["reason"]})
    benefits["identity"] = comparison
    benefits["benefit_source"] = "Stedi"
    original_medicare = stedi_payers.original_medicare_271(payload)
    part_b_active = original_medicare and stedi_payers.active_part_b_271(payload, service_date)
    benefits["original_medicare"] = original_medicare
    if identity.patient_benefits_bound(comparison):
        if original_medicare:
            apply_part_b_met_deductible(payload, service_date, benefits)
        if secondary := reported_secondary_payer(payload, service_date):
            benefits["reported_secondary_payer"] = secondary
            benefits["has_secondary"] = True
        if part_b_secondary := reported_medicare_part_b_secondary(payload, service_date):
            benefits["medicare_part_b_secondary"] = part_b_secondary
            benefits["has_secondary"] = True
    hets_protection = payload.get("_prebooking_medicare_protection") or {}
    if (hets_protection.get("service_date") == service_date and hets_protection.get("evidence_ids")
            and identity.patient_benefits_bound(comparison) and hets_protection.get("status") == "qmb"):
        benefits["qmb_status"] = "protected"
    coordination = payload.get("_verified_coordination") or {}
    if coordination.get("mode") == "verified_qmb_protection" and coordination.get("evidence_ids"):
        benefits["qmb_status"] = "protected"
    if coordination.get("ordered") and coordination.get("mode") in {"standard_medigap", "no_secondary_service_coverage", "verified_secondary_percentage"}:
        benefits.update(has_secondary=False, resolved_secondary=coordination["mode"])
        benefits.pop("reported_secondary_payer", None)
        benefits["review_reasons"] = [reason for reason in benefits.get("review_reasons") or []
                                      if reason != "Confirm which plan pays first and how additional coverage applies."]
    elif details.get("ecw_multiple_policies"):
        benefits["has_secondary"] = True
    if ((not context or context["rendering_npi"] != provider["npi"])
            and benefits.get("network_source") == "payer_participation_message"):
        benefits["network_status"] = "unknown"
        benefits["network_source"] = None
    product = benefits.get("plan_details") or {}
    names = payer_fees.fee_schedule_products(payer["displayName"], product)
    plan = names[0] if len(names) == 1 else ""
    source = {"prebooking": True, "_prebooking_rate_product": details.get("_prebooking_rate_product"), "_prebooking_historical_rate_references": details.get("_prebooking_historical_rate_references"),
              "billing_provider": {"npi": (context or {}).get("billing_npi"),
                                   "tin": (context or {}).get("tin")},
              "rendering_provider": prebooking_uhc_rate_reference.rendering_provider(context or {}, provider),
              "location_id": (context or {}).get("location_id"),
              "plan": plan, "payer_plan_names": names,
              "payer_plan_bound": bool(plan and identity.patient_benefits_bound(comparison)), "payer_medical_scope_bound": network_participation.payer_wide_scope_bound(payload, payer, context, benefits, comparison, service_date),
              "payer_network_names": product.get("network_names") or [],
              "payer_verification_party": product.get("verification_payer")}
    inputs = {"reason": details["reason"], "visit_type": details["visit_type"],
              "service_date": service_date, "place_of_service": (context or {}).get("place_of_service"),
              "telehealth_modality": details.get("telehealth_modality"),
              "diagnoses": details.get("verified_diagnoses") or [],
              "verified_diagnoses_by_code": details.get("verified_diagnoses_by_code") or {},
              "rendering_provider": {"npi": (context or {}).get("rendering_npi")},
              "lines": [], "payer_id": payer["stediId"]}
    result = {"payer": payer["displayName"],
              "stedi_payer": {"id": payer["stediId"], "name": payer["displayName"]},
              "plan_details": {"stedi": commercial.plan_details(payload)},
              "codes": lines, "issues": []}
    review = {"selected_ids": [row["id"] for row in lines]}
    if component_review is not None:
        review.update(component_review, selected_ids=[row["id"] for row in lines])
    elif context and identity.patient_benefits_bound(comparison):
        try:
            review.update(prebooking_saved_financials.review(practice_id, details, context, payer["stediId"],
                service_date, lines, comparison.get("binding"), payer_allowance.product_binding(product)))
        except (DatabaseError, RuntimeError, ValueError, TypeError, KeyError):
            if details.get("appointment_id"):
                raise ValueError("The exact visit's verified payment evidence could not be read.") from None
    commercial_estimator._attach_previsit_pricing(result, practice_id, inputs, source, payer["stediId"], benefits,
        payload=payload, review=review)
    price = result.get("price_range") or {}
    network = benefits.get("network_status") or "unknown"
    verified = bool(context) and identity.patient_benefits_bound(comparison) and (network_participation.verified_in_network(benefits)
                                  or network_participation.verified_out_of_network(benefits))
    priced_rows = {row["id"]: row for row in price.get("lines") or []}
    public_products = {rule["identified_product"] for row in priced_rows.values() if (rule := (row.get("benefits") or {}).get("prospective_public_plan_rule")) and rule.get("identified_product")}
    if not plan and len(public_products) == 1:
        plan = next(iter(public_products))
    clinic_rates = len(priced_rows) == len(lines) and all(
        (row := priced_rows.get(selected["id"]))
        and row.get("units") == selected["units"]
        and row.get("allowed_basis") in {"clinic_contract", "payer_fee_schedule", "aetna_fee_schedule", "bcbstx_rate_fallback", "prior_contract_reference"}
        and (row.get("rate_resolution") or {}).get("status") == "RESOLVED"
        for selected in lines)
    totals = (price.get("allowed_min_cents"), price.get("allowed_max_cents"),
              price.get("plan_min_cents"), price.get("plan_max_cents"),
              price.get("patient_min_cents"), price.get("patient_max_cents"))
    priced_lines_complete = len(priced_rows) == len(lines) and all(
        type(row.get("allowed_cents")) is int
        and type((row.get("calculation") or {}).get("patient_cents")) is int
        and type((row.get("calculation") or {}).get("plan_cents")) is int
        and row["allowed_cents"] >= 0
        and row["calculation"]["patient_cents"] >= 0
        and row["calculation"]["plan_cents"] >= 0
        and row["allowed_cents"] == row["calculation"]["patient_cents"] + row["calculation"]["plan_cents"]
        for row in priced_rows.values())
    reconciled = (priced_lines_complete and all(type(amount) is int and amount >= 0 for amount in totals)
                  and totals[0] == totals[1] and totals[2] == totals[3]
                  and totals[4] == totals[5] and totals[0] == totals[2] + totals[4]
                  and totals[0] == sum(row["allowed_cents"] for row in priced_rows.values())
                  and totals[2] == sum(row["calculation"]["plan_cents"] for row in priced_rows.values())
                  and totals[4] == sum(row["calculation"]["patient_cents"] for row in priced_rows.values()))
    contract_ready = (not original_medicare and benefits.get("active") is True
             and identity.patient_benefits_bound(comparison)
             and network_participation.is_nmct_practice(practice_id)
             and verified and network == "in_network" and bool(plan)
             and clinic_rates and all(type(row.get("allowed_cents")) is int
                                        and row["allowed_cents"] >= 0 for row in priced_rows.values()))
    out_of_network_ready = (not original_medicare and benefits.get("active") is True
             and identity.patient_benefits_bound(comparison) and bool(context)
             and network_participation.is_nmct_practice(practice_id)
             and network_participation.verified_out_of_network(benefits)
             and bool(payer_allowance.product_binding(product))
             and len(priced_rows) == len(lines) and all(
                 (row := priced_rows.get(selected["id"]))
                 and row.get("units") == selected["units"]
                 and row.get("allowed_basis") == "payer_out_of_network"
                 and (row.get("rate_resolution") or {}).get("status") == "RESOLVED"
                 and type(row.get("allowed_cents")) is int and row["allowed_cents"] > 0
                 for selected in lines))
    medicare_ready = (part_b_active
             and bool(context) and benefits.get("active") is True
             and identity.patient_benefits_bound(comparison)
             and network_participation.is_nmct_practice(practice_id)
             and benefits.get("service_date_matches") is not False
             and not benefits.get("has_secondary") and not benefits.get("reported_secondary_payer")
             and (not benefits.get("medicare_part_b_secondary") or coordination.get("mode") == "standard_medigap")
             and not any(benefits.get(key) for key in ("source_errors", "coverage_status_conflict",
                                                    "coverage_dates_invalid", "historical_only"))
             and len(priced_rows) == len(lines) and bool(lines) and all(
                 row.get("allowed_basis") == "medicare_fee_schedule"
                 and (row.get("rate_resolution") or {}).get("status") == "RESOLVED"
                 and type(row.get("allowed_cents")) is int and row["allowed_cents"] > 0
                 for row in priced_rows.values()))
    price_ready = contract_ready or out_of_network_ready or medicare_ready
    ready = price_ready and reconciled and price.get("complete") is True
    reference_bases = {"medicare_fee_benchmark", "clinic_cash_schedule_reference", "tic_published_reference", "bcbstx_published_reference", "historical_adjudicated_reference"}
    if network == "out_of_network":
        reference_bases |= {"bcbstx_rate_fallback", "prior_contract_reference"}
    reference_ready = (verified and network in {"in_network", "out_of_network"} and bool(plan) and benefits.get("active") is True
                       and identity.patient_benefits_bound(comparison) and priced_lines_complete
                       and any(row.get("allowed_basis") in reference_bases for row in priced_rows.values())
                       and all(row.get("allowed_basis") in reference_bases | {"clinic_contract", "payer_fee_schedule",
                           "aetna_fee_schedule", "bcbstx_rate_fallback", "prior_contract_reference", "payer_out_of_network"}
                               for row in priced_rows.values()) and reconciled and price.get("complete") is True)
    allowed_total = sum(row["allowed_cents"] for row in priced_rows.values()) if price_ready or reference_ready else prebooking_reference_pricing.total_for_verified_coverage(lines, priced_rows, benefits, verified and bool(plan) and network_participation.is_nmct_practice(practice_id))
    protection = review.get("billing_protection") or bound_protection(details, names, comparison, benefits)
    clearance = prebooking_collection.qmb_clearance(payload, benefits, comparison, service_date)
    if (not clearance and hets_protection.get("status") == "not_qmb" and hets_protection.get("service_date") == service_date
            and hets_protection.get("evidence_ids") and hets_protection.get("reference") and hets_protection.get("verified_at")
            and identity.patient_benefits_bound(comparison)
            and benefits.get("qmb_status") != "protected"):
        clearance = {"status": "not_qmb", "reference": hets_protection["reference"], "identity_binding": comparison["binding"],
                     "service_date": service_date, "source": hets_protection.get("source") or "CMS HETS", "verified_at": hets_protection["verified_at"]}
    assignment_evidence = str((context or {}).get("evidence_reference") or "")
    assigned = (medicare_ready and (context or {}).get("place_of_service") == "11"
                and assignment_evidence.upper().startswith("CMS-460:")
                and bool(assignment_evidence.partition(":")[2].strip()))
    collection = _prospective_collection(practice_id, payer["stediId"], benefits, comparison,
                                         price, lines, result.get("network_evidence"), ready, payer_name=payer["displayName"],
                                         billing_protection=clearance or protection,
                                         medicare_assignment=assigned, review=review, place_of_service=(context or {}).get("place_of_service"))
    from app.insurance import prebooking_aetna_snapshot
    snapshot_advance = (prebooking_aetna_snapshot.advance(practice_id, payer, payload, benefits, comparison,
        price, lines, context, details, review, service_date) if collection.get("amount_cents") is None else None)
    if snapshot_advance:
        collection = snapshot_advance
    contract_blocker = prebooking_collection.contract_blocker(result, benefits, comparison,
        practice_id, context or {}, details, service_date)
    operational_blocker = (prebooking_saved_financials.collection_hold(review)
                           or prebooking_collection.operational_blocker(benefits, price, collection) or contract_blocker)
    if (original_medicare and details.get("ecw_multiple_policies") and not benefits.get("resolved_secondary")
            and not (benefits.get("has_secondary") or benefits.get("reported_secondary_payer"))):
        operational_blocker = "eCW lists multiple active policies. ClinicForce could not establish coordination for this visit."
    if medicare_ready and not assigned and (benefits.get("deductible_remaining_cents") or 0) > 0:
        operational_blocker = "The remaining Part B deductible was returned. ClinicForce lacks applicable assignment evidence for an upfront amount."
    if original_medicare and not clearance and prebooking_collection.has_qmb_history(payload):
        operational_blocker = "The Medicare response includes QMB history and does not establish current clearance."
    secondary_share = None
    secondary_residuals = {}
    if (ready and coordination.get("mode") in {"standard_medigap", "verified_secondary_percentage"}
            and coordination.get("ordered") and (protection or {}).get("status") != "qmb"
            and benefits.get("qmb_status") != "protected"):
        secondary_residuals = {line_id: prebooking_secondary.residual_cents(row["calculation"], coordination)
                               for line_id, row in priced_rows.items()}
        residual = sum(secondary_residuals.values())
        if 0 <= residual <= totals[4]:
            secondary_share = totals[4] - residual
            collection["secondary_share_cents"] = secondary_share
            if not operational_blocker and type(collection.get("amount_cents")) is int:
                paid = (review.get("payments") or {}).get("amount_cents") or 0
                net_advance = max(0, residual - paid)
                if collection["amount_cents"] > 0 and net_advance <= collection["amount_cents"]:
                    basis = ("refundable_reference_advance" if collection.get("basis") == "refundable_reference_advance"
                             else "verified_secondary_share")
                    collection.update(amount_cents=net_advance, basis=basis, components=None,
                        reason="Verified secondary coverage pays the applicable share of the modeled primary patient responsibility.")
    cost_share_protected = prebooking_collection.payer_cost_share_protection(payload, benefits, comparison,
                                                                              service_date, provider["npi"])
    unresolved_protection = (prebooking_cash.public_program_reported(payload, product) and not original_medicare
                             and not clearance and not (protection or {}).get("status")
                             and benefits.get("qmb_status") != "protected" and not cost_share_protected)
    if unresolved_protection and type(collection.get("amount_cents")) is int and collection["amount_cents"] > 0:
        operational_blocker = operational_blocker or "The current public-program billing protection has not been verified."
    balance_billing = None
    if (not operational_blocker and out_of_network_ready and ready and collection.get("amount_cents") is not None
            and not prebooking_cash.public_program_reported(payload, product)
            and not cost_share_protected and not benefits.get("resolved_secondary") and not (protection or {}).get("status")
            and benefits.get("qmb_status") != "protected"):
        balance_billing = payer_allowance.verified_balance_billing(review, payer_allowance.quoted_rates(
            review, lines, payer_id=payer["stediId"], service_date=service_date, provider_npi=provider["npi"],
            place_of_service=context["place_of_service"], patient_binding=comparison.get("binding"),
            product_binding=payer_allowance.product_binding(product)), lines)
        if balance_billing is not None:
            paid = (review.get("payments") or {}).get("amount_cents") or 0
            if totals[4] + balance_billing <= 100_000_000:
                collection.update(amount_cents=max(0, totals[4] + balance_billing - paid),
                    balance_billing_cents=balance_billing)
        else:
            collection.update(basis="covered_oon_share",
                reason="This amount covers verified out-of-network cost sharing. Any additional charge requires separate documented visit-specific permission.")
    direct_zero = (not operational_blocker and collection.get("amount_cents") is None
                   and verified and network == "in_network" and not benefits.get("has_secondary")
                   and prebooking_collection.covered_zero_without_allowance(
                       payload, price, lines, service_date, (context or {}).get("place_of_service")))
    if direct_zero:
        collection.update(amount_cents=0, basis="out_of_pocket_limit",
            reason="The payer confirmed these services are covered and the applicable in-network out-of-pocket balance is exhausted.")
    medicare_advance = False
    if (part_b_active and context and network_participation.is_nmct_practice(practice_id)
            and not cost_share_protected and collection.get("amount_cents") is None
            and operational_blocker == "The payer reports another policy that can affect the patient balance."):
        from app.insurance.collection.medicare_verified_office import prospective_quote
        try:
            policy = prebooking_collection.configured_policy(practice_id, payer["stediId"])
            advance = prospective_quote(details, context, payer, provider, payload, service_date, lines,
                benefits, comparison, price, review, protection, policy)
        except (DatabaseError, RuntimeError):
            advance = None
        if advance and not prebooking_collection.contract_blocker(result, benefits, comparison,
                practice_id, context, details, service_date):
            collection, operational_blocker, medicare_advance = advance, None, True
            allowed_total = sum(row["allowed_cents"] for row in priced_rows.values())
    if operational_blocker:
        collection = _unresolved_collection()
    contract_gap = collection.get("_contract_gap")
    collection_gap = collection["reason"] if collection["amount_cents"] is None else ""
    if collection["amount_cents"] is None:
        advance_proof = collection.get("_evidence_advance")
        collection = {**_unresolved_collection(), **({"reason": collection_gap} if ready and not operational_blocker else {})}
        if advance_proof:
            collection["_evidence_advance"] = advance_proof
    priced_lines = []
    for selected in lines:
        row = priced_rows.get(selected["id"]) or {}
        allowed = row.get("allowed_cents")
        calculation = row.get("calculation") or {}
        patient_amount, plan_amount = calculation.get("patient_cents"), calculation.get("plan_cents")
        sourced = (verified and identity.patient_benefits_bound(comparison)
                   and network_participation.is_nmct_practice(practice_id)
                   and type(allowed) is int and allowed >= 0 and row.get("units") == selected["units"]
                   and (row.get("rate_resolution") or {}).get("status") == "RESOLVED"
                   and row.get("allowed_basis") in {"clinic_contract", "payer_fee_schedule",
                       "aetna_fee_schedule", "payer_out_of_network", "bcbstx_rate_fallback", "prior_contract_reference",
                       "medicare_fee_benchmark", "clinic_cash_schedule_reference", "tic_published_reference", "bcbstx_published_reference", "historical_adjudicated_reference"})
        reconciled_line = (sourced and all(type(amount) is int and amount >= 0 for amount in
                           (patient_amount, plan_amount)) and patient_amount + plan_amount == allowed)
        priced_lines.append({"code": selected["code"], "units": selected["units"],
                             "role": visit_estimate.clinical_group(selected["code"]),
                             "service_type": visit_estimate.service_type(selected["code"], {}),
                             "allowed_cents": allowed if price_ready or sourced or medicare_advance else None,
                             "patient_cents": patient_amount if (ready or reconciled_line) and not medicare_advance else None,
                             "rate_source": row.get("rate_source") if price_ready or sourced or medicare_advance else None,
                             "rate_basis": row.get("allowed_basis") if price_ready or sourced or medicare_advance else None,
                             "rate_scope_issue": row.get("rate_scope_issue") if sourced else None,
                             "benefits": _terms(row.get("benefits") or {} if verified or original_medicare else {"accumulator_evidence": (row.get("benefits") or {}).get("accumulator_evidence")}),
                             "issues": prebooking_benefit_review.display_line_issues(row, collection), "conditions": row.get("conditions") or []})
    blockers = []
    if not identity.patient_benefits_bound(comparison):
        blockers.append("Benefits did not match the entered member and patient. Check the card details and dependent selection before estimating collection.")
    if not plan and not original_medicare:
        blockers.append("The insurer did not identify one plan product for this person.")
    if not original_medicare and identity.patient_benefits_bound(comparison) and not verified and network == "unknown":
        if office_note := prebooking_reason.out_of_network_office_rows(price):
            blockers.append(office_note)
    if context and not verified and not original_medicare and identity.patient_benefits_bound(comparison):
        blockers.append("The payer response did not identify whether the requested NMCT provider is in network for this plan; no in-network clinic price was used.")
    elif not context:
        blockers.append("ClinicForce has no selected NMCT provider and office location for its contract-rate lookup.")
    if original_medicare:
        if not medicare_ready:
            blockers.append("The Original Medicare Part B estimate needs current applicable CMS benefits, matching Medicare fees, and resolution of any other payer or billing protection conflict.")
    elif not network_participation.is_nmct_practice(practice_id):
        blockers.append("Priced prebooking estimates currently support NMCT contracted plans only.")
    elif network == "out_of_network":
        if not out_of_network_ready:
            blockers.append(prebooking_collection.PUBLIC_NONCOVERAGE_BLOCKER if any((row.get("benefits") or {}).get("service_noncovered_public") for row in priced_rows.values()) else "This out-of-network visit has no member-bound payer allowance for every selected CPT; an in-network clinic fee is not an out-of-network allowance.")
    elif network != "in_network":
        blockers.append("The selected NMCT provider's network tier remains unconfirmed, so no insured clinic price was used.")
    elif not clinic_rates and allowed_total is None:
        blockers.append("ClinicForce has no matching NMCT contract or approved payer fee for every selected CPT on this plan, provider, office and date. The eligibility reply does not include the clinic's rates.")
    if price_ready:
        if not priced_lines_complete:
            blockers.append("The insurer did not return enough applicable benefit terms to calculate the patient share.")
        elif not reconciled:
            blockers.append("ClinicForce's selected service amounts did not add up to the visit total, so no patient share was shown.")
        elif price.get("complete") is not True:
            blockers.append("ClinicForce did not complete the selected service price calculation, so no patient share was shown.")
    issues = list(dict.fromkeys([*blockers, *prebooking_benefit_review.prospective_pricing_issues(
        result["issues"], payload, payer, benefits, comparison), *(price.get("service_issues") or []),
        *(reason for row in priced_lines for reason in row["issues"])]))
    if collection["amount_cents"] is None and not issues:
        collection["reason"] += " " + collection_gap
    office = priced_lines[0]["benefits"] if len(priced_lines) == 1 and priced_lines[0]["role"] == "visit" else {}
    if (collection["amount_cents"] is None and verified and network == "in_network"
            and office.get("copay_cents") is None and office.get("coinsurance_percent") in {"0", "0.0", "0.00"}
            and office.get("deductible_applicability") == "UNKNOWN"
            and office.get("deductible_remaining_cents") != 0 and office.get("deductible_annual_cents") != 0):
        collection["reason"] += " The insurer reports 0% office coinsurance but does not say whether the office visit is subject to the deductible."
    displayed_terms = _terms(benefits)
    if not verified and not original_medicare:
        displayed_terms = _terms({"accumulator_evidence": benefits.get("accumulator_evidence")})
    elif network == "out_of_network":
        displayed_terms = _terms(commercial.normalize_stedi_271(payload, "30", False, provider_out_of_network_verified=True,
            service_date=service_date, provider_npi=provider["npi"], place_of_service=(context or {}).get("place_of_service")))
    if verified and len(priced_lines) == 1 and priced_lines[0]["role"] == "visit":
        office_terms = priced_lines[0]["benefits"]
        if network == "out_of_network":
            displayed_terms = office_terms.copy()
        elif network == "in_network":
            for key, value in office_terms.items():
                if displayed_terms.get(key) is None and value is not None:
                    displayed_terms[key] = value
        if office_terms.get("oop_scope") == "family":
            displayed_terms.update({key: office_terms[key] for key in (
                "oop_scope", "oop_annual_cents", "oop_remaining_cents", "accumulator_evidence")})
    if secondary_share is not None:
        for selected, priced in zip(lines, priced_lines):
            priced["patient_cents"] = secondary_residuals[selected["id"]]
        totals = (*totals[:2], totals[2] + secondary_share, totals[3] + secondary_share,
                  totals[4] - secondary_share, totals[5] - secondary_share)
        price = {**price, "patient_min_cents": totals[4], "patient_max_cents": totals[5]}
    amount = collection["amount_cents"]
    gaps = [contract_gap] if contract_gap else []
    if unresolved_protection:
        gaps.append("billing_protection")
    if benefits.get("has_secondary") or benefits.get("reported_secondary_payer") or details.get("ecw_multiple_policies") and not benefits.get("resolved_secondary"):
        gaps.append("secondary_coverage")
    if any((row.get("benefits") or {}).get("diagnosis_unverified_ids") for row in priced_rows.values()):
        gaps.append("diagnosis_applicability")
    if amount is None and any(set((row.get("benefits") or {}).get("unresolved_limit_ids") or []) -
            set(((row.get("benefits") or {}).get("oop_nonbinding_floor") or {}).get("nonbinding_limit_ids") or [])
            for row in priced_rows.values()):
        gaps.append("service_coverage")
    if amount is None and operational_blocker:
        if benefits.get("has_secondary") or benefits.get("reported_secondary_payer") or details.get("ecw_multiple_policies"):
            gaps.append("secondary_coverage")
        elif "out-of-pocket" in operational_blocker or "out of pocket" in operational_blocker:
            gaps.append("out_of_pocket")
        elif "authorization" in operational_blocker or "referral" in operational_blocker:
            gaps.append("payer_requirements")
        elif "benefit limit" in operational_blocker:
            gaps.append("service_coverage")
        elif "QMB" in operational_blocker:
            gaps.append("billing_protection")
    if not direct_zero and (amount is None or not ready and not reference_ready):
        if not operational_blocker and ready and ("no approved policy" in collection_gap or "after the claim" in collection_gap):
            gaps.append("clinic_collection_policy")
        if not operational_blocker and ready and "Explanation of Estimate" in collection_gap:
            gaps.append("payer_cost_estimator")
        if not original_medicare and not plan:
            gaps.append("plan_product")
        if context and not verified and not original_medicare:
            gaps.append("provider_network")
        for row in priced_rows.values():
            terms = row.get("benefits") or {}
            reasons = " ".join(prebooking_benefit_review.material_line_issues(row, collection)).casefold()
            if "copay" in reasons or "coinsurance" in reasons:
                gaps.append("cost_sharing")
            if "deductible" in reasons:
                gaps.append("deductible")
            if "out-of-pocket" in reasons or "out of pocket" in reasons:
                gaps.append("out_of_pocket")
            if (row.get("rate_resolution") or {}).get("status") in {"RATE_UNAVAILABLE", "RATE_CONFLICT"}:
                gaps.append("payer_allowance" if network == "out_of_network" else "clinic_rate")
    if verified and network == "out_of_network" and any(row.get("allowed_basis") in reference_bases for row in priced_rows.values()):
        gaps.append("payer_allowance")  # Reference math cannot establish the actual OON allowance.
    snapshot_accepted = (snapshot_advance is not None and collection is snapshot_advance
                         and type(amount) is int and amount >= 0 and collection.get("basis") == "refundable_reference_advance"
                         and not operational_blocker and not unresolved_protection and not cost_share_protected)
    if snapshot_accepted:
        gaps = [gap for gap in gaps if gap not in {"out_of_pocket", "clinic_rate", "service_coverage"}]
    if not (ready or reference_ready or direct_zero or snapshot_accepted) and not gaps:
        gaps.append(prebooking_benefit_review.remaining_price_gap(benefits, collection, priced_rows))
    network_evidence = result.get("network_evidence") or {}
    if verified:
        confirmed_source = benefits.get("network_source")
        if not network_evidence.get("source") or network_evidence.get("decision") == "lacking_applicable_network_evidence":
            network_evidence = {**network_evidence, "source": confirmed_source,
                "decision": "confirmed_participating" if network == "in_network" else "confirmed_nonparticipating",
                "reason": ("Current clinic evidence confirms this provider participates for the member's plan."
                           if network == "in_network" else "Current evidence confirms nonparticipation for this provider and plan.")}
            if confirmed_source == "payer_participation_message":
                network_evidence["reason"] = "The payer confirmed the provider's participation status for this plan."
    secondary_evidence = ({key: coordination.get(key) for key in ("mode", "check_id", "evidence_ids", "rule_source", "percent", "plan")}
                          if benefits.get("resolved_secondary") else None)
    estimate = {"_pricing_scope": {"inputs": inputs, "source": source, "priced_rows": priced_rows, "review": review,
                                  "benefits": benefits, "comparison": comparison, "arrival_scenarios": price.get("_arrival_scenarios"), "payer_answer_scope": price.get("_payer_answer_scope"),
                                  "requirement_evidence": result.get("requirement_evidence")},
            "financial_gaps": list(dict.fromkeys(gaps)), "place_of_service": (context or {}).get("place_of_service"),
            "network_status": network if verified else "unknown",
            "secondary_evidence": secondary_evidence,
            "original_medicare": original_medicare,
            "cost_share_protected": cost_share_protected,
            "qmb_protected": benefits.get("qmb_status") == "protected" or (protection or {}).get("status") == "qmb",
            "deposit_protected": benefits.get("qmb_status") == "protected" or bool(benefits.get("has_secondary") or benefits.get("resolved_secondary")) or prebooking_cash.public_program_reported(payload, product),
            "network_evidence": network_evidence or None, "plan_name": plan or ("Original Medicare Part B" if part_b_active else "Original Medicare (Part B status unconfirmed)" if original_medicare else None), "plan_type": prebooking.plan_type(payload) if identity.patient_benefits_bound(comparison) else None,
            "benefits": displayed_terms, "lines": priced_lines,
            "allowed_total_cents": allowed_total,
            "plan_total_cents": totals[2] if ready or reference_ready else None,
            "patient_min_cents": 0 if direct_zero else price.get("patient_min_cents") if ready or reference_ready else None,
            "patient_max_cents": 0 if direct_zero else price.get("patient_max_cents") if ready or reference_ready else None,
            "collection": collection,
            "collection_blocker": operational_blocker,
            "estimate_status": "conditional" if snapshot_accepted or reference_ready or ready and (contract_gap == "clinic_rate" or price.get("conditional") or collection.get("basis") == "refundable_reference_advance" or "diagnosis_applicability" in gaps or original_medicare and not assigned) else "priced" if ready else "needs_review",
            "issues": prebooking_benefit_review.display_estimate_issues(issues, gaps)[:20]}
    prebooking_scenarios.project_conditional_range(estimate)
    if collection.get("amount_cents") is None:
        apply_independent_office_component(estimate, practice_id, details, context, payer, provider,
                                           payload, service_date, lines,
                                           provisional=prebooking.provisional_scope(details["reason"], details.get("planning_source")))
    return estimate
def apply_independent_office_component(estimate: dict, practice_id: str, details: dict, context: dict | None,
                                       payer: dict, provider: dict, payload: dict, service_date: str,
                                       lines: list[dict], *, provisional: bool, unresolved: set[str] | None = None) -> None:
    """Reuse the standalone office decision for a separately selected visit component."""
    estimate.pop("_independent_office", None)
    office = [line for line in lines if visit_estimate.clinical_group(line["code"]) == "visit"]
    reason = details.get("reason") or ""
    separate_office = len(office) == 1 and (office[0]["code"] in cpt_rules.planned_cpt_codes(reason)
                                           or cpt_rules.separate_office_requested(reason))
    if (not context or not estimate.get("_pricing_scope") or len(lines) <= 1 or len(office) != 1
            or office[0].get("units") != 1 or office[0].get("modifiers")
            or (estimate.get("collection") or {}).get("amount_cents") is not None
            or "98" in (unresolved or set()) or (provisional and not separate_office) or estimate.get("deposit_protected") or details.get("collection_blocker")
            or estimate.get("qmb_protected") or estimate.get("cost_share_protected")
            or estimate.get("collection_blocker") not in (None, "ClinicForce could not establish coverage for every planned service.",
                prebooking_collection.POTENTIAL_OOP_ZERO_BLOCKER, prebooking_collection.UNRESOLVED_SERVICE_LIMIT_BLOCKER)
            or set(estimate.get("financial_gaps") or []) & {"billing_protection", "secondary_coverage", "provider_network", "network_tier"}):
        return
    scoped = estimate.get("_pricing_scope") or {}
    try:
        component = _estimate_from_payer(practice_id, details, context, payer, provider, payload, service_date,
                                         office, component_review=scoped.get("review"))
    except (ValueError, TypeError, KeyError, AttributeError, IndexError, RuntimeError, DatabaseError):
        return
    if component.get("network_status") == "out_of_network" and not component.get("collection_blocker"):
        estimate["_independent_office"] = component
    collection = component["collection"]
    if (collection.get("basis") == "office_copay" and type(collection.get("amount_cents")) is int
            and collection["amount_cents"] > 0 and not component.get("collection_blocker")
            and not (provisional and component.get("network_status") != "in_network")):
        estimate["collection"] = {**collection, "basis": "independent_component",
            "reason": "Collect only the supported office-visit copay. Other planned service responsibility remains unresolved."}
        if provisional:
            estimate["collection"]["_provisional_office_copay"] = True
