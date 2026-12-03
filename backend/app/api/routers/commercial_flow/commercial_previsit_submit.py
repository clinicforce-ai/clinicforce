"""Submit previsit service inquiries after case and payer checks."""
from __future__ import annotations

from copy import deepcopy
from types import ModuleType
from app.api.routers.commercial_flow.commercial_previsit_requirements import check_cpt_authorization
from app.api.routers.commercial_flow.commercial_previsit_tpa import check_administrator
from app.insurance.stedi_benefits.linked import same_member_and_medical_plan as _same_member_and_medical_plan


def same_member_and_medical_plan(api: ModuleType, primary: dict, additional: dict) -> bool:
    """Bind separate service inquiries before their benefits share a visit."""
    return _same_member_and_medical_plan(primary, additional)


def needs_plus_medical_limits(api: ModuleType, payload: dict, service_date: str) -> bool:
    """Ask for general medical limits when a Plus office copay lacks a deductible."""
    names = [str(name).strip().upper() for name in api.commercial.plan_details(payload).get('names') or []]
    if names != ['PREFERRED PROVIDER OPTION PLUS MEDICAL']:
        return False
    office = api.commercial.normalize_stedi_271(payload, '98', False,
        service_date=service_date, office_visit=True)
    return (office.get('active') is True and office.get('service_date_matches') is not False
            and (office.get('copay_cents') or 0) > 0
            and office.get('deductible_applies') is not False
            and office.get('deductible_remaining_cents') is None)


async def recheck_payer_name(api: ModuleType, *, payload: dict, coverage: dict,
                             basic_body: dict, headers: dict, service_date: str,
                             service_type: str) -> tuple[dict, str]:
    """Ask once with the payer's name when only a self-member first name differs."""
    candidate = api.insurance_identity.payer_name_recheck_candidate(payload, coverage)
    if not candidate:
        return payload, 'not_needed'
    initial = api.commercial.normalize_stedi_271(payload, service_type, False,
                                                   service_date=service_date)
    if initial.get('active') is not True or initial.get('service_date_matches') is False:
        return payload, 'not_needed'
    retry_body = deepcopy(basic_body)
    retry_body['subscriber']['name']['person'] = candidate
    try:
        async with api.httpx.AsyncClient(timeout=api.httpx.Timeout(30, connect=5)) as client:
            response = await client.post(api.STEDI_URL, headers=headers, json=retry_body)
        verified = response.json()
    except (api.httpx.HTTPError, ValueError):
        return payload, 'indeterminate'
    if response.is_error or not isinstance(verified, dict) or api.commercial.eligibility_errors(verified):
        return payload, 'rejected'
    first_plan = api.commercial.plan_details(payload)
    second_plan = api.commercial.plan_details(verified)
    confirmed = api.commercial.normalize_stedi_271(verified, service_type, False,
                                                    service_date=service_date)
    if (not same_member_and_medical_plan(api, payload, verified)
            or first_plan.get('group_number') and first_plan['group_number'] != second_plan.get('group_number')
            or first_plan.get('plan_number') and first_plan['plan_number'] != second_plan.get('plan_number')
            or confirmed.get('active') is not True or confirmed.get('service_date_matches') is False
            or not api.insurance_identity.payer_name_recheck_candidate(verified, coverage)):
        return payload, 'unconfirmed'
    return {**verified, '_payer_name_recheck': {'confirmed': True},
            '_payer_name_initial': payload}, 'confirmed'


