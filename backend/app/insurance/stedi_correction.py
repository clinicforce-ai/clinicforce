"""Reconcile a Stedi inquiry with the payer's registered patient and policy."""

from copy import deepcopy
from dataclasses import dataclass
from datetime import date
import hashlib
import json

from app.insurance import commercial, identity, prebooking_requirements, stedi_payers


@dataclass(frozen=True)
class Correction:
    body: dict
    fields: tuple[str, ...]

    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(json.dumps(self.body, sort_keys=True).encode()).hexdigest()


def _route_matches(body: dict, payload: dict, payer: dict) -> bool:
    route = str(body.get('payerId') or '')
    returned = {str(payload[key]) for key in ('payerId', 'tradingPartnerServiceId') if payload.get(key)}
    if not route or not returned or any(
            not isinstance(payload.get(key) or {}, dict) for key in ('provider', 'subscriber', 'dependent')):
        return False
    for role in ('subscriber', 'dependent'):
        person = payload.get(role) or {}
        name = person.get('name') or {}
        if not isinstance(name, dict) or not isinstance(name.get('person') or {}, dict):
            return False
        if not isinstance(person.get('additionalInformation') or {}, dict):
            return False
    if str(payload.get('status') or '').upper() in {'ERROR', 'FAILED', 'REJECTED'}:
        return False
    if stedi_payers.original_medicare_route({'stediId': route}):
        return stedi_payers.original_medicare_271(payload)
    if stedi_payers.original_medicare_271(payload):
        return False
    aliases = {'KMQTZ': '87726', 'QDTRP': '84980'}
    allowed = {route, aliases.get(route)}
    if prebooking_requirements.route_contains(payer, route):
        allowed.update(prebooking_requirements.route_ids(payer))
    return all(identifier in allowed or identity.normalized(identifier) in allowed for identifier in returned)


def _person_matches(sent: dict, returned: dict, same_member: bool) -> bool:
    """Require independent anchors before a changed field can direct a new inquiry."""
    original = commercial.payer_person(sent)
    actual = commercial.payer_person(returned)
    names = [bool(identity.normalized(original[key]))
             and identity.normalized(original[key]) == identity.normalized(actual[key])
             for key in ('firstName', 'lastName')]
    old_birth = identity.birth_date(original['dateOfBirth'])
    new_birth = identity.birth_date(actual['dateOfBirth'])
    try:
        if date.fromisoformat(new_birth) > date.today():
            return False
    except ValueError:
        return False
    same_birth = bool(old_birth and old_birth == new_birth)
    return (same_member and same_birth and any(names)
            or all(names) and (same_birth or same_member and bool(new_birth)))


def _set(target: dict, key: str, value: object, field: str, changes: list[str]) -> None:
    if not isinstance(value, str) or not value.strip():
        return
    normalize = identity.birth_date if key == 'dateOfBirth' else identity.normalized
    if normalize(value) and normalize(target.get(key)) != normalize(value):
        target[key] = value.strip()
        changes.append(field)


def selected_policy(coverage: dict) -> bool:
    """A selected policy can be checked independently of the other policies on file."""
    return bool(coverage.get('member_id') and coverage.get('active_coverages')
                and (coverage.get('coverage_id') or coverage['active_coverages'] == 1))


def single_policy(coverage: dict) -> bool:
    return coverage.get('active_coverages') == 1 and not coverage.get('other_active_coverage')


def _plan_identifiers(payload: dict) -> dict:
    plan = commercial.plan_details(payload)
    hints = payload['subscriber'].get('additionalInformation') or {}
    return {key: plan.get(key) or hints.get(hint)
            for key, hint in [('group_number', 'groupNumber'), ('plan_number', 'planNumber')]}


def _relationship_change(body: dict, payload: dict, payer: dict) -> Correction | None:
    """Use a different subscriber slot only when the same patient is explicitly returned."""
    patient = body.get('dependent') or body['subscriber']
    insured = payload.get('dependent') or payload['subscriber']
    expected, actual = commercial.payer_person(patient), commercial.payer_person(insured)
    if not all(identity.normalized(expected[key]) and identity.normalized(expected[key]) == identity.normalized(actual[key])
               for key in ('firstName', 'lastName')):
        return None
    if (not _person_matches(patient, insured, True)
            or identity.birth_date(expected['dateOfBirth']) != identity.birth_date(actual['dateOfBirth'])):
        return None
    corrected = deepcopy(body)
    subscriber = corrected['subscriber']
    if payload.get('dependent'):
        holder = commercial.payer_person(payload['subscriber'])
        if not all(holder.get(key) for key in ('firstName', 'lastName', 'dateOfBirth')):
            return None
        try:
            birth = date.fromisoformat(identity.birth_date(holder['dateOfBirth']))
        except ValueError:
            return None
        if birth > date.today():
            return None
        corrected['dependent'] = {key: subscriber.pop(key) for key in ('name', 'dateOfBirth', 'address', 'gender') if key in subscriber}
        subscriber['name'] = {'person': {key: holder[key] for key in ('firstName', 'lastName')}}
        subscriber['dateOfBirth'] = birth.isoformat()
    else:
        subscriber.update(corrected.pop('dependent'))
    additional = correction(corrected, payload, payer)
    if additional:
        return Correction(additional.body, ('relationship', *additional.fields))
    return Correction(corrected, ('relationship',))


