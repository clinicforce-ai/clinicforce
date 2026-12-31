"""Review scheduling prerequisites separately from financial collection."""

from psycopg import Error as DatabaseError

from app.core import staff_store
from app.insurance import (commercial_store, contract_requirements, cpt_rules, identity,
                            network_participation, prebooking_benefit_review, stedi_payers)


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
            published = verified_requirements.get(kind) or {}
            if published.get("status") == "Verification required" or published.get("procedure_specific") is True:
                scoped = next((item for item in verified_requirements.get("procedures") or []
                               if item.get("id") == (service.get("id") or code) and item.get("code") == code), {})
                if scoped and (published.get("procedure_specific") or scoped[kind].get("status") in {"Required", "Not required"}):
                    published = scoped[kind]
            if kind == "referral" and published.get("referral_obtained") == "YES":
                continue
            if (requirement.get("required") == "required" or requirement.get("payer_signal") == "required"
                    or terms.get(kind + "_signal") == "required"
                    or published.get("status") == "Required" and published.get("approval_status") != "Verified"
                    or requirement.get("status") in {"denied", "expired", "pending", "conflict"}):
                reasons.append(f"Confirm a current {kind} for CPT {code} before scheduling that service.")
            else:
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


def contract_blocker(result: dict, benefits: dict, comparison: dict, practice_id: str,
                     provider: dict, source: dict, day: str, *, collection: dict | None = None) -> str | None:
    """Apply structured, clinic-scoped procedure rules before authorizing collection."""
    product = benefits.get("plan_details") or {}
    if (not product.get("names") or not identity.patient_benefits_bound(comparison)
            or not network_participation.verified_in_network(benefits) or not provider.get("place_of_service")):
        return None
    network = result.get("network_evidence") or {}
    try:
        stored = commercial_store.list_cpt_requirements(practice_id)
        document = staff_store.get_library(network["document_id"], practice_id) if network.get("document_id") else None
        context = {"stored_rules": stored, "service_date": day, "payer_verified": True,
                   "payer_names": [result["payer"], (result.get("stedi_payer") or {}).get("id")],
                   "plans": product["names"], "network": network.get("network_name"),
                   "rendering_npi": provider.get("rendering_npi"), "billing_npi": provider.get("billing_npi"),
                   "tin": provider.get("tin"), "group_number": product.get("group_number"),
                   "plan_number": product.get("plan_number"), "member_id": source.get("member_id"),
                   "location_id": provider.get("location_id"), "pos": provider["place_of_service"]}
        requirements = contract_requirements.evaluate(
            {**result, "benefits": benefits, "identity": comparison, "benefit_source": "Stedi"},
            context, [document] if document else [], include_procedures=len(result.get('codes') or []) > 1)
    except (ValueError, TypeError, KeyError, RuntimeError, DatabaseError):
        return None
    from app.insurance.requirements.uhc_texas import prospective_ppo_office
    if network_participation.is_nmct_practice(practice_id):
        prospective_ppo_office({**result, "identity": comparison}, benefits, context, requirements)
    result["requirement_evidence"] = requirements
    authorization, referral = requirements["authorization"], requirements["referral"]
    if authorization["status"] == "Required" and authorization.get("approval_status") != "Verified":
        return "The applicable clinic or payer rule requires prior authorization for this planned service."
    if referral["status"] == "Required" and referral.get("referral_obtained") != "YES":
        if (collection and collection.get("basis") == "office_copay" and collection.get("amount_cents", 0)
                and referral.get("referral_obtained") in {None, "UNKNOWN", "NO"}):
            return None
        return "The applicable clinic or payer rule requires a referral for this planned service."
    return None