async def submit_previsit_eligibility(api: ModuleType, *, payer: dict, provider: dict,
                                      api_key: str, session: dict, case: dict,
                                      result: dict, coverage: dict, inputs: dict,
                                      source: dict, background_tasks,
                                      requested_stc: list[str], body: dict,
                                      basic_body: dict, card_candidate: dict | None = None) -> dict:
    """Persist pending before the paid request and retain indeterminate outcomes."""
    payer_id = payer['stediId']
    rendering_npi = provider['rendering_npi']
    rendering_first = provider['rendering_first']
    rendering_last = provider['rendering_last']
    billing_npi = provider['billing_npi']
    cms_route = api.stedi_payers.original_medicare_route(payer)
    if api.stedi_payers.original_medicare_routing_conflict(payer,
            product=str(source.get('plan') or ''), issuer=str(source.get('payer') or '')):
        result['eligibility_failure'] = {'kind': 'payer_routing_unresolved',
            'title': 'Medicare Advantage payer route needed',
            'detail': 'This policy identifies a plan issuer or Medicare Advantage product, but the selected route is CMS HETS.',
            'action': 'Select the actual insurer’s supported Stedi eligibility route before requesting benefits.',
            'codes': []}
        result['issues'].append(result['eligibility_failure']['action'])
        case['previsit'] = {'request_state': 'not_requested'}
        result['benefits'] = api._previsit_benefits({}, coverage, inputs['service_date'])
        await api.run_in_threadpool(api._finish_previsit, result, case, inputs, source, None, session, payer_id)
        await api.run_in_threadpool(api._save, case, session, 'previsit-payer-route-review')
        return result
    if cms_route and not source.get('_request_ip_chain'):
        result['eligibility_failure'] = {'kind': 'request_trace_unavailable',
            'title': 'Medicare request trace unavailable',
            'detail': 'The originating network IP chain required for CMS HETS was not available.',
            'action': 'Retry from the clinic application after the request network trace is available.', 'codes': []}
        result['issues'].append(result['eligibility_failure']['action'])
        case['previsit'] = {'request_state': 'not_requested'}
        result['benefits'] = api._previsit_benefits({}, coverage, inputs['service_date'])
        await api.run_in_threadpool(api._finish_previsit, result, case, inputs, source, None, session, payer_id)
        await api.run_in_threadpool(api._save, case, session, 'previsit-cms-trace-required')
        return result
    headers = {'Authorization': api_key, 'Content-Type': 'application/json'}
    if cms_route:
        headers['X-Forwarded-For'] = source['_request_ip_chain']
    if api.stedi_payers.enrollment_required(payer):
        npi = billing_npi if cms_route else (
            rendering_npi if rendering_first and rendering_last and rendering_npi else billing_npi)
        enrollment = await api.stedi_payers.eligibility_enrollment(payer_id, npi, api_key)
        result['enrollment'] = {**enrollment, 'payer_id': payer_id, 'provider_npi': npi,
                                'route': 'original_medicare_hets' if cms_route
                                else 'payer_specific_eligibility'}
        if enrollment['status'] != 'LIVE':
            result['eligibility_failure'] = api._enrollment_failure(result['enrollment'])
            result['issues'].append(result['eligibility_failure']['action'])
            case['previsit'] = {'request_state': 'not_requested'}
            result['benefits'] = api._previsit_benefits({}, coverage, inputs['service_date'])
            await api.run_in_threadpool(api._finish_previsit, result, case, inputs, source, None, session, payer_id)
            case['previsit_discovery'] = {'request_state': 'not_requested', 'recovery_requested': True}
            case = await api.run_in_threadpool(api._save, case, session, 'previsit-enrollment-required')
            return await api._start_previsit_recovery(case, session, provider, background_tasks)
    case.pop('previsit_discovery', None)
    case.pop('previsit_cob', None)
    case["previsit"] = {"request_state": "pending"}
    case = await api.run_in_threadpool(api._save, case, session, "previsit-stedi-pending")
    api.collection_event('eligibility_requested', practice_id=session['practice_id'], intake_id=(session.get('intake') or {}).get('id'),
                     case_id=case['id'], stage='eligibility', source='stedi', count=len(requested_stc))
    try:
        async with api.httpx.AsyncClient(timeout=api.httpx.Timeout(30, connect=5)) as client:
            response, payload, _ = await api._post_stedi_eligibility(
                client, headers, body, basic_body)
    except (api.httpx.HTTPError, ValueError):
        case["previsit"] = {"request_state": "indeterminate"}
        await api.run_in_threadpool(api._save, case, session, "previsit-stedi-indeterminate")
        api.collection_event('eligibility_indeterminate', practice_id=session['practice_id'], intake_id=(session.get('intake') or {}).get('id'),
                         case_id=case['id'], stage='eligibility', reason_code='transport_or_parse_error')
        result["issues"].append("The Stedi request outcome is unknown. Clinic staff must check payer activity before retrying.")
        return result
    demographic_unresolved = bool(not coverage.get('member_id') and isinstance(payload, dict)
                                  and not api.stedi_discovery.candidate_identity(payload, inputs))
    if response.is_error or not isinstance(payload, dict) or str(payload.get("status", "")).upper() in {"ERROR", "FAILED", "REJECTED"} or api.commercial.eligibility_errors(payload) or demographic_unresolved:
        case["previsit"] = {"request_state": "rejected", "identity_retry_version": 1}
        if isinstance(payload, dict):
            raw_bytes = api.json.dumps(payload).encode()
            case["previsit_raw_object_key"] = await api.run_in_threadpool(
                api.object_store.put_staff_document, session["practice_id"], case["id"],
                "previsit-stedi-error.json", raw_bytes, "application/json")
            case["previsit_raw_sha256"] = api.hashlib.sha256(raw_bytes).hexdigest()
        failure = api.commercial.eligibility_failure(payload if isinstance(payload, dict) else {})
        if demographic_unresolved and not api.commercial.eligibility_errors(payload):
            failure = {'kind': 'member_identity_unresolved', 'title': 'Demographic lookup needs recovery',
                'detail': 'The payer did not return matching patient identity and a usable subscriber ID.',
                'action': 'Continuing through card and insurance discovery recovery.', 'codes': []}
        if not coverage.get('member_id'):
            case['previsit_discovery'] = {'request_state': 'not_requested', 'recovery_requested': True}
        api.collection_event('eligibility_rejected', practice_id=session['practice_id'], intake_id=(session.get('intake') or {}).get('id'),
                         case_id=case['id'], stage='eligibility', source='stedi', http_status=response.status_code,
                         reason_code=failure.get('kind'))
        failure['attempted_at'] = api._now()
        result['eligibility_failure'] = failure
        result['eligibility_error'] = failure['kind']
        result['issues'].append(f"{failure['title']}. {failure['action']}")
        result['benefits'] = api._previsit_benefits({}, coverage, inputs['service_date'])
        await api.run_in_threadpool(api._finish_previsit, result, case, inputs, source, None, session, payer_id)
        result['response_reference'] = payload.get('id') if isinstance(payload, dict) else None
        # Planned services remain editable; failed benefits cannot be verified away.
        case = await api.run_in_threadpool(api._save, case, session, "previsit-stedi-rejected")
        return await api._start_previsit_recovery(case, session, provider, background_tasks)
    inquiry_state = 'complete'
    payload, name_recheck = await recheck_payer_name(
        api, payload=payload, coverage=coverage, basic_body=basic_body,
        headers=headers, service_date=inputs['service_date'],
        service_type=requested_stc[0])
    if name_recheck == 'confirmed':
        payer_person = api.commercial.payer_person(payload['subscriber'])
        for request_body in (body, basic_body):
            request_body['subscriber']['name']['person'] = {
                'firstName': payer_person['firstName'], 'lastName': payer_person['lastName']}
    if name_recheck in {'indeterminate', 'rejected', 'unconfirmed'}:
        inquiry_state = 'partial'
        result['issues'].append('The payer-name recheck did not confirm this member and visit. '
                                'Check payer activity and reconcile the name before collecting.')
    optional_medical_limits = (payer_id == 'QDTRP' and requested_stc == ['98']
        and inquiry_state == 'complete' and needs_plus_medical_limits(api, payload, inputs['service_date']))
    if optional_medical_limits:
        requested_stc = [*requested_stc, '30']
        result['requested_service_types'] = requested_stc
    supplemental_note = None
    if ((payer_id == 'QDTRP' and len(requested_stc) > 1)
            or (payer_id == 'HGJLR' and '73' in requested_stc)):
        linked = {}
        for stc in (requested_stc[1:] if payer_id == 'QDTRP' else ['73']):
            next_body, next_basic = deepcopy(body), deepcopy(basic_body)
            for request_body in (next_body, next_basic):
                request_body['encounter']['services'] = [{'system': 'STC', 'value': stc}]
            try:
                async with api.httpx.AsyncClient(timeout=api.httpx.Timeout(30, connect=5)) as client:
                    extra_response, extra, _ = await api._post_stedi_eligibility(
                        client, headers,
                        next_body, next_basic)
            except (api.httpx.HTTPError, ValueError):
                if optional_medical_limits and stc == '30':
                    supplemental_note = 'General medical limit inquiry outcome is unknown; the office copay remains provisional.'
                else:
                    inquiry_state = 'indeterminate'
                    result['issues'].append('A separate service benefit inquiry has an unknown outcome. Check payer activity before retrying.')
                break
            normalized = (api.commercial.normalize_stedi_271(extra, stc, False,
                service_date=inputs['service_date']) if isinstance(extra, dict) else {})
            if (extra_response.is_error or not isinstance(extra, dict)
                    or api.commercial.eligibility_errors(extra)
                    or not same_member_and_medical_plan(api, payload, extra)
                    or normalized.get('active') is not True
                    or normalized.get('service_date_matches') is False):
                if optional_medical_limits and stc == '30':
                    rejected_for_date = (isinstance(extra, dict) and any(
                        str(error.get('code') or '') == '62'
                        for error in api.commercial.eligibility_errors(extra)))
                    supplemental_note = ('General medical limit inquiry was rejected for the visit date (payer code 62); '
                        'the office copay remains provisional.' if rejected_for_date else
                        'General medical limit inquiry did not return matching visit-date benefits; the office copay remains provisional.')
                else:
                    inquiry_state = 'partial'
                    result['issues'].append('A separate service benefit inquiry did not establish matching active medical coverage for this visit.')
                break
            linked[stc] = extra
        if linked:
            payload = {**payload, '_service_payloads': linked}
    administrator, administrator_state = await check_administrator(api, primary=payload,
        coverage=coverage, inputs=inputs, body=body, basic_body=basic_body,
        api_key=api_key, case=case, session=session)
    if administrator:
        payload = {**payload, '_service_payloads': {**(payload.get('_service_payloads') or {}), **administrator},
                   '_administrator_route': '81040'}
    if administrator_state != 'complete':
        inquiry_state = administrator_state
        result['issues'].append('The delegated plan administrator did not return complete matching office and medical benefits for this visit.')
    raw_bytes = api.json.dumps(payload).encode()
    raw_key = await api.run_in_threadpool(api.object_store.put_staff_document, session["practice_id"], case["id"],
                                      "previsit-stedi-271.json", raw_bytes, "application/json")
    benefits = api._previsit_benefits(payload, coverage, inputs["service_date"], requested_stc, inputs=inputs, source=source)
    if supplemental_note:
        benefits.setdefault('normalization_notes', []).append(supplemental_note)
    if inquiry_state != 'complete':
        benefits.setdefault('review_reasons', []).append(
            'Separate requested service inquiry evidence is unavailable for the combined visit.')
        benefits['requires_review'] = True
        benefits.setdefault('source_errors', []).append({
            'path': 'separate_service_inquiry', 'kind': 'incomplete',
            'message': 'A required service inquiry did not return complete matching benefit evidence.'})
    result["benefits"] = benefits
    if card_candidate and api.stedi_discovery.card_followup_confirms(
            card_candidate, payload, inputs, payer_id, payer.get('primaryPayerId')):
        result['card_check']['payer_response_match'] = True
    result["checked_at"] = api._now()
    api.collection_event('eligibility_received', practice_id=session['practice_id'], intake_id=(session.get('intake') or {}).get('id'),
                     case_id=case['id'], stage='eligibility', source='stedi', http_status=response.status_code)
    await api.run_in_threadpool(api._finish_previsit, result, case, inputs, source, payload, session, payer_id)
    case["previsit"] = {"request_state": inquiry_state, "benefits": benefits,
                        "checked_at": result["checked_at"], "requested_service_types": requested_stc}
    case["previsit_raw_object_key"] = raw_key
    case["previsit_raw_sha256"] = api.hashlib.sha256(raw_bytes).hexdigest()
    if inquiry_state == 'complete':
        case = await check_cpt_authorization(api, result, case, payload, inputs, session, api_key)
    if inquiry_state == 'complete' and (case.get('cpt_authorization') or {}).get('state') == 'complete':
        await api.run_in_threadpool(api._finish_previsit, result, case, inputs, source, payload, session, payer_id)
    saved_case = await api.run_in_threadpool(api._save, case, session, "previsit-stedi-complete")
    if api.insurance_identity.unresolved_policy_difference(benefits.get('identity')):
        saved_case['previsit_discovery'] = {'request_state': 'not_requested', 'recovery_requested': True}
        return await api._start_previsit_recovery(saved_case, session, provider, background_tasks)
    if benefits.get('active') is False:
        saved_case['previsit_discovery'] = {'request_state': 'not_requested', 'recovery_requested': True}
        result.update(eligibility_error='coverage_inactive', eligibility_failure={
            'kind': 'coverage_inactive', 'title': 'Searching for current coverage',
            'detail': 'The known policy returned inactive coverage. Continuing through insurance recovery.',
            'action': 'Searching for active medical coverage for this appointment.', 'codes': []})
        return await api._start_previsit_recovery(saved_case, session, provider, background_tasks)
    if benefits.get('has_secondary'):
        await api._check_previsit_cob(saved_case, session, provider, payer=payer,
                                      payload=payload, api_key=api_key)
        return api._previsit_result(saved_case, session['practice_id'])
    result["revision"] = saved_case.get("revision", 0)
    return result
