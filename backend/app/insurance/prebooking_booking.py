"""Review scheduling prerequisites separately from financial collection."""

from app.insurance import cpt_rules, identity, prebooking_benefit_review, stedi_payers


def _status(status: str, *reasons: str) -> dict:
    return {"status": status, "reasons": list(dict.fromkeys(reasons))}


def _service_checks(selected: list[dict], scope: dict, network: str) -> list[str]:
    rows = scope.get("priced_rows") or {}
    verified_requirements = scope.get("requirement_evidence") or {}
    reasons = []
    authorization_codes = []
    authorization_contact = None
    for service in selected:
        code = service["code"]
        terms = (rows.get(service.get("id")) or {}).get("benefits") or {}
        coverage = terms.get("service_coverage_confirmed")
        if coverage is False:
            reasons.append(f"Resolve the reported coverage restriction for CPT {code}.")
        elif coverage is not True or terms.get("active") is not True or terms.get("service_date_matches") is False or any(
                terms.get(key) for key in ("source_errors", "coverage_dates_invalid", "coverage_status_conflict")):
            tier = "out-of-network " if network == "out_of_network" else ""
            reasons.append(f"Verify {tier}coverage for CPT {code} on the visit date.")
        for kind in ("referral", "authorization"):
            requirement = (terms.get("requirements") or {}).get(kind) or {}
            if requirement.get("cleared"):
                continue
            if (requirement.get("required") == "required" or requirement.get("payer_signal") == "required"
                    or requirement.get("status") in {"denied", "expired", "pending", "conflict"}):
                reasons.append(f"Confirm a current {kind} for CPT {code} before scheduling that service.")
            else:
                published = verified_requirements.get(kind) or {}
                if published.get("status") == "Not required" and published.get("sources"):
                    continue
                contact = next((source.get("provider_contact") for source in published.get("sources") or []
                                if source.get("provider_contact")), None)
                if (kind == "authorization" and cpt_rules.service_definition(code)["family"] == "office_consultation"
                        and code in (published.get("cleared_office_codes") or [])):
                    continue
                if (contact and kind == "authorization" and published.get("member_specific_check")
                        and code in cpt_rules.NCS_CODES | cpt_rules.EMG_ADD_ONS):
                    authorization_contact = contact
                    authorization_codes.append(code)
                else:
                    reasons.append(f"Verify whether CPT {code} requires {kind}.")
    if authorization_codes:
        codes = " and ".join(authorization_codes)
        reasons.append(f"BCBSTX PPO Provider Services at {authorization_contact} can confirm the remaining authorization question. "
                       f"Ask whether prior authorization is required for CPT {codes} at this office on the planned date.")
    return reasons


def assess(result: dict, scope: dict, payment_preference: str, selected: list[dict],
           payload: dict, service_date: str) -> dict:
    """Use only eligibility and service prerequisites. Pricing gaps are independent."""
    scheduling = result.get("medicare_scheduling") or {}
    advantage = scheduling.get("medicare_advantage") or {}
    secondary = scheduling.get("medicare_secondary") or {}
    if scheduling.get("status") == "do_not_schedule" or advantage.get("network_status") == "out_of_network":
        return _status("do_not_schedule", "The Medicare coverage card explains the scheduling restriction.")
    diagnostic_plan = cpt_rules.diagnostic_scenario(selected)
    if not selected or result.get("planning_provisional") and not diagnostic_plan:
        return _status("verification_required", "Confirm the services planned for this visit.")
    if payment_preference == "self_pay":
        if (result.get("collection") or {}).get("basis") == "clinic_self_pay":
            return _status("ready", "The patient elected self-pay and the approved quote covers the planned services.")
        return _status("verification_required", "Confirm the clinic can accept self-pay for these services and provide the approved quote.")
    coverage = (result.get("coverage") or {}).get("status")
    if coverage == "inactive_today":
        return _status("do_not_schedule", "This policy is inactive for the visit date. Verify current coverage or an eligible payment option first.")
    if coverage != "active_today":
        return _status("verification_required", "Verify the patient’s active coverage for the visit date.")
    if not identity.patient_benefits_bound(scope.get("comparison") or {}):
        return _status("verification_required", "Match the patient and member policy to the payer’s response.")

    if prebooking_benefit_review.public_noncoverage({**result, "_pricing_scope": scope}):
        return _status("do_not_schedule", "The plan excludes routine out-of-network coverage for these services. Confirm a payer-authorized exception or an explicit self-pay election before booking.")
    source = scope.get("source") or {}
    benefits = scope.get("benefits") or {}
    network = result.get("network_status") or "unknown"
    original_medicare = result.get("original_medicare") is True
    reasons = []
    if not (source.get("rendering_provider") or {}).get("npi") or not source.get("location_id"):
        reasons.append("Verify the provider and office for the selected visit date.")
    if original_medicare:
        if not stedi_payers.active_part_b_271(payload, service_date):
            reasons.append("Verify active Original Medicare Part B coverage on the visit date.")
        if secondary:
            reasons.append("Confirm coverage, referral and authorization for these services with the primary plan.")
            return _status("verification_required", *reasons)
    else:
        if not source.get("payer_plan_bound") and not advantage.get("can_confirm"):
            reasons.append("Identify the patient’s exact insurance product.")
        if network == "unknown" and not advantage.get("can_confirm"):
            reasons.append("Verify provider participation for this plan and location.")
    if secondary and secondary.get("primary_network_status") == "out_of_network":
        reasons.append("Resolve the primary plan’s network participation before confirming insurance.")
    if not secondary and (benefits.get("has_secondary") or benefits.get("reported_secondary_payer")):
        reasons.append("Confirm which plan must be billed first for these services.")
    reasons.extend(_service_checks(selected, scope, network))
    if "payer_requirements" in (result.get("financial_gaps") or []) and not any(
            "referral" in reason or "authorization" in reason for reason in reasons):
        reasons.append("Verify the applicable clinic or payer referral and authorization requirements.")
    if reasons:
        return _status("verification_required", *reasons)
    if network == "out_of_network":
        return _status("ready", "Out-of-network coverage and service requirements were verified for this visit.")
    return _status("ready", "The coverage and service requirements checked for this visit are satisfied.")
