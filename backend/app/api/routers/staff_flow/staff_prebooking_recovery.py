"""One payer inquiry per request for bounded pre-booking identity recovery."""

from __future__ import annotations

import os
import re
from uuid import UUID

import httpx
from fastapi import HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from app.api.routers import staff as _staff
from app.api.schemas.prebooking import PrebookingRecoveryRequest, PrebookingRecoveryResponse
from app.core import clinic_store, prebooking_recovery_store
from app.insurance import commercial, prebooking, prebooking_requirements, stedi, stedi_financial, stedi_payers
from app.insurance.prebooking_bootstrap import today


def recovery_result(payload: dict, details: dict, outcome: str) -> dict:
    """Accept only a payer person bound to the original member ID and DOB."""
    codes = sorted({str(row.get(key)) for row in commercial.eligibility_errors(payload)
                    for key in ('code', 'errorCode', 'industryCode')
                    if re.fullmatch(r'[0-9]{2}', str(row.get(key) or ''))})
    check_id = payload.get('id') if isinstance(payload.get('id'), str) and re.fullmatch(r'ec_[A-Za-z0-9-]{1,80}', payload['id']) else None
    if outcome != 'complete' or codes:
        return {'status': 'unresolved', 'check_id': check_id, 'error_codes': codes,
                'message': 'The payer did not identify one patient for this retry.'}
    bound = prebooking.fill_payer_name(payload, {**details, 'given_name': '', 'family_name': ''})
    if (not bound['given_name'] or not bound['family_name']
            or not prebooking.matches_identity(payload, {**bound, 'relationship': 'self'})):
        return {'status': 'unresolved', 'check_id': check_id, 'error_codes': codes,
                'message': 'The payer reply did not bind both the original member ID and birth date to one named person.'}
    coverage = prebooking.evaluate(payload, {**bound, 'relationship': 'self'}, today())
    if coverage['status'] not in {'active_today', 'inactive_today'}:
        return {'status': 'unresolved', 'check_id': check_id, 'error_codes': codes,
                'message': 'The payer did not return a clear coverage status for this person.'}
    return {'status': 'matched', 'check_id': check_id, 'error_codes': codes,
            'given_name': bound['given_name'], 'family_name': bound['family_name'],
            'message': 'The payer returned one member-bound patient. The visit estimate can be checked again.'}


@_staff.router.post('/prebooking-estimate/recovery-check', response_model=PrebookingRecoveryResponse,
    description='Run one STC 30 identity-recovery inquiry with a staff-supplied name and selected payer. An applicable commercial variant may omit member ID or birth date from the 270. Original Medicare always requires MBI and subscriber names, but a result is matched only when the 271 returns the original member ID and DOB for one named person. No patient, appointment or saved estimate is created. Stop after three targeted attempts per workflow; uncertain requests require Stedi activity review before retry.')
async def prebooking_recovery_check(value: PrebookingRecoveryRequest, request: Request):
    actor = await _staff.require_staff(request)
    if (os.getenv('STEDI_EXECUTION_MODE', 'off') != 'commercial_pilot'
            or os.getenv('STEDI_LIVE_ELIGIBILITY_ENABLED', 'false').lower() != 'true'):
        raise HTTPException(503, 'Live Stedi eligibility is not enabled for this clinic.')
    api_key = await run_in_threadpool(stedi_financial.credentials, actor['practice_id'])
    if not api_key:
        raise HTTPException(503, 'The clinic Stedi credential is unavailable.')
    clinic = await run_in_threadpool(clinic_store.get_for_practice, actor['practice_id'], actor['practice_name'])
    if not clinic_store.valid_npi(str(clinic.get('npi') or '')):
        raise HTTPException(503, 'The clinic NPI is unavailable.')
    try:
        payer = await stedi_payers.search_payer('', [value.payer_id], api_key)
    except (httpx.HTTPError, ValueError, TypeError):
        raise HTTPException(503, 'The insurer directory is unavailable.') from None
    if not payer or payer.get('stediId') != value.payer_id:
        raise HTTPException(422, 'Select a valid insurer from the directory.')
    if (payer.get('transactionSupport') or {}).get('eligibilityCheck') == 'NOT_SUPPORTED':
        return JSONResponse({'status': 'unavailable', 'message': 'This insurer does not support a live Stedi eligibility check.'}, headers=_staff.NO_STORE)
    if stedi_payers.enrollment_required(payer):
        try:
            enrolled = await stedi_payers.eligibility_enrolled(value.payer_id, clinic['npi'], api_key)
        except (httpx.HTTPError, ValueError, TypeError):
            raise HTTPException(503, 'Stedi enrollment status could not be confirmed.') from None
        if not enrolled:
            raise HTTPException(503, stedi_payers.enrollment_error(payer))
    details = value.model_dump(mode='json')
    chain = None
    if stedi_payers.original_medicare_route(payer):
        from app.api.routers.staff_flow.staff_prebooking import origin_ip_chain

        details = prebooking_requirements.normalize_member(details, payer)
        if value.variant == "without_member" or prebooking_requirements.missing(details, payer):
            raise HTTPException(422, "An Original Medicare recovery inquiry requires a valid MBI and subscriber names.")
        if not (chain := origin_ip_chain(request)):
            raise HTTPException(422, "ClinicForce could not establish the request's Medicare network trace.")
    body = prebooking.request_body({**details, 'relationship': 'self'}, payer, {'npi': clinic['npi']})
    if value.variant == 'without_member':
        body['subscriber'].pop('memberId', None)
    elif value.variant == 'without_birth_date':
        body['subscriber'].pop('dateOfBirth', None)
    response = await stedi.Client(stedi.Settings('production', api_key), forwarded_for=chain).check(body)
    if response.get('outcome') == 'unavailable':
        return JSONResponse({'status': 'unavailable', 'message': 'The inquiry may have reached Stedi. Check Stedi activity before another attempt.'}, headers=_staff.NO_STORE)
    payload = response.get('payload') if isinstance(response.get('payload'), dict) else {}
    return JSONResponse(recovery_result(payload, details, response.get('outcome', '')), headers=_staff.NO_STORE)


@_staff.router.get("/prebooking-estimate/recovery/{job_id}", description="Read a pending or completed estimate as the staff member who started recovery. A running job may include a supported copay_preview with amount_cents and scope. The completed decision supersedes the preview. Polling never submits a payer inquiry.")
async def get_prebooking_recovery(job_id: UUID, request: Request):
    actor = await _staff.require_staff(request)
    record = await run_in_threadpool(prebooking_recovery_store.read, str(job_id),
                                     actor["id"], False, actor["practice_id"])
    if not record:
        raise HTTPException(404, "Pre-booking recovery not found.")
    return JSONResponse(record, headers=_staff.NO_STORE)
