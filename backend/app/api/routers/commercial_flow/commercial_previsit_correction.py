"""One corrected Stedi inquiry for an eCW visit, with protected source evidence."""

from copy import deepcopy

from app.insurance import commercial, identity, stedi_correction


async def saved_correction(api, case: dict, body: dict, payer: dict) -> stedi_correction.Correction | None:
    """Use the original visit slot and the checksum-verified response as the source."""
    saved = case.get('previsit') or {}
    if (saved.get('request_state') != 'complete' or saved.get('benefit_source') == 'eCW saved eligibility'
            or not case.get('previsit_raw_object_key') or not case.get('previsit_raw_sha256')):
        return None
    try:
        payload = await api.run_in_threadpool(api.object_store.verified_json,
            case['previsit_raw_object_key'], case['previsit_raw_sha256'])
    except Exception:
        return None
    return stedi_correction.correction(body, payload, payer)


def corrected_bodies(change: stedi_correction.Correction) -> tuple[dict, dict]:
    """Keep the confirmed identity for linked service and administrator requests."""
    basic = deepcopy(change.body)
    basic['subscriber'].pop('additionalInformation', None)
    for person in (basic['subscriber'], basic.get('dependent') or {}):
        person.pop('address', None)
        person.pop('gender', None)
    return change.body, basic


async def corrected_post(api, client, headers: dict, change: stedi_correction.Correction,
                         payer: dict, case: dict, session: dict, result: dict | None, original: dict | None,
                         *, journal: str = 'previsit'):
    """Reserve the corrected request before sending it and keep both receipts distinct."""
    evidence = {'fields': list(change.fields), 'request_sha256': change.fingerprint}
    if original is not None:
        raw = api.json.dumps(original).encode()
        evidence['source_object_key'] = await api.run_in_threadpool(api.object_store.put_staff_document,
            session['practice_id'], case['id'], f'{journal}-stedi-original.json', raw, 'application/json')
        evidence['source_sha256'] = api.hashlib.sha256(raw).hexdigest()
    else:
        evidence.update(source_object_key=case['previsit_raw_object_key'],
                        source_sha256=case['previsit_raw_sha256'])
    case[journal]['correction'] = evidence
    reserved = await api.run_in_threadpool(api._save, case, session, f'{journal}-stedi-correction-pending')
    case.update(reserved)
    response = await client.post(api.STEDI_URL, headers=headers, json=change.body)
    payload = response.json() if response.content else {}
    if response.is_error or not stedi_correction.confirms(change, payload, payer):
        if isinstance(payload, dict) and not commercial.eligibility_errors(payload):
            payload = {**payload, 'status': 'REJECTED'}
        return response, payload
    if result is None:
        result = case[journal]
    result['identity_correction'] = {'source': 'Stedi', 'fields': list(change.fields),
                                     'request_sha256': change.fingerprint}
    return response, payload


def corrected_coverage(coverage: dict, result: dict, payload: dict) -> dict:
    """Use the verified payer spelling for the protection lookup only."""
    correction = result.get('identity_correction') or {}
    if (correction.get('source') != 'Stedi' or not correction.get('request_sha256')
            or payload.get('dependent') or payload.get('dependents')):
        return coverage
    person = commercial.payer_person(payload.get('subscriber') or {})
    if (not coverage.get('member_id') or not coverage.get('patient_birth_date')
            or identity.normalized(person.get('memberId')) != identity.normalized(coverage.get('member_id'))
            or identity.birth_date(person.get('dateOfBirth')) != identity.birth_date(coverage.get('patient_birth_date'))):
        return coverage
    return {**coverage, 'patient_first': person['firstName'], 'patient_last': person['lastName']}


def policy_changed(recorded: dict, discovered: dict) -> bool:
    """Discovery is a lead when it changes a submitted policy field."""
    for key in ('member_id', 'subscriber_first', 'subscriber_last', 'subscriber_birth_date',
                'group_number', 'plan_number', 'patient_first', 'patient_last', 'patient_birth_date'):
        normalize = identity.birth_date if key.endswith('birth_date') else identity.normalized
        if discovered.get(key) and normalize(recorded.get(key)) != normalize(discovered[key]):
            return True
    return (recorded.get('relationship') in ('18', 'self')) != (discovered.get('relationship') in ('18', 'self'))
