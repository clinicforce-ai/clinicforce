"""Legacy unsaved payer-directory and general coverage routes."""
import os
import re
from datetime import datetime, timezone

import httpx
from fastapi import HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from app.api.routers import staff as _staff
from app.api.schemas.prebooking import PrebookingEligibility, PrebookingOptions, PrebookingResult
from app.core import clinic_store
from app.insurance import commercial, prebooking, prebooking_requirements, stedi, stedi_financial, stedi_payers
from app.insurance.prebooking_bootstrap import today as _today

router = _staff.router

def origin_ip_chain(request: Request) -> str | None:
    from app.api.routers.commercial_estimator import _request_ip_chain

    return _request_ip_chain(request)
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
@router.post("/prebooking-eligibility/check", response_model=PrebookingResult, description="Check today's general medical coverage (STC 30) through Stedi using prospective patient name, birth date, selected insurer and optional member ID. Original Medicare requires a valid MBI, subscriber name and birth date. The clinic's saved NPI supplies the provider identity. Returns active_today, inactive_today, payer_rejected with an actionable payer error when available, or needs_review when the response is indeterminate. No patient, intake, case, appointment, or saved eligibility result is created; repeat the check after booking for the visit date.")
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
    chain = None
    if stedi_payers.original_medicare_route(payer):

        details = prebooking_requirements.normalize_member(details, payer)
        if prebooking_requirements.missing(details, payer):
            raise HTTPException(422, "Original Medicare requires a valid MBI, subscriber name and birth date.")
        if not (chain := origin_ip_chain(request)):
            raise HTTPException(422, "ClinicForce could not establish the request's Medicare network trace.")
        provider = {"npi": provider["npi"]}
    body = prebooking.request_body(details, payer, provider)
    response = await stedi.Client(stedi.Settings("production", api_key), forwarded_for=chain).check(body)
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
