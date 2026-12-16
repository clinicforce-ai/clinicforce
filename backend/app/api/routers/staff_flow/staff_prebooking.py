"""Staff-only eligibility screening before a clinic patient or eCW visit exists."""
from __future__ import annotations

import os
import re
from datetime import date, datetime, timedelta, timezone

import httpx
from fastapi import HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from app.api.routers import staff as _staff
from app.api.schemas.staff import (PrebookingEligibility, PrebookingOptions, PrebookingResult,
                                   PrebookingPlanRequest, PrebookingEstimateRequest,
                                   PrebookingPlanResponse, PrebookingContextsResponse,
                                   PrebookingEstimateResponse)
from app.core import clinic_store
from app.insurance import (commercial, commercial_store, cpt_suggester, identity, provider_specialty,
                           network_participation, payer_allowance, payer_fees, prebooking, prebooking_cash, prebooking_reason, prebooking_unavailable,
                           prebooking_payer_selection, stedi, stedi_financial,
                           stedi_payers, visit_estimate)
from app.insurance.prebooking_collection import _terms, _unresolved_collection, _prospective_collection
from app.insurance.prebooking_bootstrap import today as _today, contexts as _contexts, configuration as _configuration, plan as _plan
from app.api.routers.staff_flow.staff_prebooking_protection import bound_protection
from app.insurance.stedi_benefits.payer_order import (reported_medicare_part_b_secondary,
                                                     reported_secondary_payer)
from app.api.routers.commercial_flow.commercial_previsit_medicare import apply_part_b_met_deductible
router = _staff.router
@router.get("/prebooking-eligibility/options", response_model=PrebookingOptions, description="Search Stedi's current medical payer directory, including exact administrators whose eligibility route is unsupported. Unsupported options carry eligibility_support=NOT_SUPPORTED so the estimate route never submits a patient 270 to them. Staff select the exact insurer; no patient or appointment is created.")
async def prebooking_options(request: Request, query: str = Query(min_length=2, max_length=100)):
    staff = await _staff.require_staff(request)
    api_key = stedi_financial.credentials(staff["practice_id"])
    if not api_key:
        raise HTTPException(503, "The clinic's Stedi credential is not configured.")
    try:
        payers = await stedi_payers.payer_suggestions(query, api_key)
    except (httpx.HTTPError, ValueError, TypeError):
        raise HTTPException(503, "Insurance companies are temporarily unavailable.") from None
    return JSONResponse({"payers": payers}, headers=_staff.NO_STORE)
@router.post("/prebooking-eligibility/check", response_model=PrebookingResult, description="Check today's general medical coverage (STC 30) through Stedi using prospective patient name, birth date, selected insurer and optional member ID. The clinic's saved name and NPI supply the provider identity. Returns active_today, inactive_today, payer_rejected with an actionable payer error when available, or needs_review when the response is indeterminate. No patient, intake, case, appointment, or saved eligibility result is created; repeat the check after booking for the visit date.")
async def prebooking_check(value: PrebookingEligibility, request: Request):
    staff = await _staff.require_staff(request)
    if (os.getenv("STEDI_EXECUTION_MODE", "off") != "commercial_pilot"
            or os.getenv("STEDI_LIVE_ELIGIBILITY_ENABLED", "false").lower() != "true"):
        raise HTTPException(503, "Live Stedi eligibility is not enabled for this clinic deployment.")
    api_key = stedi_financial.credentials(staff["practice_id"])
    if not api_key:
        raise HTTPException(503, "The clinic's Stedi credential is not configured.")
    today = _today()
    provider = await run_in_threadpool(clinic_store.get_for_practice, staff["practice_id"], staff["practice_name"])
    if not clinic_store.valid_npi(str(provider.get("npi") or "")) or not provider.get("name"):
        raise HTTPException(503, "The clinic needs a valid saved NPI and name before checking coverage.")
    try:
        payer = await stedi_payers.search_payer("", [value.payer_id], api_key)
    except (httpx.HTTPError, ValueError, TypeError):
        raise HTTPException(503, "The insurance company could not be verified right now.") from None
    if not payer or payer.get("stediId") != value.payer_id:
        raise HTTPException(422, "Choose an insurance company from the search results.")
    if stedi_payers.enrollment_required(payer) and not await stedi_payers.eligibility_enrolled(value.payer_id, provider["npi"], api_key):
        raise HTTPException(503, stedi_payers.enrollment_error(payer))
    details = value.model_dump(mode="json")
    body = prebooking.request_body(details, payer, provider)
    response = await stedi.Client(stedi.Settings("production", api_key)).check(body)
    checked_at = datetime.now(timezone.utc).isoformat()
    payload = response.get("payload") if isinstance(response.get("payload"), dict) else {}
    check_id = payload.get("id") if isinstance(payload.get("id"), str) and re.fullmatch(r"ec_[A-Za-z0-9-]{1,80}", payload["id"]) else None
    interpretable = (response.get("outcome") == "complete" or response.get("outcome") == "payer_error"
                     and bool(commercial.eligibility_errors(payload)))
    result = (prebooking.evaluate(payload, details, today) if interpretable
              else {"status": "needs_review", "coverage_start": None, "coverage_end": None,
                    "message": "The payer check was not completed. Review Stedi activity before sending another inquiry."})
    return JSONResponse({**result, "checked_at": checked_at, "checked_on": today,
                         "payer": payer["displayName"], "check_id": check_id}, headers=_staff.NO_STORE)
