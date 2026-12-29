"""Corroborate patient and visit evidence across differently scoped office inquiries."""
from app.insurance import identity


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


def corroborated_office_receipt(original: dict, payload: dict, day: str) -> bool:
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


def reconcile_office_scopes(booked, office, details, day):
    """Compare the overlapping visit terms, not the entire 30+98 and 98 transactions."""
    from app.insurance import commercial, prebooking
    from app.insurance.stedi_benefits.linked import same_member_and_medical_plan

    broad, targeted = booked['payload'], office['payload']
    if not same_member_and_medical_plan(broad, targeted):
        return None
    if any(prebooking.evaluate(doc, details, day)['status'] != 'active_today' for doc in (broad, targeted)):
        return None
    terms = [commercial.normalize_stedi_271(doc, '98', False, office_visit=True,
                place_of_service='11', service_date=day)
             for doc in (broad, targeted)]
    # A 271 can carry separate PCP and specialist rows under BY, 96 and 98.
    # Compare matching benefit scopes, including a zero versus a positive amount.
    def copays(item):
        amounts = {}
        for row in item.get('reported_options') or []:
            if row.get('kind') != 'copay' or row.get('service_type_code') not in {'98', 'BY', '96'}:
                continue
            note = str(row.get('payer_note') or '').lower()
            role = 'specialist' if 'specialist' in note else 'primary' if 'pcp' in note or 'primary' in note else 'office'
            key = (role, row.get('network'), row.get('coverage_level'), row.get('time_period'),
                   tuple(row.get('places_of_service') or ()), row.get('procedure_code'))
            amounts.setdefault(key, set()).add(row.get('amount_cents'))
        return amounts

    left, right = map(copays, terms)
    if any(left[key] != right[key] for key in left.keys() & right.keys()):
        return None
    for item in terms:
        if (item.get('service_date_matches') is False or item.get('qmb_status') == 'protected'
                or any(item.get(k) for k in ('network_conflict', 'coverage_status_conflict', 'coverage_dates_invalid',
                                             'source_errors', 'copay_conflict_ids', 'oop_remaining_conflict_ids'))):
            return None
    for key in ('oop_remaining_cents', 'coinsurance_percent', 'deductible_remaining_cents'):
        if all(item.get(key) is not None for item in terms) and terms[0][key] != terms[1][key]:
            return None
    return {**booked, 'payload': {**broad, '_service_payloads': {'98': targeted}},
            'receipt_ids': [broad['id'], targeted['id']]}
