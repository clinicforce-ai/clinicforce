"""Staff-only, unsaved insurer discovery before an eCW patient or visit exists."""

from __future__ import annotations

import os
from datetime import date, timedelta

import httpx
from fastapi import HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from app.api.routers import staff as _staff
from app.api.schemas.prebooking import PrebookingDiscoveryRequest, PrebookingDiscoveryResponse
from app.insurance import prebooking_discovery, stedi_financial
from app.insurance.prebooking_bootstrap import configuration, today


@_staff.router.post("/prebooking-estimate/discover", response_model=PrebookingDiscoveryResponse,
    description="Search Stedi Insurance Discovery before an eCW patient or appointment exists. Patient first name, last name and birth date are required; member ID is optional and rejects a conflicting match. Return one active exact-demographic medical policy only when its member ID and insurer map to one Stedi payer route; multiple or incomplete matches are not auto-selected. A matching dependent may omit the policyholder birth date when Stedi supplies policyholder name and member ID; the later payer response must still bind the patient. Zero discovery items do not establish that the patient is uninsured. A pending discovery ID resumes the same request without another paid submission. The response is no-store and does not persist patient data, payer response or a booking. An eligibility and provider-network check is still required before an insured arrival amount.")
async def prebooking_estimate_discover(value: PrebookingDiscoveryRequest, request: Request):
    staff = await _staff.require_staff(request)
    checked_on = (value.service_date or date.fromisoformat(today())).isoformat()
    if not date.fromisoformat(today()) <= date.fromisoformat(checked_on) <= date.fromisoformat(today()) + timedelta(days=365):
        raise HTTPException(422, "Choose a prospective service date within one year.")
    if (os.getenv("STEDI_EXECUTION_MODE", "off") != "commercial_pilot"
            or os.getenv("STEDI_LIVE_ELIGIBILITY_ENABLED", "false").lower() != "true"):
        return JSONResponse({"status": "unavailable", "message": "Live Stedi discovery is disabled for this clinic."}, headers=_staff.NO_STORE)
    try:
        config = await run_in_threadpool(configuration, staff["practice_id"], staff["practice_name"])
        api_key = await run_in_threadpool(stedi_financial.credentials, staff["practice_id"])
    except Exception:
        config, api_key = None, None
    if not config or not api_key:
        return JSONResponse({"status": "unavailable", "message": "The clinic provider or Stedi credential is unavailable."}, headers=_staff.NO_STORE)
    clinic, contexts = config
    context = next((row for row in contexts if row.get("id") == value.network_context_id
                    and row.get("status") == "verified"), None)
    if value.network_context_id and context is None:
        raise HTTPException(422, "Choose a current clinic provider and location.")
    npi = (context or {}).get("rendering_npi") or clinic.get("npi")
    try:
        answer = await prebooking_discovery.lookup({
            "given_name": value.given_name.strip(), "family_name": value.family_name.strip(),
            "birth_date": value.birth_date.isoformat(), "member_id": value.member_id.strip(),
            "service_date": checked_on, "discovery_id": value.discovery_id}, npi, api_key)
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        answer = {"status": "unavailable", "message": "Stedi discovery did not complete; check Stedi activity before trying again."}
    return JSONResponse(answer, headers=_staff.NO_STORE)
