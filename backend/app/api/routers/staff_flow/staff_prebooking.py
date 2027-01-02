"""Staff-only eligibility screening before a clinic patient or eCW visit exists."""
from __future__ import annotations
import asyncio
import hashlib
import os
import re
from datetime import date, datetime, timedelta, timezone
import httpx
from fastapi import HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from app.api.routers import staff as _staff
from app.api.schemas.prebooking import (PrebookingContextsResponse, PrebookingEstimateRequest,
                                        PrebookingEstimateResponse, PrebookingPlanRequest, PrebookingPlanResponse)
from app.core import clinic_store
from app.insurance import (commercial, commercial_store, identity, prebooking, prebooking_271,
                           prebooking_benefit_review, prebooking_bootstrap, prebooking_cash, prebooking_ecw, prebooking_identity, prebooking_identity_correction, prebooking_identity_recovery, prebooking_medicare, prebooking_payer_selection,
                           prebooking_reason, prebooking_recovery, prebooking_requirements, prebooking_runtime, prebooking_stall, prebooking_unavailable,
                           provider_specialty, stedi, stedi_financial, stedi_payers, visit_estimate)
from app.insurance.prebooking_collection import _terms, _unresolved_collection, _prospective_collection
from app.insurance.prebooking_bootstrap import today as _today, contexts as _contexts, configuration as _configuration, plan as _plan
from app.insurance.prebooking_bootstrap import prepare_request, selected_context
from app.api.routers.staff_flow import prebooking_office_history, prebooking_progress, prebooking_scenario_decision
from app.api.services import prebooking_card_resume, prebooking_jobs
from app.logs.collection_audit import collection_event
from app.api.routers.staff_flow.staff_prebooking_pricing import _estimate_from_payer, append_estimate_issues, apply_independent_office_component
from app.api.routers.staff_flow.staff_prebooking_financial_recovery import reprice
from app.api.routers.staff_flow.staff_prebooking_eligibility import origin_ip_chain
router = _staff.router
@router.get("/prebooking-estimate/contexts", response_model=PrebookingContextsResponse, description="List this clinic's configured provider/location choices for an unsaved prospective estimate. A listed context does not establish participation in a patient's plan.")
async def prebooking_estimate_contexts(request: Request):
    staff = await _staff.require_staff(request)
    choices = await run_in_threadpool(_contexts, staff["practice_id"])
    return JSONResponse({"contexts": choices}, headers=_staff.NO_STORE)
@router.post("/prebooking-estimate/plan", response_model=PrebookingPlanResponse, description="Build an unsaved automatic service plan from the visit reason. ClinicForce maps extracted explicit NCS study counts to one deterministic Python CPT level and one billing unit, retains the count in the plan response, and derives a provisional EMG/NCS scenario only for missing clinical facts; Bedrock extracts documented testing facts and a supported provisional EMG/NCS plan proceeds without a front-desk clinical question; a blank reason with an explicit NMCT visit type uses the office baseline, while an unspecified visit asks what service is planned. For office-visit reasons, explicit MDM or qualifying clinician time selects a provisional office level when authorized; otherwise NMCT defaults to 99204 for new and 99213 for returning patients and offers active-policy office alternatives. Planned injection site, medication, dose and supply source determine a clinical procedure scenario. Unconfirmed scope remains provisional. Other clinics retain their current office choices. One clinic-authorized NCS level and an appropriate needle add-on start selected for an EMG plan; explicit planned CPTs take precedence. Tentative or past testing does not start a diagnostic plan, and retired CPT 99201 stays excluded. If Bedrock fails, a labeled clinic EMG scenario or a plain-language service question remains available. The response includes planning source, assumptions, question and suggested units. Its NCS alternatives support the shared study-count slider. This makes no Stedi request and creates no patient, case or appointment. A planning code is not a diagnosis, order, final billed level or price.")
async def prebooking_estimate_plan(value: PrebookingPlanRequest, request: Request):
    staff = await _staff.require_staff(request)
    return JSONResponse(await run_in_threadpool(_plan, value.reason, value.visit_type, staff['practice_id']), headers=_staff.NO_STORE)