@router.get("/prebooking-estimate/contexts", response_model=PrebookingContextsResponse, description="List this clinic's configured provider/location choices for an unsaved prospective estimate. A listed context does not establish participation in a patient's plan.")
async def prebooking_estimate_contexts(request: Request):
    staff = await _staff.require_staff(request)
    choices = await run_in_threadpool(_contexts, staff["practice_id"])
    return JSONResponse({"contexts": choices}, headers=_staff.NO_STORE)
@router.post("/prebooking-estimate/plan", response_model=PrebookingPlanResponse, description="Build an unsaved automatic service plan from the visit reason. ClinicForce derives a provisional EMG/NCS scenario after using explicit codes, stated study count and documented needle scope; Bedrock asks a front-desk question only about a still-missing clinical planning fact, never about payer or rate facts; a blank reason asks what service is planned before any payer check. For office-visit reasons, NMCT new-patient planning defaults to CPT 99204 and offers active-policy 99203–99205 as single-choice alternatives; returning-patient planning defaults to 99213. Other clinics retain their current office choices. One clinic-authorized NCS level and an appropriate needle add-on start selected for an EMG plan; explicit planned CPTs take precedence. Tentative or past testing does not start a diagnostic plan, and retired CPT 99201 stays excluded. If Bedrock fails, a labeled clinic EMG scenario or a plain-language service question remains available. The response includes planning source, assumptions, question and suggested units. Its NCS alternatives support the shared study-count slider. This makes no Stedi request and creates no patient, case or appointment. A planning code is not a diagnosis, order, final billed level or price.")
async def prebooking_estimate_plan(value: PrebookingPlanRequest, request: Request):
    staff = await _staff.require_staff(request)
    return JSONResponse(await run_in_threadpool(_plan, value.reason, value.visit_type, staff['practice_id']), headers=_staff.NO_STORE)