def correction(body: dict, payload: dict, payer: dict, *, allow_member_change: bool = True) -> Correction | None:
    """Return only material changes to submitted fields. Never change the encounter or provider."""
    if (not isinstance(payload, dict) or payload.get('_ecw_response') or payload.get('dependents')
            or not _route_matches(body, payload, payer) or commercial.eligibility_errors(payload)):
        return None
    expected_npi = (body.get('provider') or {}).get('npi')
    returned_npi = (payload.get('provider') or {}).get('npi')
    if not expected_npi or returned_npi and returned_npi != expected_npi:
        return None
    sent = body.get('subscriber') or {}
    returned = payload.get('subscriber') or {}
    member = identity.normalized(returned.get('memberId'))
    same_member = bool(member and member == identity.normalized(sent.get('memberId')))
    if not isinstance(returned.get('memberId'), str) or not member or not sent.get('memberId'):
        return None
    if bool(body.get('dependent')) != bool(payload.get('dependent')):
        if same_member and not stedi_payers.original_medicare_route({'stediId': body['payerId']}):
            return _relationship_change(body, payload, payer)
        return None
    if not _person_matches(sent, returned, same_member):
        return None
    if body.get('dependent') and not _person_matches(body['dependent'], payload['dependent'], same_member):
        return None
    if not same_member and (not allow_member_change or stedi_payers.original_medicare_route({'stediId': body['payerId']})):
        return None

    corrected = deepcopy(body)
    changes = []
    _set(corrected['subscriber'], 'memberId', returned.get('memberId'), 'member_id', changes)
    for role in ('subscriber', 'dependent'):
        if role not in corrected:
            continue
        target = corrected[role]
        person = commercial.payer_person(payload[role])
        name = (target.get('name') or {}).get('person') or {}
        for key in ('firstName', 'lastName', 'middleName'):
            if key in name:
                _set(name, key, person.get(key), role + '.' + key, changes)
        if target.get('dateOfBirth'):
            _set(target, 'dateOfBirth', identity.birth_date(person.get('dateOfBirth')), role + '.dateOfBirth', changes)
        if 'gender' in target and payload[role].get('gender') in ('MALE', 'FEMALE'):
            _set(target, 'gender', payload[role]['gender'], role + '.gender', changes)
        if target.get('address') and isinstance(payload[role].get('address'), dict):
            address = payload[role]['address']
            for key in ('addressLine1', 'addressLine2', 'city', 'state', 'postalCode', 'country'):
                if key in target['address']:
                    _set(target['address'], key, address.get(key), role + '.address.' + key, changes)
    hints = corrected['subscriber'].get('additionalInformation') or {}
    if hints:
        plan = _plan_identifiers(payload)
        for key, field in [('groupNumber', 'group_number'), ('planNumber', 'plan_number')]:
            if key in hints:
                _set(hints, key, plan.get(field), field, changes)
    return Correction(corrected, tuple(changes)) if changes else None


def confirms(change: Correction, payload: dict, payer: dict) -> bool:
    """A second reply must identify the corrected member and agree on the changed fields."""
    body = change.body
    if (not isinstance(payload, dict) or payload.get('_ecw_response') or not _route_matches(body, payload, payer)
            or commercial.eligibility_errors(payload) or payload.get('dependents')
            or bool(body.get('dependent')) != bool(payload.get('dependent'))):
        return False
    returned = payload.get('subscriber') or {}
    if not returned or identity.normalized(returned.get('memberId')) != identity.normalized(body['subscriber']['memberId']):
        return False
    if (payload.get('provider') or {}).get('npi') not in (None, body['provider']['npi']):
        return False
    for role in ('subscriber', 'dependent'):
        if role not in body:
            continue
        sent = commercial.payer_person(body[role])
        actual = commercial.payer_person(payload[role])
        if any(identity.normalized(sent[key]) != identity.normalized(actual[key])
               for key in ('firstName', 'lastName', 'middleName') if sent.get(key)):
            return False
        if sent.get('dateOfBirth') and identity.birth_date(sent['dateOfBirth']) != identity.birth_date(actual['dateOfBirth']):
            return False
    if correction(body, payload, payer):
        return False
    for field in change.fields:
        if field in ('plan_number', 'group_number'):
            if not _plan_identifiers(payload).get(field):
                return False
        elif '.address.' in field or field.endswith('.gender'):
            value = payload
            for key in field.split('.'):
                value = value.get(key) if isinstance(value, dict) else None
            if not value:
                return False
    return True
