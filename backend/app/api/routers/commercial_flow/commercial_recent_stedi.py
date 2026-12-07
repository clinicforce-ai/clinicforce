"""Recover a rejected visit from a recent, patient-bound Stedi account check."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone

from app.api.routers import commercial_estimator as _api

CHECKS_URL = 'https://manager.us.stedi.com/2024-04-01/eligibility-manager/eligibility-checks'
IDENTITY_CODES = {'65', '67', '71', '72', '73', '75'}


def _route(value: dict) -> str:
    return str(value.get('payerId') or value.get('tradingPartnerServiceId') or '')


def _person(payload: dict) -> dict:
    person = payload.get('subscriber') or {}
    return ((person.get('name') or {}).get('person') or person)


def _date(value: object) -> str:
    return _api.insurance_identity.birth_date(value)


def _recent_candidates(items: list[dict], case: dict, provider: dict, now: datetime) -> list[dict]:
    """Use list metadata to limit protected check reads, never to verify a policy."""
    context = case['previsit_context']
    inputs = context['inputs']
    patient = inputs.get('patient') or {}
    first = _api.insurance_identity.normalized(patient.get('patient_first_name'))
    last = _api.insurance_identity.normalized(patient.get('patient_last_name'))
    birth = _date(patient.get('patient_birth_date'))
    payer = str(context.get('payer_id') or '')
    provider_npis = {str(provider.get(key) or '') for key in ('rendering_npi', 'billing_npi')}
    provider_npis.discard('')
    matches = []
    if not all((first, last, birth, payer)):
        return matches
    for row in items[:100]:
        if not isinstance(row, dict) or row.get('isTest') is True or (row.get('outcome') or {}).get('checkResult') != 'ACTIVE':
            continue
        try:
            created = datetime.fromisoformat(str(row.get('createdAt')).replace('Z', '+00:00'))
        except ValueError:
            continue
        if not now - timedelta(hours=24) <= created <= now + timedelta(minutes=5):
            continue
        returned_last = _api.insurance_identity.normalized(row.get('subscriberLastName'))
        if (str((row.get('provider') or {}).get('npi') or '') not in provider_npis
                or _date(row.get('dateOfService')) != _date(inputs.get('service_date'))
                or _date(row.get('subscriberDateOfBirth')) != birth
                or _api.insurance_identity.normalized(row.get('subscriberFirstName')) != first
                or not (returned_last == last or _api.insurance_identity.one_name_edit(returned_last, last))):
            continue
        # Stedi's list uses its canonical ID; the request and response can use
        # the payer's 270 alias. Both must still be verified on full documents.
        if row.get('payerId') != payer and not (
                payer in {'KMQTZ', '87726'} and row.get('payerId') in {'KMQTZ', '87726'}
                and row.get('requestPayerId') == row.get('responsePayerId') == '87726'):
            continue
        if isinstance(row.get('id'), str) and _api.re.fullmatch(r'ec_[0-9a-f-]{36}', row['id']):
            matches.append(row)
    return matches[:8]


def _verified_documents(requested: dict, returned: dict, case: dict, provider: dict) -> bool:
    context = case['previsit_context']
    inputs = context['inputs']
    patient = inputs.get('patient') or {}
    requested_person, returned_person = _person(requested), _person(returned)
    normalize = _api.insurance_identity.normalized
    first = normalize(patient.get('patient_first_name'))
    last = normalize(patient.get('patient_last_name'))
    returned_last = normalize(returned_person.get('lastName'))
    encounter = requested.get('encounter') or {}
    service = (encounter.get('dates') or {}).get('service') or {}
    service_date = encounter.get('dateOfService') or (service.get('start') if isinstance(service, dict) else service)
    requested_member = (requested.get('subscriber') or {}).get('memberId')
    returned_member = (returned.get('subscriber') or {}).get('memberId')
    return bool(first and last and returned_member and not returned.get('errors')
        and normalize(requested_person.get('firstName')) == normalize(returned_person.get('firstName')) == first
        and normalize(requested_person.get('lastName')) == returned_last
        and (returned_last == last or _api.insurance_identity.one_name_edit(returned_last, last))
        and _date((requested.get('subscriber') or {}).get('dateOfBirth')) ==
            _date((returned.get('subscriber') or {}).get('dateOfBirth')) == _date(patient.get('patient_birth_date'))
        and (not requested_member or normalize(requested_member) == normalize(returned_member))
        and _api.re.fullmatch(r'\d{10}', str((requested.get('provider') or {}).get('npi') or ''))
        and _date(service_date) == _date(inputs.get('service_date'))
        and _route(requested) == _route(returned)
        and _route(requested) in {'87726', str(context.get('payer_id') or '')})


def _corrected_inputs(inputs: dict, returned: dict) -> dict:
    person = _person(returned)
    corrected = deepcopy(inputs)
    plan = _api.commercial.plan_details(returned)
    corrected['member_id'] = (returned.get('subscriber') or {}).get('memberId')
    corrected['patient']['patient_last_name'] = person['lastName']
    # Old eCW group/plan hints can cause another payer rejection. Use only
    # identifiers supplied by this matched, active payer response.
    for field in ('group_number', 'plan_number'):
        if plan.get(field):
            corrected[field] = plan[field]
        else:
            corrected.pop(field, None)
    corrected['subscriber'] = {**(corrected.get('subscriber') or {}),
        'firstName': person['firstName'], 'lastName': person['lastName'],
        'birthDate': _date((returned.get('subscriber') or {}).get('dateOfBirth'))}
    return corrected


def _policy_keys(verified: list[tuple[dict, dict]]) -> set[tuple[str, str]]:
    """Canonical list payer ID groups legacy and current endpoint aliases."""
    return {(str(row.get('payerId') or ''),
             _api.insurance_identity.normalized((item.get('subscriber') or {}).get('memberId')))
            for row, item in verified}


def apply_identity_review_status(result: dict, case: dict) -> None:
    """An empty search after identity rejection does not establish no coverage."""
    recovery = result.get('recovery') or {}
    source = (case.get('previsit_context') or {}).get('source') or {}
    if (recovery.get('outcome') == 'no_match' and recovery.get('raw_candidate_count') == 0
            and result.get('payment_mode') == 'insurance' and source.get('active_coverages') == 1
            and IDENTITY_CODES.intersection((result.get('eligibility_failure') or {}).get('codes') or [])):
        result['coverage_status'] = recovery['coverage_status'] = 'REVIEW_REQUIRED'
        recovery['message'] = ('The submitted subscriber identity was rejected. The empty search does not '
                               'establish absent coverage; ClinicForce is checking for a patient-matched Stedi policy.')


async def recover_recent_stedi_check(case: dict, session: dict, provider: dict) -> None:
    """Use one unique active account check; a missing/ambiguous result stays review."""
    context, recovery = case['previsit_context'], case.get('previsit_discovery') or {}
    failure = (context.get('result') or {}).get('eligibility_failure') or {}
    if (not IDENTITY_CODES.intersection(failure.get('codes') or [])
            or recovery.get('outcome') != 'no_match'
            or recovery.get('request_state') != 'complete'
            or recovery.get('raw_candidate_count') != 0
            or context['source'].get('active_coverages') != 1
            or not context['inputs'].get('member_id')
            or recovery.get('recent_check_state') not in {None, 'scheduled'}
            or recovery.get('reason_code') == 'multiple_active_policies'):
        return
    recovery['recent_check_state'] = 'checking'
    case['previsit_discovery'] = recovery
    case.update(await _api.run_in_threadpool(_api._save, case, session, 'recent-stedi-check-pending'))
    key = _api.stedi_financial.credentials(session['practice_id'])
    if not key:
        recovery['recent_check_state'] = 'unavailable'
        case.update(await _api.run_in_threadpool(_api._save, case, session, 'recent-stedi-check-unavailable'))
        return
    try:
        async with _api.httpx.AsyncClient(timeout=_api.httpx.Timeout(20, connect=5)) as client:
            listing = await client.get(CHECKS_URL, params={'pageSize': 100}, headers={'Authorization': key})
            listing.raise_for_status()
            rows = listing.json().get('items') or []
            candidates = _recent_candidates(rows, case, provider, datetime.now(timezone.utc))
            verified = []
            for row in candidates:
                base = CHECKS_URL + '/' + row['id']
                request, response = await _api.asyncio.gather(
                    client.get(base + '/request', headers={'Authorization': key}),
                    client.get(base + '/response', headers={'Authorization': key}))
                request.raise_for_status(); response.raise_for_status()
                requested = request.json().get('document') or {}
                returned = response.json().get('document') or {}
                if (str((requested.get('provider') or {}).get('npi') or '') !=
                        str((row.get('provider') or {}).get('npi') or '')
                        or not _verified_documents(requested, returned, case, provider)):
                    continue
                coverage = _api._coverage_snapshot(context['inputs'], context['source'])
                terms = _api._previsit_benefits(returned, coverage, context['inputs']['service_date'],
                    (requested.get('encounter') or {}).get('serviceTypeCodes') or _api._previsit_service_types(context['inputs']),
                    inputs=context['inputs'], source=context['source'])
                if terms.get('active') is True and terms.get('service_date_matches') is not False:
                    verified.append((row, returned))
    except (_api.httpx.HTTPError, ValueError, TypeError, AttributeError):
        recovery['recent_check_state'] = 'unavailable'
        case.update(await _api.run_in_threadpool(_api._save, case, session, 'recent-stedi-check-unavailable'))
        return
    policies = _policy_keys(verified)
    if len(policies) != 1:
        recovery['recent_check_state'] = 'ambiguous' if policies else 'not_found'
        recovery['reason_code'] = 'subscriber_identity_review'
        case.update(await _api.run_in_threadpool(_api._save, case, session, 'recent-stedi-check-review'))
        return
    row, returned = max(verified, key=lambda pair: pair[0].get('createdAt') or '')
    # The account check establishes the corrected subscriber identity. Always
    # request this visit's benefits with its own rendering provider and services.
    if verified:
        original = context['inputs']
        corrected = _corrected_inputs(original, returned)
        source = {**context['source'], 'payer_source': 'Stedi verified eligibility',
            'ecw_policy_correction': {'member_id': original.get('member_id'),
                                      'surname': (original.get('patient') or {}).get('patient_last_name'),
                                      'check_id': row['id']}}
        coverage = _api._coverage_snapshot(corrected, source)
        route = str(row.get('requestPayerId') or context.get('payer_id') or '')
        payer_id = str(context.get('payer_id') or row.get('payerId') or route)
        try:
            body = _api.stedi_request_body({'stedi_payer_id': route}, provider, coverage,
                corrected['service_date'], _api._payer_previsit_service_types(payer_id, corrected),
                place_of_service=corrected.get('place_of_service'))
            basic = _api.stedi_request_body({'stedi_payer_id': route}, provider, coverage,
                corrected['service_date'], _api._payer_previsit_service_types(payer_id, corrected),
                include_identity_hints=False, place_of_service=corrected.get('place_of_service'))
        except _api.commercial.CommercialError:
            recovery.update(recent_check_state='service_check_required', reason_code='subscriber_identity_review')
            case.update(await _api.run_in_threadpool(_api._save, case, session, 'recent-stedi-service-review'))
            return
        case['stedi_identity_correction'] = {'source_check_id': row['id'],
            'previous_member_id': original.get('member_id'), 'corrected_member_id': corrected.get('member_id'),
            'previous_surname': (original.get('patient') or {}).get('patient_last_name'),
            'corrected_surname': (corrected.get('patient') or {}).get('patient_last_name'),
            'state': 'pending', 'recorded_at': _api._now()}
        case.update(await _api.run_in_threadpool(_api._save, case, session, 'recent-stedi-correction-pending'))
        from app.api.routers.commercial_flow.commercial_previsit_submit import submit_previsit_eligibility
        result = deepcopy(context['result'])
        result.pop('eligibility_failure', None); result.pop('eligibility_error', None)
        result.update(issues=[], checked_at=None,
            stedi_payer={'name': str(result.get('payer') or 'UnitedHealthcare'), 'id': payer_id},
            requested_service_types=_api._payer_previsit_service_types(payer_id, corrected))
        await submit_previsit_eligibility(_api, payer={'stediId': payer_id,
            'displayName': str(result.get('payer') or 'UnitedHealthcare')}, provider=provider,
            api_key=key, session=session, case=case, result=result, coverage=coverage,
            inputs=corrected, source=source, background_tasks=None,
            requested_stc=result['requested_service_types'], body=body, basic_body=basic)
        state = (case.get('previsit') or {}).get('request_state')
        benefits = ((case.get('previsit_context') or {}).get('result') or {}).get('benefits') or {}
        bound = _api.insurance_identity.patient_benefits_bound(benefits.get('identity') or {})
        case['stedi_identity_correction']['state'] = (
            'verified' if state == 'complete' and benefits.get('active') is True
            and benefits.get('service_date_matches') is not False and bound
            else 'indeterminate' if state == 'indeterminate' else 'review')
        case.update(await _api.run_in_threadpool(_api._save, case, session, 'recent-stedi-correction-finished'))
        return