def _estimate_from_payer(practice_id: str, details: dict, context: dict | None, payer: dict,
                         provider: dict, payload: dict, service_date: str, lines: list[dict]) -> dict:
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
    if original_medicare and identity.patient_benefits_bound(comparison):
        apply_part_b_met_deductible(payload, service_date, benefits)
        if secondary := reported_secondary_payer(payload, service_date):
            benefits["reported_secondary_payer"] = secondary
            benefits["has_secondary"] = True
        if part_b_secondary := reported_medicare_part_b_secondary(payload, service_date):
            benefits["medicare_part_b_secondary"] = part_b_secondary
            benefits["has_secondary"] = True
    if ((not context or context["rendering_npi"] != provider["npi"])
            and benefits.get("network_source") == "payer_participation_message"):
        benefits["network_status"] = "unknown"
        benefits["network_source"] = None
    product = benefits.get("plan_details") or {}
    names = payer_fees.fee_schedule_products(payer["displayName"], product)
    protection = bound_protection(details, names, comparison, benefits)
    plan = names[0] if len(names) == 1 else ""
    source = {"prebooking": True,
              "billing_provider": {"npi": (context or {}).get("billing_npi"),
                                   "tin": (context or {}).get("tin")},
              "rendering_provider": {"npi": (context or {}).get("rendering_npi"),
                                     "roles": provider.get("roles") or []},
              "location_id": (context or {}).get("location_id"),
              "plan": plan, "payer_plan_names": names,
              "payer_plan_bound": bool(plan and identity.patient_benefits_bound(comparison)),
              "payer_network_names": product.get("network_names") or [],
              "payer_verification_party": product.get("verification_payer")}
    inputs = {"reason": details["reason"], "visit_type": details["visit_type"],
              "service_date": service_date, "place_of_service": (context or {}).get("place_of_service"),
              "rendering_provider": {"npi": (context or {}).get("rendering_npi")},
              "lines": [], "payer_id": payer["stediId"]}
    result = {"payer": payer["displayName"],
              "stedi_payer": {"id": payer["stediId"], "name": payer["displayName"]},
              "plan_details": {"stedi": commercial.plan_details(payload)},
              "codes": lines, "issues": []}
    commercial_estimator._attach_previsit_pricing(result, practice_id, inputs, source, payer["stediId"], benefits,
        payload=payload, review={"selected_ids": [row["id"] for row in lines]})
    price = result.get("price_range") or {}
    network = benefits.get("network_status") or "unknown"
    verified = bool(context) and identity.patient_benefits_bound(comparison) and (network_participation.verified_in_network(benefits)
                                  or network_participation.verified_out_of_network(benefits))
    priced_rows = {row["code"]: row for row in price.get("lines") or []}
    clinic_rates = len(priced_rows) == len(lines) and all(
        (row := priced_rows.get(selected["code"]))
        and row.get("units") == selected["units"]
        and row.get("allowed_basis") in {"clinic_contract", "payer_fee_schedule", "aetna_fee_schedule"}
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
                 (row := priced_rows.get(selected["code"]))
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
             and not benefits.get("medicare_part_b_secondary")
             and not any(benefits.get(key) for key in ("source_errors", "coverage_status_conflict",
                                                    "coverage_dates_invalid", "historical_only"))
             and len(lines) == 1 and lines[0]["units"] == 1
             and visit_estimate.clinical_group(lines[0]["code"]) == "visit"
             and len(priced_rows) == 1 and all(
                 row.get("allowed_basis") == "medicare_fee_schedule"
                 and (row.get("rate_resolution") or {}).get("status") == "RESOLVED"
                 and type(row.get("allowed_cents")) is int and row["allowed_cents"] > 0
                 for row in priced_rows.values()))
    price_ready = contract_ready or out_of_network_ready or medicare_ready
    ready = price_ready and reconciled and price.get("complete") is True
    allowed_total = sum(row["allowed_cents"] for row in priced_rows.values()) if price_ready else None
    collection = _prospective_collection(practice_id, payer["stediId"], benefits, comparison,
                                         price, lines, result.get("network_evidence"), ready, payer_name=payer["displayName"],
                                         billing_protection=protection)
    collection_gap = collection["reason"] if collection["amount_cents"] is None else ""
    if collection["amount_cents"] is None:
        collection = _unresolved_collection()
    priced_lines = []
    for selected in lines:
        row = priced_rows.get(selected["code"]) or {}
        priced_lines.append({"code": selected["code"], "units": selected["units"],
                             "role": visit_estimate.clinical_group(selected["code"]),
                             "service_type": visit_estimate.service_type(selected["code"], {}),
                             "allowed_cents": row.get("allowed_cents") if price_ready else None,
                             "patient_cents": (row.get("calculation") or {}).get("patient_cents") if ready else None,
                             "rate_source": row.get("rate_source") if price_ready else None,
                             "benefits": _terms(row.get("benefits") or {}),
                             "issues": row.get("issues") or [], "conditions": row.get("conditions") or []})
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
            blockers.append("The Original Medicare Part B office estimate needs a current CMS benefit, one matching clinic Medicare fee, and no other payer or billing protection conflict.")
    elif not network_participation.is_nmct_practice(practice_id):
        blockers.append("Priced prebooking estimates currently support NMCT contracted plans only.")
    elif network == "out_of_network":
        if not out_of_network_ready:
            blockers.append("This out-of-network visit has no member-bound payer allowance for every selected CPT; an in-network clinic fee is not an out-of-network allowance.")
    elif network != "in_network":
        blockers.append("The selected NMCT provider's network tier remains unconfirmed, so no insured clinic price was used.")
    elif not clinic_rates:
        blockers.append("ClinicForce has no matching NMCT contract or approved payer fee for every selected CPT on this plan, provider, office and date. The eligibility reply does not include the clinic's rates.")
    if price_ready:
        if not priced_lines_complete:
            blockers.append("The insurer did not return enough applicable benefit terms to calculate the patient share.")
        elif not reconciled:
            blockers.append("ClinicForce's selected service amounts did not add up to the visit total, so no patient share was shown.")
        elif price.get("complete") is not True:
            blockers.append("ClinicForce did not complete the selected service price calculation, so no patient share was shown.")
    issues = list(dict.fromkeys([*blockers, *result["issues"], *(price.get("service_issues") or []),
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
    if (verified and network == "in_network" and identity.patient_benefits_bound(comparison)
            and len(priced_lines) == 1 and priced_lines[0]["role"] == "visit"):
        # General STC 30 can contain coverage while office STC 98 carries terms.
        office_terms = priced_lines[0]["benefits"]
        for key, value in office_terms.items():
            if displayed_terms.get(key) is None and value is not None:
                displayed_terms[key] = value
    return {"network_status": network if verified else "unknown",
            "original_medicare": original_medicare,
            "qmb_protected": benefits.get("qmb_status") == "protected" or protection.get("status") == "qmb",
            "deposit_protected": benefits.get("qmb_status") == "protected" or bool(benefits.get("has_secondary")) or prebooking_cash.public_program_reported(payload, product),
            "network_evidence": result.get("network_evidence"), "plan_name": plan or ("Original Medicare Part B" if part_b_active else "Original Medicare (Part B status unconfirmed)" if original_medicare else None), "plan_type": prebooking.plan_type(payload) if identity.patient_benefits_bound(comparison) else None,
            "benefits": displayed_terms, "lines": priced_lines,
            "allowed_total_cents": allowed_total,
            "plan_total_cents": totals[2] if ready else None,
            "patient_min_cents": price.get("patient_min_cents") if ready else None,
            "patient_max_cents": price.get("patient_max_cents") if ready else None,
            "collection": collection,
            "estimate_status": "conditional" if ready and price.get("conditional") else "priced" if ready else "needs_review",
            "issues": issues[:20]}
@router.post("/prebooking-estimate/check", response_model=PrebookingEstimateResponse, description="Run an unsaved Stedi 270/271 check for the selected automatic service scenario. A planned EMG/NCS reason cannot be checked as office-only; provisional testing extent cannot authorize collection. Changed services require a new service-appropriate payer check. Birth date is required; member ID is optional for a named clinic deposit, and a member-bound insured estimate needs a member ID returned by the payer or Stedi discovery. The initial prebooking form requires patient birth date, member ID and a selected Stedi insurer; it sends no patient names. The separate recovery step can retry with a caller-confirmed name and run Insurance Discovery when this inquiry does not bind one patient. The response exposes payer registration details only after exact member ID and birth-date binding; payer email is optional and often absent. With no routed insurer, this endpoint makes no patient 270 and can return only a separately labeled clinic deposit for an entered patient name. If the payer accepts those fields, an exact member ID and birth-date match to one returned person fills both names before benefit binding; ambiguous or rejected replies do not fill names. Some payers require both names and will reject a shorter request. The selected rendering NPI is sent for commercial requests; Original Medicare uses the clinic billing NPI required for CMS HETS enrollment. The provider request omits an organization name so Stedi can resolve it from NPPES. Payer AAA rejection codes return payer_rejected with the card field to correct, before identity matching or pricing. A payer-returned dependent can bind to the entered patient without eCW when the dependent name, birth date and full member ID match; the returned subscriber and relationship then supply the pricing identity. An active member-bound out-of-state Blue plan can use NMCT's signed Texas BlueCard agreement, exact provider/location scope and local contracted rates when the home payer has no clinic estimator connection. A signed, scoped NMCT Blue agreement can map a member-bound generic PPO medical label to the clinic plan for contract rate lookup; a specific payer product still needs its own mapping. NMCT's dated database product roster can establish clinic-attested in-network participation when the identified active member product, insurer, selected provider and office match; a contrary provider-specific statement or scoped exclusion remains a conflict. An exact same-name verified provider network can select its existing rate profile; the roster itself does not supply a CPT rate or positive collection amount. A hash-verified signed group agreement can stand in for a missing direct profile document link only when its provider, network, plan, location and date exactly match the rate scope. An active STC 98 office status and explicit office cost-sharing rows already returned in the member-bound STC 30 reply are reused without a redundant second inquiry. The selected rendering NPI is matched to its current NPPES specialty when available, so specialist office rows are separated from primary care, radiology, rehabilitation and telehealth terms. STC 98 office terms are shown when STC 30 reports coverage but no financial terms. Out-of-network office cost-sharing rows are named when provider participation is unverified, but the rows do not establish that provider tier. Return coverage, the active general-medical payer-reported PPO/HMO/EPO/POS plan type when unambiguous, payer terms and the matched patient address when available; plan type never proves provider participation; report member network unknown and prioritize card correction when the payer response does not bind the entered member and patient; provide the NMCT contract-allowed visit cost and per-service rate sources when member, plan, provider, service and in-network contract rates match. A verified out-of-network tier with one sourced member- and product-bound payer allowance per selected CPT can show its reconciled allowed and patient totals before booking; a separately labeled clinic-approved refundable deposit may still provide an arrival amount when an exact active cash price exists. Estimated patient and plan shares require complete benefit calculations and reconciled totals; they remain null if unknown. A positive prospective collection amount can use a complete, reconciled, member-bound in-network clinic-contract, approved payer-fee-schedule or clinic-approved Aetna fee-schedule calculation without a separate payer policy record. A family-level office cost-share row may apply when no individual row for the same service and network tier supersedes it; a positive in-network family out-of-pocket balance can cap that share when the same plan reports a zero combined individual limit and a positive annual family maximum. Identical UHC in-network BY coinsurance rows that differ only by the HIGHEST BENEFIT tier annotation are treated as one term; a zero-dollar additional-covered-per-occurrence annotation alone does not cap a priced office visit. A current CMS Part B office response can instead use a dated approved Medicare fee for one selected E/M CPT, explicit Part B coverage, matched identity, complete 20% coinsurance and met deductible evidence, with no secondary payer or conflicting member protection; Part A-only status does not authorize collection. An approved payer policy still controls its configured route; one uniquely sourced, patient-bound, in-network specialist office copay can be used without a full contract rate or payer-specific policy record when the strict NMCT office-benefit rule and independent summary pass. For Aetna Open Access MC, a distinct Teladoc virtual exclusion does not inactivate the POS 11 specialist office benefit; one sourced family-level office copay can be an advance without a CPT rate when the payer confirms the submitted provider participates and the office benefit, deductible, coinsurance, out-of-pocket and billing checks agree. Other products or unconfirmed provider participation remain unresolved. A completed estimate returns a supported amount to collect at the visit or null with a specific review action; unknown insured liability is never represented as $0. Insured patient and plan shares remain null when unverified. If clinic provider or network configuration lookup fails, insured liability remains unverified and a supported clinic deposit or an undetermined amount returns. A payer with an exact Stedi directory NOT_SUPPORTED medical eligibility status receives no patient 270; under the clinic-approved policy, dated cash and clinic fee references can support a refundable deposit for every selected service while insured liability remains unverified. NMCT legacy and registered staff practice IDs use their own active cash schedule first and the other NMCT alias only when no schedule exists for the account key. Medicare Advantage and other-payer evidence with unresolved billing protection returns an undetermined amount; confirmed QMB protection returns $0. The prebooking form uses explicit member-bound QMB evidence from Stedi when present; absent QMB evidence keeps a Medicare Advantage copay conditional and does not authorize collection. For exactly one active, bound, verified in-network office E/M with a $0 remaining in-network out-of-pocket balance and no conflicting office benefit, ClinicForce can show a $0 upfront deferral when the insured allowance is missing; this does not verify final claim liability. A conflicting office out-of-pocket row blocks the narrow confirmed-OOP zero rule; missing benefit or fee evidence returns an undetermined amount when no supported deposit applies. A rejected payer check never proves inactive coverage or zero insured liability. The no-store response includes matched payer identity only when verified. When the payer did not return a name and none was entered, the collection amount stays null until identity is supplied. Unknown insured visit-price and liability values remain null. Rejections and missing or conflicting payer terms include a specific reason or a labeled AI inference from deidentified response signals, including whether relevant cost-sharing rows were present. Future-date checks can be unsupported by a payer and never fall back silently to today. No patient, case or appointment is created; recheck after booking.")
async def prebooking_estimate_check(value: PrebookingEstimateRequest, request: Request):
    staff = await _staff.require_staff(request)
    if value.billing_protection and staff["role"] != "admin":
        raise HTTPException(403, "Only a clinic administrator can verify Medicare billing protection.")
    details = value.model_dump(mode="json")
    planning_provisional = prebooking.provisional_scope(details['reason'], value.planning_source)
    try:
        lines = prebooking.validate_services(details["selected_services"], details["visit_type"], details["reason"])
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    today = _today()
    service_date = details.get("service_date") or today
    if not date.fromisoformat(today) <= date.fromisoformat(service_date) <= date.fromisoformat(today) + timedelta(days=365):
        raise HTTPException(422, "Choose a prospective service date within one year.")
    fallback_payer = {"stediId": value.payer_id,
                      "displayName": value.insurer_text.strip() or value.payer_id or "No insurer entered"}
    async def unavailable(message: str, payer: dict | None = None,
                          support: str | None = None) -> JSONResponse:
        answer = await run_in_threadpool(prebooking_unavailable.result,
            staff["practice_id"], details, payer or fallback_payer, service_date, lines, message, support, planning_provisional)
        return JSONResponse(answer, headers=_staff.NO_STORE)

    if not value.payer_id and not value.insurer_text.strip():
        return await unavailable("No insurer was identified for this named prospective patient. This is a refundable clinic deposit, not verified coverage or insured liability.")
    config = await run_in_threadpool(_configuration, staff["practice_id"], staff["practice_name"])
    if config is None:
        return await unavailable("The clinic provider or network configuration is unavailable; insured liability is unverified.")
    clinic, contexts = config
    context = next((row for row in contexts if isinstance(row, dict) and row.get("id") == details.get("network_context_id")
                    and row.get("status") == "verified"), None)
    if details.get("network_context_id") and not context:
        raise HTTPException(422, "Choose a current clinic provider and location.")
    if (os.getenv("STEDI_EXECUTION_MODE", "off") != "commercial_pilot"
            or os.getenv("STEDI_LIVE_ELIGIBILITY_ENABLED", "false").lower() != "true"):
        return await unavailable("Live Stedi eligibility is disabled; coverage and insured liability are unverified.")
    try:
        api_key = stedi_financial.credentials(staff["practice_id"])
    except Exception:
        api_key = None
    if not api_key:
        return await unavailable("The clinic's Stedi credential is unavailable; coverage and insured liability are unverified.")
    try:
        payer = await prebooking_payer_selection.resolve(value.payer_id, value.insurer_text,
            value.payer_eligibility_support, api_key)
    except (httpx.HTTPError, ValueError, TypeError):
        return await unavailable("The Stedi payer directory is unavailable; coverage and insured liability are unverified.")
    if not payer or value.payer_id and payer.get("stediId") != value.payer_id:
        return await unavailable("The entered insurer could not be matched to one Stedi medical payer; coverage and insured liability are unverified.")
    if (payer.get("transactionSupport") or {}).get("eligibilityCheck") == "NOT_SUPPORTED":
        return JSONResponse(await run_in_threadpool(prebooking_unavailable.result, staff["practice_id"], details, payer, service_date,
                            lines, None, "NOT_SUPPORTED", planning_provisional), headers=_staff.NO_STORE)
    # CMS HETS uses the billing NPI; commercial inquiries use the rendering NPI.
    provider_npi = ((context or {}).get("billing_npi") or clinic.get("npi")) if stedi_payers.original_medicare_route(payer) else ((context or {}).get("rendering_npi") or clinic.get("npi"))
    provider = {"npi": provider_npi}
    if not clinic_store.valid_npi(str(provider.get("npi") or "")):
        return await unavailable("The clinic provider NPI is unavailable; coverage and insured liability are unverified.", payer)
    try:
        if stedi_payers.enrollment_required(payer) and not await stedi_payers.eligibility_enrolled(payer["stediId"], provider["npi"], api_key):
            return await unavailable(stedi_payers.enrollment_error(payer), payer)
    except (httpx.HTTPError, ValueError, TypeError):
        return await unavailable("Stedi enrollment status could not be confirmed; coverage and insured liability are unverified.", payer)
    client = stedi.Client(stedi.Settings("production", api_key))
    inquiry_date = service_date if service_date != today else None
    try:
        response = await client.check(prebooking.request_body(details, payer, provider, service_date=inquiry_date))
    except (httpx.HTTPError, ValueError, TypeError):
        return await unavailable("The Stedi eligibility request did not complete; coverage and insured liability are unverified.", payer)
    checked_at = datetime.now(timezone.utc).isoformat()
    payload = response.get("payload") if isinstance(response.get("payload"), dict) else {}
    check_ids = [payload["id"]] if isinstance(payload.get("id"), str) and re.fullmatch(r"ec_[A-Za-z0-9-]{1,80}", payload["id"]) else []
    if response.get("outcome") == "complete":
        details = prebooking.fill_payer_name(payload, details)
    interpretable = (response.get("outcome") == "complete" or response.get("outcome") == "payer_error"
                     and bool(commercial.eligibility_errors(payload)))
    coverage = (prebooking.evaluate(payload, details, service_date) if interpretable
                else {"status": "needs_review", "message": (
                    "The payer did not complete eligibility for the selected future date. It may not support that date; review Stedi activity before another inquiry. No check for today was substituted."
                    if service_date != today else
                    "The payer check did not complete. Review Stedi activity before another inquiry."),
                      "coverage_start": None, "coverage_end": None})
    prebooking.explain_missing_name(payload, details, response.get("outcome"), coverage)
    if not interpretable:
        inferred = await run_in_threadpool(prebooking_reason.infer, "check_incomplete", {
            "payer_status": str(response.get("outcome") or "unknown")[:20],
            "future_date": service_date != today})
        coverage["message"] += " " + inferred
    elif coverage["status"] == "needs_review" and coverage["message"] == (
            "The insurer did not return a clear coverage answer for this date."):
        coverage["message"] = await run_in_threadpool(prebooking_reason.infer, "missing_coverage", {
            "payer_status": "COMPLETE", "service_types": ["30"],
            "future_date": service_date != today})
    base = {"coverage": coverage, "payer": payer["displayName"], "checked_at": checked_at,
            "checked_on": service_date, "check_ids": check_ids, "planning_provisional": planning_provisional,
            "patient_given_name": details["given_name"], "patient_family_name": details["family_name"],
            "patient_birth_date": details["birth_date"],
            "patient_address": prebooking.patient_address(payload, details) if response.get("outcome") == "complete" else None,
            "patient_registration": prebooking.registration_details(payload, details) if response.get("outcome") == "complete" else None,
            "network_status": "unknown",
            "network_evidence": None, "plan_name": None, "plan_type": None, "benefits": None, "lines": [],
            "allowed_total_cents": None, "plan_total_cents": None,
            "patient_min_cents": None, "patient_max_cents": None, "estimate_status": "needs_review",
            "collection": _unresolved_collection(),
            "issues": []}
    if coverage["status"] == "payer_rejected" and coverage["message"] in {
            "The insurer rejected the submitted member details. Check the insurance card and try again.",
            "The insurer rejected this inquiry. Check the card details and try again."}:
        codes = sorted({str(row.get(key)) for row in commercial.eligibility_errors(payload)
                        for key in ("code", "errorCode", "industryCode")
                        if re.fullmatch(r"\d{2}", str(row.get(key) or ""))})
        inferred = await run_in_threadpool(prebooking_reason.infer, "payer_rejected", {
            "payer_status": str(payload.get("status") or "REJECTED")[:20], "error_codes": codes})
        coverage["message"] = (f"Insurer rejection code {', '.join(codes)}. " if codes else
                               "The insurer rejected the inquiry without a reason code. ") + inferred
    if coverage["status"] != "active_today":
        base["collection"]["reason"] += " " + coverage["message"]
        answer = {**base, "issues": [coverage["message"]]}
        return JSONResponse(await run_in_threadpool(prebooking_cash.finalize, answer, staff["practice_id"], payer, service_date, lines), headers=_staff.NO_STORE)
    specialty = await provider_specialty.lookup(provider["npi"])
    if specialty.get("npi") == provider["npi"]:
        provider["roles"] = specialty.get("roles") or []
    categories = list(dict.fromkeys(visit_estimate.service_type(row["code"], {}) for row in lines))
    issues = []
    for category in categories:
        if not category:
            issues.append("A selected procedure has no supported benefit category. Verify its procedure-specific benefits with the payer.")
            continue
        if category == "30":
            continue
        if prebooking.explicit_service_benefits(payload, category, service_date, lines, provider, context):
            continue
        try:
            reply = await client.check(prebooking.request_body(details, payer, provider,
                service_type=category, service_date=inquiry_date))
        except (httpx.HTTPError, ValueError, TypeError):
            issues.append(f"Stedi did not complete service category {category}; its insured share is unverified.")
            break
        service_payload = reply.get("payload") if isinstance(reply.get("payload"), dict) else {}
        if isinstance(service_payload.get("id"), str) and re.fullmatch(r"ec_[A-Za-z0-9-]{1,80}", service_payload["id"]):
            check_ids.append(service_payload["id"])
        if reply.get("outcome") != "complete" or not isinstance(reply.get("payload"), dict):
            category_reason = prebooking.evaluate(service_payload, details, service_date)
            if category_reason["status"] == "payer_rejected" and category_reason["message"] not in {
                    "The insurer rejected the submitted member details. Check the insurance card and try again.",
                    "The insurer rejected this inquiry. Check the card details and try again."}:
                explanation = category_reason["message"]
            else:
                explanation = await run_in_threadpool(prebooking_reason.infer,
                    "payer_rejected" if category_reason["status"] == "payer_rejected" else "check_incomplete", {
                    "coverage": "general medical active", "payer_status": str(reply.get("outcome") or "unknown")[:20],
                    "service_types": [category]})
            issues.append(f"Service category {category} was not confirmed. {explanation}")
            break
        try:
            category_active = prebooking.confirmed_service_category(
                service_payload, category, service_date, lines, provider, context)
        except (ValueError, TypeError, KeyError, AttributeError, IndexError):
            category_active = False
        if not prebooking.matches_identity(service_payload, details):
            issues.append(f"Service category {category} returned a different patient or member ID from the general-medical check.")
            break
        if not category_active:
            issues.append(f"The insurer's service category {category} reply did not show active coverage for this patient and date.")
            break
        payload.setdefault("_service_payloads", {})[category] = service_payload
    try:
        estimate = await run_in_threadpool(_estimate_from_payer, staff["practice_id"], details,
                                            context, payer, provider, payload, service_date, lines)
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        reason = "ClinicForce's benefit calculator failed while reading the insurer's response for these services. The clinic must review this check in Stedi before using an insured price."
        base["collection"]["reason"] += " " + reason
        answer = {**base, "issues": [reason]}
        return JSONResponse(await run_in_threadpool(prebooking_cash.finalize, answer, staff["practice_id"], payer, service_date, lines), headers=_staff.NO_STORE)
    if issues:
        estimate["estimate_status"] = "needs_review"
        estimate["allowed_total_cents"] = estimate["plan_total_cents"] = None
        estimate["patient_min_cents"] = estimate["patient_max_cents"] = None
        estimate["lines"] = [{**row, "allowed_cents": None, "patient_cents": None, "rate_source": None}
                             for row in estimate["lines"]]
        estimate["collection"] = _unresolved_collection()
    estimate["issues"] = list(dict.fromkeys([*issues, *estimate["issues"]]))[:20]
    missing_benefit_issue = "The insurer did not return enough applicable benefit terms to calculate the patient share."
    missing_plan_issue = "The insurer did not identify one plan product for this person."
    if missing_benefit_issue in estimate["issues"] or missing_plan_issue in estimate["issues"]:
        terms = estimate.get("benefits") or {}
        missing = (["office copay or coinsurance"]
                   if terms.get("copay_cents") is None and terms.get("coinsurance_percent") is None else [])
        missing += [label for key, label in (("deductible_remaining_cents", "remaining deductible"),
                   ("oop_remaining_cents", "remaining out-of-pocket limit"))
                   if terms.get(key) is None]
        if missing_plan_issue in estimate["issues"]:
            missing.insert(0, "plan product")
        service_types = sorted({str(row.get("service_type")) for row in estimate["lines"]
                                if row.get("service_type")})
        inferred = await run_in_threadpool(prebooking_reason.infer, "missing_benefits", {
            "coverage": "active", "missing_terms": missing,
            "service_types": service_types,
            "cost_share_rows_present": prebooking_reason.cost_share_rows_present(payload, service_types)})
        estimate["issues"] = [inferred if issue in {missing_benefit_issue, missing_plan_issue} else issue
                              for issue in estimate["issues"]]
    if (estimate.get("collection") or {}).get("amount_cents") is None and estimate["issues"]:
        estimate["collection"]["reason"] += " " + estimate["issues"][0]
        inferred_issue = next((issue for issue in estimate["issues"]
                               if "Likely explanation (" in issue), None)
        if inferred_issue and inferred_issue != estimate["issues"][0]:
            estimate["collection"]["reason"] += " " + inferred_issue
    answer = {**base, **estimate}
    return JSONResponse(await run_in_threadpool(prebooking_cash.finalize, answer, staff["practice_id"], payer, service_date, lines), headers=_staff.NO_STORE)
