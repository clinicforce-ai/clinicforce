"""Read recent exact eligibility receipts to reconcile interrupted submissions."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re

import httpx

from app.insurance import identity
from app.insurance.stedi_request_scope import same_request

ROOT = 'https://manager.us.stedi.com/2024-04-01/eligibility-manager/eligibility-checks'


async def reconcile(client, body, *, reserved_at: str, aliases: dict | None = None):
    """No POST. Require a unique exact manager receipt within this submission window."""
    settings = getattr(client, 'settings', None)
    if not settings or settings.mode != 'production' or not settings.api_key or client.transport is not None:
        return None
    try:
        cutoff = datetime.fromisoformat(reserved_at.replace('Z', '+00:00'))
        if cutoff.tzinfo is None:
            return None
    except (ValueError, TypeError, AttributeError):
        return None
    latest = cutoff + timedelta(minutes=15)
    params, found, seen = {'pageSize': 100}, [], set()
    subscriber = body.get('subscriber') or {}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(4, connect=2), headers={'Authorization': settings.api_key}) as reader:
            for _ in range(4):
                result = await reader.get(ROOT, params=params)
                result.raise_for_status()
                data = result.json()
                for row in data.get('items') or []:
                    receipt = row.get('id') or ''
                    if (row.get('isTest') or receipt in seen or not re.fullmatch(r'ec_[A-Za-z0-9-]{1,80}', receipt)
                            or (row.get('provider') or {}).get('npi') != (body.get('provider') or {}).get('npi')
                            or identity.normalized(row.get('subscriberMemberId')) != identity.normalized(subscriber.get('memberId'))
                            or identity.birth_date(row.get('subscriberDateOfBirth')) != identity.birth_date(subscriber.get('dateOfBirth'))):
                        continue
                    seen.add(receipt)
                    try:
                        submitted = datetime.fromisoformat(str(row.get('submittedAt') or row.get('createdAt') or '').replace('Z', '+00:00'))
                        if not submitted.tzinfo or not cutoff <= submitted <= latest:
                            continue
                    except (ValueError, TypeError):
                        continue
                    original = await reader.get(f'{ROOT}/{receipt}/v4/request')
                    original.raise_for_status()
                    if not same_request(original.json()['document'], body, aliases):
                        continue
                    response = await reader.get(f'{ROOT}/{receipt}/v4/response')
                    response.raise_for_status()
                    payload = response.json()['document']
                    if isinstance(payload, dict) and payload.get('id') in (None, receipt):
                        found.append({**payload, 'id': receipt})
                token = data.get('nextPageToken')
                if not token:
                    break
                if token == params.get('pageToken'):
                    return None
                params['pageToken'] = token
            else:
                return None  # A partial history scan cannot establish receipt uniqueness.
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        return None
    if len(found) == 1:
        return {'outcome': 'complete', 'http_status': 200, 'payload': found[0], 'submission_state': 'reconciled'}
    return None


def _dated_scope(body: dict, day: str, *, submitted_at: str | None = None) -> dict | None:
    """Normalize explicit and implicit *same-day* service scopes without extending ranges."""
    import copy
    import os
    from zoneinfo import ZoneInfo

    scoped = copy.deepcopy(body)
    encounter = scoped.get('encounter') or {}
    dates = encounter.get('dates') or {}
    service = dates.get('service') or {}
    if service:
        if (identity.birth_date(service.get('start')) != day
                or service.get('end') and identity.birth_date(service['end']) != day):
            return None
    elif submitted_at is not None:
        try:
            submitted = datetime.fromisoformat(submitted_at.replace('Z', '+00:00'))
            if not submitted.tzinfo or submitted.astimezone(ZoneInfo(os.getenv('COMMERCIAL_PRACTICE_TIMEZONE', 'America/New_York'))).date().isoformat() != day:
                return None
        except (ValueError, TypeError):
            return None
    encounter['dates'] = {**dates, 'service': {**service, 'start': day, 'end': day}}
    scoped['encounter'] = encounter
    return scoped


def _planned_request(original: dict, expected: dict, planned: dict) -> dict | None:
    """Reconstruct the medically selected request in its actual retained order."""
    import copy

    services = (original.get('encounter') or {}).get('services') or []
    if not isinstance(services, list) or not all(isinstance(row, dict) and row.get('system') == 'STC' for row in services):
        return None
    codes = sorted(row.get('value') or '' for row in services)
    if codes != planned['service_types'] and not (planned.get('office_only') and codes == ['98']):
        return None
    scoped = copy.deepcopy(expected)
    if planned.get('office_only'):
        # Preserve the submitted demographics and require independent corroboration below.
        subscriber = original.get('subscriber') or {}
        if set(subscriber) - {'memberId', 'dateOfBirth', 'name', 'address', 'gender', 'additionalInformation'}:
            return None
        extra = subscriber.get('additionalInformation')
        if extra is not None and (not isinstance(extra, dict) or set(extra) != {'groupNumber'}
                                  or not identity.normalized(extra['groupNumber'])):
            return None
        for key in ('address', 'gender', 'additionalInformation'):
            if key in subscriber:
                scoped['subscriber'][key] = subscriber[key]
        if not scoped['subscriber'].get('name') and subscriber.get('name'):
            scoped['subscriber']['name'] = subscriber['name']
        # Preserve omitted middle names only if the response confirms them.
        for field in ('subscriber', 'dependent'):
            supplied = ((original.get(field) or {}).get('name') or {}).get('person') or {}
            person = ((scoped.get(field) or {}).get('name') or {}).get('person') or {}
            if supplied.get('middleName') and person and not person.get('middleName'):
                person['middleName'] = supplied['middleName']
    scoped['encounter']['services'] = [{'system': 'STC', 'value': row['value']} for row in services]
    # A category-only office inquiry can omit POS. Preserve its original scope;
    # the returned individual benefit rows still require the planned POS.
    if (not planned.get('office_only') or codes != ['98']
            or 'placeOfService' in original['encounter']):
        scoped['encounter']['placeOfService'] = {'code': planned['pos']}
    return scoped


async def retained_exact(client, body: dict, *, day: str, aliases: dict | None = None, planned_visit: dict | None = None, general_matches: list[dict] | None = None) -> list[dict] | None:
    """Read all exact, same-day original request-bound receipts without submitting.

    None means history was incomplete; an empty list means no exact receipt.
    Callers independently validate returned patient/coverage/financial evidence
    and reconcile conflicts across all returned receipts.
    """
    from app.insurance import prebooking_271

    settings = getattr(client, 'settings', None)
    if not settings or settings.mode != 'production' or not settings.api_key or client.transport is not None:
        return None
    requested = _dated_scope(body, day)
    if requested is None:
        return None
    from app.insurance import prebooking_runtime

    member = identity.normalized((body.get('subscriber') or {}).get('memberId'))
    provider = (body.get('provider') or {}).get('npi')
    if not member or not provider:
        return None
    execution = prebooking_runtime.current.get()
    cache = execution.retained_request_history if execution else {}
    key = (member, provider, day)
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(4, connect=2), headers={'Authorization': settings.api_key}) as reader:
            if key not in cache:
                candidates = await _retained_requests(reader, member, provider, day)
                if candidates is None:
                    return None
                cache[key] = candidates
            matched = []
            for receipt, original_scope in cache[key]:
                expected = _planned_request(original_scope, requested, planned_visit) if planned_visit else requested
                exact = bool(expected and same_request(original_scope, expected, aliases))
                general = general_matches is not None and same_request(original_scope, requested, aliases)
                if not exact and not general:
                    continue
                response = await reader.get(f'{ROOT}/{receipt}/v4/response')
                response.raise_for_status()
                payload = response.json()['document']
                if not isinstance(payload, dict) or payload.get('id') not in (None, receipt):
                    return None
                if ((payload.get('provider') or {}).get('npi') not in (None, provider)
                        or not prebooking_271.raw_provider_npis(payload) <= {provider}):
                    return None
                bound = {**payload, 'id': receipt}
                if exact and planned_visit and planned_visit.get('office_only'):
                    if not _corroborated_office_receipt(original_scope, bound, day):
                        continue
                if exact:
                    matched.append(bound)
                if general:
                    general_matches.append(bound)
            return matched
    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
        return None


def _matching_address(submitted: dict, returned: dict) -> bool:
    if not isinstance(submitted, dict) or not isinstance(returned, dict):
        return False
    for field, value in submitted.items():
        left, right = identity.normalized(value), identity.normalized(returned.get(field))
        if (field == 'postalCode' and left.isdigit() and right.isdigit()
                and {len(left), len(right)} == {5, 9}):
            left, right = left[:5], right[:5]
        if left != right:
            return False
    return True


def _corroborated_office_receipt(original: dict, payload: dict, day: str) -> bool:
    """A scoped 98 reply must itself establish general medical eligibility."""
    from app.insurance import commercial, prebooking

    subscriber = original['subscriber']
    returned = payload.get('subscriber') or {}
    name = (subscriber.get('name') or {}).get('person') or {}
    details = {'member_id': subscriber.get('memberId'), 'birth_date': identity.birth_date(subscriber.get('dateOfBirth')),
               'given_name': name.get('firstName'), 'family_name': name.get('lastName'), 'relationship': 'self'}
    for field in ('subscriber', 'dependent'):
        prior = ((original.get(field) or {}).get('name') or {}).get('person') or {}
        current = ((payload.get(field) or {}).get('name') or {}).get('person') or {}
        if prior.get('middleName') and identity.normalized(prior['middleName']) != identity.normalized(current.get('middleName')):
            return False
    group = (subscriber.get('additionalInformation') or {}).get('groupNumber')
    if group and identity.normalized(group) != identity.normalized(commercial.plan_details(payload).get('group_number')):
        return False
    if dependent := original.get('dependent'):
        person = (dependent.get('name') or {}).get('person') or {}
        details.update(relationship='dependent', subscriber_given_name=details['given_name'],
                       subscriber_family_name=details['family_name'], subscriber_birth_date=details['birth_date'],
                       given_name=person.get('firstName'), family_name=person.get('lastName'),
                       birth_date=identity.birth_date(dependent.get('dateOfBirth')))
    if (not details['birth_date'] or bool(payload.get('dependent')) != bool(original.get('dependent'))
            or not prebooking.matches_identity(payload, details)
            or 'gender' in subscriber and subscriber['gender'] != returned.get('gender')):
        return False
    if 'address' in subscriber and not _matching_address(subscriber['address'], returned.get('address')):
        # The payer can return a newer street address for the same subscriber.
        # Preserve the difference, but do not cross states or infer plan scope.
        address = subscriber['address']
        current = returned.get('address')
        if (not isinstance(address, dict) or not isinstance(current, dict)
                or not address.get('state') or identity.normalized(address['state']) != identity.normalized(current.get('state'))
                or not address.get('city') or identity.normalized(address['city']) != identity.normalized(current.get('city'))
                or not subscriber.get('gender') or not address.get('addressLine1') or not current.get('addressLine1')):
            return False
        payload['_prebooking_registration_address_changed'] = True
    return prebooking.evaluate(payload, details, day)['status'] in {'active_today', 'inactive_today'}


async def _retained_requests(reader, member: str, provider: str, day: str):
    """Cache only a completed, execution-local manager history for this visit."""
    params, candidates, seen = {'pageSize': 100}, [], set()
    for _ in range(20):
        response = await reader.get(ROOT, params=params)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data.get('items'), list):
            return None
        for row in data['items']:
            receipt = row.get('id') or ''
            if (row.get('isTest') or receipt in seen or not re.fullmatch(r'ec_[A-Za-z0-9-]{1,80}', receipt)
                    or (row.get('provider') or {}).get('npi') != provider
                    or identity.normalized(row.get('subscriberMemberId')) != member):
                continue
            seen.add(receipt)
            original = await reader.get(f'{ROOT}/{receipt}/v4/request')
            original.raise_for_status()
            original_scope = _dated_scope(original.json()['document'], day,
                submitted_at=str(row.get('submittedAt') or row.get('createdAt') or ''))
            if original_scope is not None:
                candidates.append((receipt, original_scope))
        token = data.get('nextPageToken')
        if not token:
            return candidates
        if token == params.get('pageToken'):
            return None
        params['pageToken'] = token
    return None


def _substantive_x12(raw):
    """Ignore only X12 envelope control and transaction trace fields."""
    from app.insurance.prebooking_271 import _segments

    segments, _, _ = _segments(raw)
    if [row[:2] for row in segments if row[0] == 'ST'] != [['ST', '271']]:
        return raw
    # Do not conceal a malformed or contradictory control envelope.
    for head, tail, position in (('ISA', 'IEA', 13), ('GS', 'GE', 6), ('ST', 'SE', 2)):
        opening = [row for row in segments if row[0] == head]
        closing = [row for row in segments if row[0] == tail]
        if not opening and not closing:
            continue
        if (len(opening) != 1 or len(closing) != 1 or len(opening[0]) <= position
                or len(closing[0]) <= 2 or opening[0][position] != closing[0][2]):
            return raw
    controls = {'ISA': (9, 10, 13), 'IEA': (2,), 'GS': (4, 5, 6), 'GE': (2,),
                'ST': (2,), 'SE': (2,), 'BHT': (3, 4, 5)}
    loop = ''
    for row in segments:
        if row[0] == 'HL' and len(row) > 3:
            loop = row[3]
        indices = (2,) if row[0] == 'TRN' and loop in {'22', '23'} else controls.get(row[0], ())
        for index in indices:
            if len(row) > index:
                row[index] = ''
    return segments


def equivalent_receipts(payloads: list[dict]) -> bool:
    """Compare all evidence except documented receipt/transport identifiers.

    Stedi documentation maps X12 control numbers and BHT03/TRN02 to transport
    and trace information. Every financial, clinical, warning, payer,
    subscriber, provider, and benefit-date field remains significant.
    """
    def evidence(payload):
        result = {key: value for key, value in payload.items()
                  if key not in {'id', 'eligibilitySearchId', 'controlNumber'}}
        meta = result.get('meta')
        if isinstance(meta, dict):
            # Keep unknown metadata, originating company and trace type.
            meta = {key: value for key, value in meta.items() if key not in {'traceId', 'outboundTraceId'}}
            if isinstance(meta.get('subscriberTraceNumbers'), list):
                meta['subscriberTraceNumbers'] = [
                    {key: value for key, value in row.items() if key != 'referenceIdentification'}
                    if isinstance(row, dict) else row for row in meta['subscriberTraceNumbers']]
            if meta:
                result['meta'] = meta
            else:
                result.pop('meta')
        if 'x12' in result:
            result['x12'] = _substantive_x12(result['x12'])
        return result

    if not payloads:
        return True
    baseline = evidence(payloads[0])
    return all(evidence(payload) == baseline for payload in payloads[1:])


def conflict_reply(matches: list[dict]) -> dict:
    return {'outcome': 'retained_receipt_conflict', 'http_status': 409, 'submission_state': 'confirmed_failure',
            'payload': {'code': 'retained_receipt_conflict'}, 'receipt_ids': [match['id'] for match in matches],
            'message': 'The retained exact eligibility receipts disagree. ClinicForce cannot verify one current coverage answer from them.'}


async def retained_general(client, body: dict, details: dict, payer: dict, day: str, *, timeout: float, planned_visit: dict | None = None, reuse_identity_rejection: bool = False):
    """Reuse only an exact, coherent, independently identity-bound general receipt."""
    import asyncio
    from app.insurance import prebooking_requirements

    aliases = {identifier: identity.normalized(payer['stediId']) for identifier in prebooking_requirements.route_ids(payer)}
    try:
        matches = await asyncio.wait_for(retained_exact(client, body, day=day, aliases=aliases, planned_visit=planned_visit), timeout)
    except TimeoutError:
        return None
    return _bound_reply(matches, body, details, payer, planned_visit=planned_visit, reuse_identity_rejection=reuse_identity_rejection)


def _bound_reply(matches, body, details, payer, *, planned_visit: dict | None = None, bind_provider: bool = False,
                 reuse_identity_rejection: bool = False):
    from app.insurance import prebooking, prebooking_271, prebooking_requirements, prebooking_rejections

    if not matches:
        return None
    if not equivalent_receipts(matches):
        return conflict_reply(matches)
    payload = matches[0]
    if not prebooking_requirements.same_payer(payload, payer):
        return None
    npi = body['provider']['npi']
    if not prebooking_271.raw_provider_npis(payload) <= {npi} or (payload.get('provider') or {}).get('npi') not in (None, npi):
        return None
    raw_rejections = prebooking_271.rejection_rows(payload)
    if prebooking_rejections.warning_actions(payload):
        return None
    if prebooking_rejections.codes(payload) or raw_rejections:
        # An exact, definitive subscriber/dependent rejection is a negative
        # answer to this request. Reuse it only in the ordinary check path so
        # the agent can materially correct the inquiry without charging again.
        # Positive financial and route recovery callers still require positive
        # independently bound identity evidence.
        from app.insurance import commercial
        rejected = {**payload, 'errors': [*commercial.eligibility_errors(payload), *raw_rejections]}
        facts = prebooking_rejections.error_facts(rejected)
        if (reuse_identity_rejection and facts and len(facts) == len(rejected['errors'])
                and all(row['codes'] and set(row['codes']) <= prebooking_rejections.IDENTITY_CODES
                        and row['location'].startswith(('SUBSCRIBER', 'DEPENDENT'))
                        and row['followup'] in {'C', 'N', 'PLEASECORRECTANDRESUBMIT', 'RESUBMISSIONNOTALLOWED'}
                        for row in facts)):
            return {'outcome': 'complete', 'http_status': 200, 'payload': payload, 'submission_state': 'reconciled'}
        return None
    payload = prebooking_271.recover_self_subscriber(payload, details, npi)
    bound = prebooking.fill_payer_name(payload, details)
    if not all(bound.get(key) for key in ('given_name', 'family_name', 'member_id', 'birth_date')) or not prebooking.matches_identity(payload, bound):
        return None
    if (planned_visit or bind_provider) and not (payload.get('provider') or {}).get('npi'):
        payload = {**payload, 'provider': {**(payload.get('provider') or {}), 'npi': npi},
                   '_prebooking_provider_binding': 'original_request'}
    return {'outcome': 'complete', 'http_status': 200, 'payload': payload, 'submission_state': 'reconciled',
            **({'retained_request_scope': planned_visit} if planned_visit else {})}


async def retained_hets_visit(client, details: dict, payer: dict, provider: dict, inquiry_date: str | None):
    """Read actual date- and visit-bound evidence without another submission.

    CMS supports medically relevant multiple STCs. The saved request must
    match exactly the independently selected categories and verified POS.
    The original coverage and benefit rows are returned in their own scope.
    """
    import asyncio
    from app.insurance import prebooking, prebooking_bootstrap, prebooking_requirements, prebooking_runtime, stedi_payers

    medicare = stedi_payers.original_medicare_route(payer)
    planned = details.get('_prebooking_hets_visit_scope' if medicare else '_prebooking_office_visit_scope')
    execution = prebooking_runtime.current.get()
    if (not planned or prebooking_requirements.missing(details, payer)
            or not medicare and (not planned.get('office_only')
                                or details.get('remote_pos'))
            or not execution or not execution.practice_id or execution.seconds_left() <= 15):
        return None
    body = prebooking.request_body(details, payer, provider, service_date=inquiry_date)
    day = inquiry_date or prebooking_bootstrap.today()
    aliases = {identifier: identity.normalized(payer['stediId']) for identifier in prebooking_requirements.route_ids(payer)}
    general_matches = []
    try:
        matches = await asyncio.wait_for(retained_exact(client, body, day=day, aliases=aliases, planned_visit=planned,
            general_matches=general_matches), min(15, execution.seconds_left() - 10))
    except TimeoutError:
        return None
    if matches is None:
        return None
    booked = _bound_reply(matches, body, details, payer, planned_visit=planned)
    general = _bound_reply(general_matches, body, details, payer, bind_provider=True)
    for candidate in (booked, general):
        if candidate and candidate.get('outcome') == 'retained_receipt_conflict':
            return candidate
    if booked and general:
        statuses = {prebooking.evaluate(reply['payload'], details, day)['status'] for reply in (booked, general)}
        if statuses >= {'active_today', 'inactive_today'}:
            return conflict_reply(matches + general_matches)
        booked['receipt_ids'] = list(dict.fromkeys([item['id'] for item in matches + general_matches]))
    return booked or general


async def retained_or_submit(client, body: dict, details: dict, payer: dict, inquiry_date: str | None, *, enabled: bool, targeted: bool = False, preloaded: dict | None = None):
    """Reconcile exact retained evidence through the normal transaction journal."""
    from app.insurance import prebooking_bootstrap, prebooking_runtime

    if preloaded is not None:
        return preloaded
    execution = prebooking_runtime.current.get()
    if enabled and execution and execution.practice_id and execution.seconds_left() > 15:
        retained = await retained_general(client, body, details, payer, inquiry_date or prebooking_bootstrap.today(),
                                          timeout=min(5 if targeted else 15, execution.seconds_left() - 10),
                                          reuse_identity_rejection=not targeted)
        if retained:
            return retained
    return await client.check(body)

async def check_eligibility(client, body, details, payer, inquiry_date, *, enabled, targeted, preloaded, retry_number):
    """Journal each distinct request and use a live check for a corrected eCW identity."""
    from app.insurance import commercial, prebooking_requirements, prebooking_transactions, stedi_correction

    aliases = {key: identity.normalized(payer["stediId"]) for key in prebooking_requirements.route_ids(payer)}

    async def recorded(request, submit):
        return await prebooking_transactions.recorded("eligibility", request, submit, retry_number=retry_number,
            reconcile=lambda reserved_at: reconcile(client, request, reserved_at=reserved_at, aliases=aliases))

    fresh = details.get('_fresh_payer_identity')
    reply = await recorded(body, lambda: retained_or_submit(client, body, details, payer, inquiry_date,
        enabled=enabled and not fresh, targeted=targeted, preloaded=None if fresh else preloaded))
    chart = details.get('_recovered_ecw_policy') or {}
    if reply.get('outcome') != 'complete':
        return reply
    original = reply.get('payload') or {}
    change = stedi_correction.correction(body, original, payer,
        allow_member_change=not (targeted or chart.get('multiple') or details.get('ecw_multiple_policies')))
    if not change:
        return reply
    result = await recorded(change.body, lambda: client.check(change.body))
    payload = result.get('payload') or {}
    if result.get('outcome') == 'complete':
        if not stedi_correction.confirms(change, payload, payer):
            result = {'outcome': 'identity_conflict', 'receipt_ids': [payload.get('id')]}
        elif not targeted:
            dependent = payload.get('dependent')
            person = commercial.payer_person(dependent or payload['subscriber'])
            details.update(relationship='dependent' if dependent else 'self',
                           given_name=person['firstName'], family_name=person['lastName'],
                           birth_date=identity.birth_date(person['dateOfBirth']), member_id=payload['subscriber']['memberId'])
            if dependent:
                subscriber = commercial.payer_person(payload['subscriber'])
                details.update(subscriber_given_name=subscriber['firstName'], subscriber_family_name=subscriber['lastName'],
                               subscriber_birth_date=identity.birth_date(subscriber['dateOfBirth']))
    return {**result, '_corrected_request': True, 'receipt_ids': [original.get('id'), *(result.get('receipt_ids') or [])]}