@router.post("/prebooking-estimate/check", response_model=PrebookingEstimateResponse,
             responses={200: {"content": {prebooking_progress.MEDIA_TYPE: {"schema": {"type": "string"},
                         "example": '{"phase":"searching_records"}\n'}}}},
             description="Calculate ClinicForce’s upfront collection decision for planned services. Submitted details take precedence over conflicting eCW fields. A patient-bound payer correction triggers a fresh Stedi inquiry. "
             "A supported payer and patient policy are reconciled against bound historical evidence before a materially justified first inquiry. ClinicForce matches the returned member and patient before using the result. "
             "Exact member and DOB recovery supports numeric identifiers and verified Medicare routing independently of issuer prefixes. Payers requiring additional identity use retained 271, clinic records and eCW. Directory-bound response aliases preserve independently matched payer evidence. Verified duplicate chart registrations are reconciled before payer filtering, including during financial research. Bedrock reviews applicable "
             "gaps before and after pricing, including exact service and QMB evidence, and uses explicit remote POS with verified provider identity. Collection is a nonnegative amount with its insured, refundable deposit, "
             "self-pay, billing protection or claim-first basis. A Bedrock research specialist can propose a supported cost-sharing scenario. The billing decision specialist can request a distinct applicable source check when missing evidence could change the decision and review the updated scenario. A bounded refundable advance can leave final claim liability unresolved. A verified diagnostic day copay can be collected once when every selected diagnostic line supports the same amount despite estimated extent. For a combined office and testing visit, ClinicForce researches the office benefit separately and collects one shared daily copay unless an additional service charge is supported. A proven office copay may be collected independently of provisional diagnostic testing; verified fixed copays take precedence over larger fee-only advances. Applicable signed payer collection restrictions and current HETS protection govern collection. QMB clearance can use the verified original inquiry date when a complete bound HETS response omits a service-date echo. "
             "An in-person POS 11 visit excludes a Teladoc Telemedicine Visit row. An applicable Medicare Advantage office copay remains conditional while QMB status is unresolved. Service benefits report copay_scope from the selected row. When the applicable copay and remaining out-of-pocket balance are both positive, the amount to collect is the full copay once. Recorded payments, the allowance and any separate copay limit do not reduce it. A verified commercial secondary can leave final responsibility open. A bound Aetna commercial office inquiry with an earlier payer date echo and applicable plan period can support a refundable fixed copay using the actual snapshot. "
             "An active enrollment starting on the exact requested date confirms coverage across calendar years. Missing next-year financial terms remain a recovery dependency. "
             "When recovery continues beyond the interactive window, the response has a pending decision and null amount; poll recovery_job_id for the completed decision or explicit unavailable result. An unresolved insurance identity can include "
             "a private one-use card upload link and a staff-only continuation ID. If planned services or units cannot be confirmed, the response retains independent eligibility and asks a planning question without pricing guessed services. The owner-bound planning_resume_job_id reuses exact transaction receipts when the answer is submitted for the same patient and date. "
             "Send Accept: application/x-ndjson for phase events and a terminal result or error. "
             "For Original Medicare, required_patient_identity_fields identifies any missing beneficiary names. Until staff supplies them and the payer confirms coverage, a zero collection hold does not establish a zero deductible or patient share. The check creates no appointment or payment.")
async def prebooking_estimate_check(value: PrebookingEstimateRequest, request: Request):
    staff = await _staff.require_staff(request)
    if value.billing_protection and staff.get("role") != "admin":
        raise HTTPException(403, "Only a clinic administrator can verify Medicare billing protection.")
    staff = {**staff, "origin_ip_chain": origin_ip_chain(request)}
    return await prebooking_progress.response(request, lambda: estimate_prebooking(value, staff))
async def estimate_prebooking(value: PrebookingEstimateRequest, staff: dict) -> JSONResponse:
    if prebooking_jobs.enabled() and staff.get("id"):
        return await prebooking_jobs.start(value, staff)
    key = (staff["practice_id"], staff.get("id", ""), staff.get("origin_ip_chain"),
           bool(staff.get("prebooking_verified_card")), hashlib.sha256(value.model_dump_json().encode()).hexdigest())

    return await prebooking_progress.join(key, lambda: execute_prebooking(value, staff))

async def execute_prebooking(value: PrebookingEstimateRequest, staff: dict, *, job_id: str | None = None) -> JSONResponse:
    execution = prebooking_runtime.Execution({
        "member_identifier_supplied": bool(value.member_id), "insurer_supplied": bool(value.insurer_text or value.payer_id),
        "explicit_service_date": bool(value.service_date), "selected_service_count": len(value.selected_services),
        "patient_portal": staff.get("patient_self_service") is True,
    }, role="eligibility_identity_specialist", job_id=job_id, budget_seconds=140 if job_id else 42, practice_id=staff["practice_id"],
        checkpoint=staff.get("_recovery_checkpoint") or {}, job_attempt=staff.get("_recovery_attempt", 1))
    token = prebooking_runtime.current.set(execution)
    try:
        response = await asyncio.wait_for(_estimate_prebooking(value, staff), 145 if job_id else 45)
        return await prebooking_stall.check_terminal(response, value, staff)
    except asyncio.TimeoutError:
        body = await prebooking_jobs.fallback(value, staff)
        if execution.checkpoint_saved:
            body["_recovery_continuable"] = True
        elif job_id and execution.job_attempt < 4:
            body["_recovery_restartable"] = True
        return JSONResponse(body, headers=_staff.NO_STORE)
    finally:
        prebooking_runtime.current.reset(token)
async def _estimate_prebooking(value: PrebookingEstimateRequest, staff: dict) -> JSONResponse:
    details = prebooking_recovery.normalize_member(value.model_dump(mode="json"))
    prebooking_progress.publish("starting_agent")
    config, (today, service_date, lines, planning_provisional) = await prepare_request(
        details, staff, value.planning_source, _configuration, _plan, _today)
    patient_self_service = staff.get("patient_self_service") is True
    portal_patient_id = staff.get("id") if patient_self_service else None
    insurer = value.insurer_text.strip()
    if prebooking.cash_election(insurer, value.member_id, value.payer_id):
        details["payment_preference"] = "self_pay"
    member_first = (not patient_self_service and not staff.get("prebooking_verified_card")
                    and prebooking_requirements.member_first(details, value.payer_id))
    prebooking_progress.publish("searching_records")
    ecw_policy = None if member_first else await prebooking_runtime.required("read_ecw_policy", lambda:
        prebooking_ecw.policy(staff["practice_id"], details, service_date, portal_patient_id=portal_patient_id))
    details["ecw_multiple_policies"] = details["deposit_protected"] = bool((ecw_policy or {}).get("multiple"))
    if ecw_policy and ecw_policy.get("insurer_text") and not (value.payer_id or insurer):
        insurer = ecw_policy["insurer_text"]
    fallback_payer = {"stediId": value.payer_id, "displayName": insurer or value.payer_id or "No insurer entered"}
    async def unavailable(message: str, payer: dict | None = None,
                          support: str | None = None, reason: str | None = None, receipts: list[str] | None = None) -> JSONResponse:
        chosen = payer or fallback_payer
        prebooking_progress.publish("calculating_collection")
        answer = await run_in_threadpool(prebooking_unavailable.result,
            staff["practice_id"], details, chosen, service_date, lines, message, support,
            planning_provisional, reason)
        await prebooking_card_resume.attach(answer, staff, config[0] if config else None, value, chosen, details)
        return JSONResponse({**answer, "check_ids": receipts or answer["check_ids"], "visit_classification": prebooking_office_history.classification(value.visit_type, details, lines)}, headers=_staff.NO_STORE)
    if details.get("payment_preference") == "self_pay":
        known_policy = ecw_policy or await prebooking_ecw.policy(
            staff["practice_id"], details, service_date, portal_patient_id=portal_patient_id)
        if known_policy:
            fallback_payer["displayName"] = known_policy.get("insurer_text") or fallback_payer["displayName"]
            details["deposit_protected"] = known_policy.get("multiple", False)
        return await prebooking_runtime.required("read_self_pay_schedule", lambda:
            unavailable("The patient chose to request a clinic self-pay estimate."))
    if config is None:
        return await unavailable("The clinic provider configuration is unavailable.", reason="provider_configuration")
    clinic, contexts = config
    details["patient_card_clinic_npi"] = clinic["npi"] if clinic_store.valid_npi(str(clinic.get("npi") or "")) else None
    remote_pos, modality = prebooking.visit_setting(details["reason"])
    if visit_estimate.is_telehealth({"reason": details["reason"]}):
        if not remote_pos or not modality:
            details["planning_question"] = "Will the remote visit be by video or telephone, and will you be at home?"
            details["collection_blocker"] = "ClinicForce needs the remote visit setting to apply the correct benefits."
            lines, planning_provisional, remote_pos = [], True, None
        else:
            details.update(remote_pos=remote_pos, telehealth_modality=modality)
    context = selected_context(contexts, value.network_context_id, service_date, remote_pos)
    if context is None and (remote_pos or value.network_context_id):
        return await unavailable("The selected clinic provider and office cannot be verified for this visit date and setting.",
                                 reason="provider_configuration")
    details.update(prebooking_payer_selection.receipt_scopes(lines, context, provisional=planning_provisional))
    rendering_npi = (context or {}).get("rendering_npi") or clinic.get("npi")
    billing_npi = (context or {}).get("billing_npi") or clinic.get("npi")
    if (os.getenv("STEDI_EXECUTION_MODE", "off") != "commercial_pilot"
            or os.getenv("STEDI_LIVE_ELIGIBILITY_ENABLED", "false").lower() != "true"):
        return await unavailable("Live Stedi eligibility is disabled.", reason="eligibility_disabled")
    try:
        api_key = await run_in_threadpool(stedi_financial.credentials, staff["practice_id"])
    except Exception:
        api_key = None
    if not api_key:
        return await unavailable("The clinic's Stedi credential is unavailable.", reason="provider_access")
    try:
        payer = await prebooking_payer_selection.resolve(value.payer_id, insurer,
            value.payer_eligibility_support, api_key)
    except (httpx.HTTPError, ValueError, TypeError):
        payer = None
    if payer and value.payer_id and not prebooking_requirements.route_contains(payer, value.payer_id):
        payer = None
    if not patient_self_service and not staff.get("prebooking_verified_card"):
        details, payer = await prebooking_payer_selection.reconcile_patient_route(staff["practice_id"], details, payer, api_key, service_date, allowed_npis={rendering_npi, billing_npi} - {None}, rendering_npi=rendering_npi, billing_npi=billing_npi)
    prebooking_payer_selection.apply_registration(details, ecw_policy, payer)
    discovery_used = False
    if (not patient_self_service and (not payer or not details["member_id"])
            and details.get("given_name") and details.get("family_name")
            and clinic_store.valid_npi(str(rendering_npi or ""))):
        discovery_used = True
        recovered = await prebooking_runtime.required("insurance_discovery", lambda:
            prebooking_recovery.discover(details, rendering_npi, api_key, service_date, payer))
        if recovered:
            details, payer = recovered
    if not payer:
        details["offer_patient_card"] = not patient_self_service
        details["patient_question"] = "What patient name, insurer and member ID are printed on your current insurance card?"
        return await unavailable("ClinicForce could not identify a single payer route from the available records.", reason="payer_route")
    details = prebooking_requirements.normalize_member(details, payer)
    if not prebooking_requirements.date_supported(payer, today, service_date):
        details["collection_blocker"] = "Original Medicare cannot check a visit more than four months in advance."
        return await unavailable(details["collection_blocker"], payer, reason="visit_date")
    identity_resolution = None
    if prebooking_requirements.missing(details, payer) == ("member_format",):
        details["offer_patient_card"] = not patient_self_service
        return await unavailable("The member ID does not match the Original Medicare card format.", payer,
                                 reason="patient_identity")
    if (not patient_self_service and details["member_id"] and not details["given_name"]
            and (not member_first or prebooking_requirements.missing(details, payer) or prebooking_recovery.unsupported(payer))):
        prebooking_progress.publish("retrieving_identity")
        require_demographics = bool(prebooking_requirements.missing(details, payer) or prebooking_recovery.unsupported(payer))
        if confirmed_card := staff.get("prebooking_verified_card"):
            identity_resolution = await prebooking_identity_recovery.discover(
                staff["practice_id"], details, payer, service_date, confirmed_card=confirmed_card, allow_demographic_fallback=require_demographics)
        else:
            identity_resolution = await prebooking_identity_recovery.discover(staff["practice_id"], details, payer, service_date, allow_demographic_fallback=require_demographics)
        if identity_resolution.details:
            details.update(identity_resolution.details)
            if identity_resolution.policy:
                ecw_policy = identity_resolution.policy
                prebooking_payer_selection.apply_registration(details, ecw_policy, payer)
                details["deposit_protected"] = bool(ecw_policy.get("multiple"))
                details["ecw_multiple_policies"] = details["deposit_protected"]
        elif identity_resolution.outcome == "conflict":
            details["offer_patient_card"] = True
            return await unavailable("ClinicForce found conflicting patient and policy evidence. "
                                     "The patient can supply their current insurance card securely.",
                                     payer, reason="identity_conflict")
    if prebooking_recovery.unsupported(payer):
        details, payer, discovery_used = await prebooking_recovery.try_unsupported_route(
            details, payer, rendering_npi, api_key, today, service_date,
            allow_discovery=not patient_self_service, discovery_used=discovery_used)
        if prebooking_recovery.unsupported(payer):
            if identity_resolution and identity_resolution.outcome == "missing":
                details["offer_patient_card"], details["identity_dependencies"] = True, list(identity_resolution.dependencies)
            return await unavailable("The selected payer does not support real-time Stedi eligibility.",
                                     payer, "NOT_SUPPORTED", reason="payer_unsupported")
    lines, planning_provisional = await prebooking_bootstrap.recover_order_scope(
        staff["practice_id"], details, service_date, lines, planning_provisional, ecw_policy, patient_self_service)
    missing = prebooking_requirements.missing(details, payer)
    if missing:
        if identity_resolution:
            details["identity_dependencies"] = list(identity_resolution.dependencies)
        details["offer_patient_card"] = not patient_self_service
        details["patient_question"] = "What patient and policyholder names and member ID are printed on the current insurance card?"
        reason = "identity_source_unavailable" if identity_resolution and identity_resolution.outcome == "unavailable" else "identity_not_found" if identity_resolution and identity_resolution.outcome == "missing" else "patient_identity"
        message = ("ClinicForce could not reach the identity sources for this check."
                   if reason == "identity_source_unavailable" else
                   "ClinicForce could not establish the patient and policy details required by this insurer.")
        if stedi_payers.original_medicare_route(payer):
            message += " Original Medicare requires the beneficiary's name along with their member ID and birth date."
        return await unavailable(message, payer, reason=reason)
    chain = staff.get("origin_ip_chain")
    if stedi_payers.original_medicare_route(payer) and not chain:
        return await unavailable("ClinicForce could not establish the request's Medicare network trace.", payer,
                                 reason="provider_access")
    prebooking_progress.publish("verifying_coverage")
    client = stedi.Client(stedi.Settings("production", api_key), forwarded_for=chain)
    inquiry_date = service_date if service_date != today else None
    from app.insurance import prebooking_aetna_snapshot
    details["_prebooking_aetna_office_scope"] = prebooking_aetna_snapshot.office_scope(staff["practice_id"], lines, context)
    check_ids: list[str] = []
    provider, response = await prebooking_runtime.required("stedi_eligibility",
        lambda: prebooking_recovery.general_check(client, details, payer, rendering_npi, billing_npi,
                                                 api_key, inquiry_date, check_ids),
        original_medicare=stedi_payers.original_medicare_route(payer), provider_configured=bool(context))
    if response.get("http_status") == 401:
        try:
            replacement_key = await run_in_threadpool(stedi_financial.credentials, staff["practice_id"])
        except Exception:
            replacement_key = None
        if replacement_key and replacement_key != api_key:
            api_key = replacement_key
            client = stedi.Client(stedi.Settings("production", api_key), forwarded_for=chain)
            response = await prebooking_recovery.check(
                client, details, payer, provider, inquiry_date, check_ids, after_credential_refresh=True)
    payload = prebooking_recovery.payload_of(response)
    trial_details = prebooking.fill_payer_name(payload, details) if response.get("outcome") == "complete" else details
    trial_coverage = prebooking.evaluate(payload, trial_details, service_date)["status"]
    if trial_coverage != "active_today" and response.get("outcome") == "complete" and payload.get("x12"):
        recovered_raw = await prebooking_runtime.required("inspect_raw_271", lambda:
            run_in_threadpool(prebooking_271.recover, payload, trial_details, provider["npi"]))
        if recovered_raw and prebooking.evaluate(recovered_raw, trial_details, service_date)["status"] == "active_today":
            payload = recovered_raw
            response = {**response, "payload": payload}
            trial_coverage = "active_today"
    if trial_coverage == "needs_review" and (corrected := await prebooking_payer_selection.correct_incomplete_office(
            client, trial_details, payer, provider, response, service_date, today, inquiry_date, check_ids, lines)):
        response, payload = corrected, prebooking_recovery.payload_of(corrected)
        trial_coverage = prebooking.evaluate(payload, trial_details, service_date)["status"]
    failure = prebooking_recovery.failure_kind(response)
    if trial_coverage != "active_today" and response.get("outcome") != "retained_receipt_conflict":
        recovered = await prebooking_recovery.recover(
            client, details, trial_details, payer, provider, response, check_ids,
            practice_id=staff["practice_id"], rendering_npi=rendering_npi, billing_npi=billing_npi,
            api_key=api_key, service_date=service_date, today=today, inquiry_date=inquiry_date,
            origin_ip_chain=chain, trial_coverage=trial_coverage, discovery_used=discovery_used,
            can_read_clinic_identity=not patient_self_service, provider_context=context, prior_identity=identity_resolution,
            staff_check=not patient_self_service, owner_id=staff.get("id"),
            on_start=lambda: prebooking_progress.publish("recovering_eligibility"))
        if isinstance(recovered, tuple):
            details, payer, provider, response = recovered
            ecw_policy = details.pop("_recovered_ecw_policy", ecw_policy)
    if response.get("outcome") == "retained_receipt_conflict":
        return await unavailable(prebooking_unavailable.RECEIPT_CONFLICT, payer, reason="retained_receipt_conflict", receipts=response.get("receipt_ids"))
    if not provider.get("npi"):
        return await unavailable(response.get("message") or "ClinicForce could not route this eligibility inquiry.", payer, reason="provider_access")
    if not patient_self_service and response.get("outcome") == "complete":
        details, payer, provider, response, ecw_policy = await prebooking_payer_selection.ordered_coverage(
            client, staff["practice_id"], details, payer, provider, response, ecw_policy, context,
            service_date, inquiry_date, check_ids)
    response = await prebooking_medicare.recover_dated(client, details, payer, provider, response,
        service_date, inquiry_date, lines, context, check_ids)
    details, payer, provider, response, medicare, ecw_policy = await prebooking_medicare.research(
        client, details, payer, provider, response, context, ecw_policy, service_date, inquiry_date, check_ids,
        allow_discovery=not discovery_used, practice_id=None if patient_self_service else staff["practice_id"])
    checked_at, payload = datetime.now(timezone.utc).isoformat(), prebooking_recovery.payload_of(response)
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
    if prebooking_medicare.unresolved_advantage(medicare):
        coverage.update(status="needs_review", message="CMS reports Medicare Advantage. Verify the member's private plan eligibility and network for this visit.")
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
    base = {"coverage": coverage, "payer": payer["displayName"], "payer_route_id": payer.get("stediId"), "checked_at": checked_at, "_medicare_scheduling_evidence": medicare,
            "checked_on": service_date, "check_ids": check_ids, "planning_provisional": planning_provisional, "planning_question": details.get("_planning_question") if planning_provisional else None,
            "deposit_protected": details.get("deposit_protected") or
                prebooking_cash.public_program_reported(payload, commercial.plan_details(payload)),
            "collection_blocker": details.get("collection_blocker"),
            "patient_given_name": details["given_name"], "patient_family_name": details["family_name"],
            "patient_birth_date": details["birth_date"],
            "patient_address": prebooking.patient_address(payload, details) if response.get("outcome") == "complete" else None,
            "patient_registration": prebooking.registration_details(payload, details) if response.get("outcome") == "complete" else None,
            "network_status": "unknown",
            "network_evidence": None, "plan_name": None, "plan_type": None, "benefits": None, "lines": [],
            "allowed_total_cents": None, "plan_total_cents": None,
            "patient_min_cents": None, "patient_max_cents": None, "estimate_status": "needs_review",
            "collection": _unresolved_collection(),
            "recovery_reason": ("coverage_inactive" if coverage["status"] == "inactive_today" else "payer_identity_conflict" if details.get("_prebooking_payer_identity_conflict") else prebooking_recovery.failure_kind(response)) if coverage["status"] != "active_today" else None,
            "eligibility_recovery": prebooking_benefit_review.eligibility_recovery_details(details), "identity_dependencies": details.get("identity_dependencies") or [],
            **prebooking_benefit_review.patient_identity_question_fields(details, failure, coverage, payload, patient_self_service),
            "patient_card_clinic_npi": details.get("patient_card_clinic_npi"),
            "issues": [], "visit_classification": prebooking_office_history.classification(value.visit_type, details, lines)}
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
    if (inquiry_date and coverage["status"] == "active_today"
            and not prebooking.confirmed_service_category(payload, "30", service_date, lines,
                                                          provider, context, explicit_date=True)):
        coverage.update(status="needs_review", message="The payer did not date its benefits for the requested visit.")
        base["recovery_reason"] = "visit_date"
        base["collection_blocker"] = "Current benefit balances cannot authorize collection for this future visit."
    if "evidence_fields_omitted" in prebooking_recovery.warning_actions(payload):
        coverage.update(status="needs_review", message="The payer inquiry omitted fields needed to bind visit evidence.")
        base["recovery_reason"] = "evidence_fields_omitted"
        base["collection_blocker"] = "ClinicForce could not apply the returned visit benefits."
    if coverage["status"] in {"active_today", "inactive_today"}:
        await prebooking_identity.retain(staff["practice_id"], details, payer, payload)
    if coverage["status"] != "active_today":
        if coverage["status"] == "needs_review" and not patient_self_service:
            from app.insurance import prebooking_protection_recovery
            await prebooking_protection_recovery.check_date_mismatch(base, client, staff["practice_id"], payer,
                provider, response, details, ecw_policy, context, service_date)
        if coverage["status"] == "inactive_today" and base["patient_registration"]:
            names = commercial.plan_details(payload).get("names") or []
            base.update(plan_name=names[0] if len(names) == 1 else None, plan_type=prebooking.plan_type(payload))
        if (not ecw_policy and not patient_self_service
                and response.get("outcome") != "complete" and failure not in {"patient_identity", "visit_date"}):
            ecw_policy = await prebooking_ecw.policy(staff["practice_id"], details, service_date)
        if ecw_policy and ecw_policy.get("multiple"):
            base["deposit_protected"] = True
        if coverage["status"] != "inactive_today" and not prebooking_medicare.unresolved_advantage(medicare) and not details.get("_prebooking_payer_identity_conflict") and ecw_policy and ecw_policy.get("source") and identity.normalized(
                ecw_policy.get("member_id")) == identity.normalized(details.get("member_id")):
            saved = await prebooking_ecw.saved_coverage(ecw_policy, payer, service_date)
            if type(saved.get("active")) is bool:
                coverage.update(status="active_today" if saved["active"] else "inactive_today",
                                message="A saved eCW payer response matches the policy and visit date. "
                                        "Service cost sharing remains unresolved.")
        if (response.get("outcome") == "complete" and not commercial.eligibility_errors(payload)
                and (payload.get("subscriber") or payload.get("dependent"))
                and not prebooking.matches_identity(payload, details)):
            base["collection_blocker"] = "The response could not be tied to this patient and member."
            base["patient_question"] = "Which insurer and member ID are printed on your current insurance card?"
        prebooking_identity_correction.apply_birth_date_confirmation(base, details, payload, staff_check=not patient_self_service)
        base["collection"]["reason"] += " " + coverage["message"]
        answer = {**base, "issues": [coverage["message"]]}
        finalized = (prebooking_unavailable.planning_hold(answer, details["planning_question"]) if details.get("planning_question")
                     else await run_in_threadpool(prebooking_cash.finalize, answer, staff["practice_id"], payer, service_date, lines, payload))
        await prebooking_card_resume.attach(finalized, staff, config[0], value, payer, details)
        return JSONResponse(finalized, headers=_staff.NO_STORE)
    if question := details.get("planning_question"):
        names = commercial.plan_details(payload).get("names") or []
        base.update(plan_name=names[0] if len(names) == 1 else None, plan_type=prebooking.plan_type(payload))
        answer = prebooking_unavailable.planning_hold(base, question)
        await prebooking_card_resume.attach(answer, staff, config[0], value, payer, details)
        return JSONResponse(answer, headers=_staff.NO_STORE)
    lines, planning_provisional = await prebooking_bootstrap.bound_order_scope(
        staff["practice_id"], details, service_date, lines, base, payload, ecw_policy, patient_self_service)
    lines, base["visit_classification"] = await prebooking_office_history.resolve(value.visit_type, details, staff["practice_id"], service_date, context, ecw_policy, lines)
    from app.insurance import prebooking_evidence, prebooking_financial_tools, prebooking_service_route, prebooking_plan_identity, prebooking_variable_copay
    prebooking_progress.publish("checking_benefits")
    practitioner_recovery = ((context or {}).get("place_of_service") == "11" and any(visit_estimate.clinical_group(row["code"]) == "visit" for row in lines)
        and prebooking_variable_copay.needs_proof(payload) and not payload.get("_prebooking_variable_practitioner_copay"))
    specialty = await provider_specialty.lookup(provider["npi"], include_name=True) if practitioner_recovery else await provider_specialty.lookup(provider["npi"])
    if specialty.get("npi") == provider["npi"]:
        provider.update(roles=specialty.get("roles") or [], specialty_evidence=provider_specialty.tariff_evidence(specialty))
        if practitioner_recovery and specialty.get("person_name"):
            provider.update(person_name=specialty["person_name"], prebooking_pos="11")
    categories = list(dict.fromkeys(visit_estimate.service_type(row["code"], {}) for row in lines))
    issues = []
    unresolved_categories = set()
    if payload.get("x12") and any(category and category != "30" and not prebooking.explicit_service_benefits(
            payload, category, service_date, lines, provider, context) for category in categories):
        payload = await prebooking_runtime.required("inspect_raw_271", lambda:
            run_in_threadpool(prebooking_271.recover, payload, details, provider["npi"])) or payload
    prebooking_evidence.reuse_office_category(response, payload, details, payer, provider, service_date, lines, context)
    uncertain_service = False
    for index, category in enumerate(categories):
        if not category:
            issues.append("A selected procedure has no supported benefit category. Verify its procedure-specific benefits with the payer.")
            unresolved_categories.add(category)
            continue
        enriched_practitioner = practitioner_recovery and category == "98" and provider.get("person_name") and not ((payload.get("_service_payloads") or {}).get(category, {}) or {}).get("_prebooking_variable_practitioner_copay")
        if category == "30" or category in (payload.get("_service_payloads") or {}) and not enriched_practitioner:
            continue
        if prebooking.explicit_service_benefits(payload, category, service_date, lines, provider, context) and not enriched_practitioner:
            continue
        administrator, reply = await prebooking_service_route.check(client, details, payer, provider,
            inquiry_date, check_ids, category, payload, api_key)
        service_payload = prebooking_recovery.payload_of(reply)
        prebooking_financial_tools.record_retained_conflict(reply, payload, category)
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
            unresolved_categories.add(category)
            if prebooking_recovery.failure_kind(reply) == "uncertain_submission":
                uncertain_service = True
                unresolved_categories.update(categories[index:])
                break
            continue
        try:
            category_active = prebooking.confirmed_service_category(
                service_payload, category, service_date, lines, provider, context,
                explicit_date=bool(inquiry_date))
        except (ValueError, TypeError, KeyError, AttributeError, IndexError):
            category_active = False
        if not prebooking.matches_identity(service_payload, details):
            payload["_prebooking_additional_financial_conflict"] = True
            issues.append(f"Service category {category} returned a different patient or member ID from the general-medical check.")
            unresolved_categories.add(category)
            continue
        if administrator:
            service_plan = commercial.plan_details(service_payload)
            issuer_plan = commercial.plan_details(payload)
            if (not service_plan.get("group_number") or identity.normalized(service_plan["group_number"])
                    != identity.normalized(issuer_plan.get("group_number"))
                    or str((service_payload.get("provider") or {}).get("npi") or "") != provider["npi"]):
                issues.append(f"The benefits administrator could not tie service category {category} to the same group and provider.")
                unresolved_categories.add(category)
                continue
        if not category_active:
            issues.append(f"The insurer's service category {category} reply did not show active coverage for this patient and date.")
            unresolved_categories.add(category)
            continue
        payload.setdefault("_service_payloads", {})[category] = service_payload
    payload = await prebooking_plan_identity.corroborate_bluecard_network(staff["practice_id"], details, payer, payload, service_date, ecw_policy, lines, portal=patient_self_service, context=context, provider=provider)
    prebooking_progress.publish("calculating_collection")
    estimate, payload, unresolved_categories = await reprice(_estimate_from_payer,
        practice_id=staff["practice_id"], details=details, context=context, payer=payer, provider=provider,
        payload=payload, service_date=service_date, lines=lines, client=client, check_ids=check_ids,
        unresolved=unresolved_categories, provisional=planning_provisional, uncertain=uncertain_service, inquiry_date=inquiry_date, ecw_policy=ecw_policy, portal=patient_self_service)
    if estimate is None:
        return JSONResponse(await prebooking_jobs.calculation_unavailable(value, staff), headers=_staff.NO_STORE)
    if unresolved_categories:
        estimate["_unresolved_service_categories"] = sorted(unresolved_categories, key=lambda value: value or "")
        estimate.setdefault("financial_gaps", []).append("service_coverage")
        estimate["estimate_status"] = "needs_review"
        estimate["allowed_total_cents"] = estimate["plan_total_cents"] = None
        estimate["patient_min_cents"] = estimate["patient_max_cents"] = None
        estimate["lines"] = [{**row, "allowed_cents": None, "patient_cents": None, "rate_source": None}
                             if row["service_type"] in unresolved_categories else row for row in estimate["lines"]]
        estimate["collection"] = _unresolved_collection()
        (estimate.get("_pricing_scope") or {}).pop("combined_copay", None)
        estimate["collection_blocker"] = (estimate.get("collection_blocker") or base.get("collection_blocker")
            or "ClinicForce could not establish coverage for every planned service.")
    await run_in_threadpool(apply_independent_office_component, estimate, staff["practice_id"], details,
        context, payer, provider, payload, service_date, lines,
        provisional=planning_provisional, unresolved=unresolved_categories)
    append_estimate_issues(estimate, issues)
    answer = {**base, **estimate}
    answer["collection_blocker"] = estimate.get("collection_blocker") or base.get("collection_blocker")
    return JSONResponse(await prebooking_scenario_decision.finalize_with_review(
        answer, staff["practice_id"], payer, service_date, lines, payload), headers=_staff.NO_STORE)
