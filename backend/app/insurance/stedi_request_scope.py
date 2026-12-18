"""Compare original eligibility request scope without broadening it."""
from app.insurance import commercial, identity

def same_request(original, requested, aliases=None):
    first, second = (identity.normalized(row.get('payerId')) for row in (original, requested))
    aliases = aliases or {}
    if aliases.get(first, first) != aliases.get(second, second):
        return False
    left_provider, right_provider = original.get('provider') or {}, requested.get('provider') or {}
    if not left_provider.get('npi') or any(left_provider.get(key) != right_provider.get(key)
            for key in (set(left_provider) | set(right_provider)) - {'name'}):
        return False
    for field in ('subscriber', 'dependent'):
        first, second = original.get(field) or {}, requested.get(field) or {}
        if bool(first) != bool(second):
            return False
        if not first:
            continue
        if identity.normalized(first.get('memberId')) != identity.normalized(second.get('memberId')):
            return False
        left_dob, right_dob = first.get('dateOfBirth'), second.get('dateOfBirth')
        if (identity.birth_date(left_dob) or left_dob) != (identity.birth_date(right_dob) or right_dob):
            return False
        if any(identity.normalized(commercial.payer_person(first).get(key)) !=
               identity.normalized(commercial.payer_person(second).get(key)) for key in ('firstName', 'lastName')):
            return False
        # Relationship and other explicit policy/diagnosis qualifiers cannot be broadened.
        for key in (set(first) | set(second)) - {'memberId', 'dateOfBirth', 'name'}:
            if first.get(key) != second.get(key):
                return False
    def encounter(body):
        result = dict(body.get('encounter') or {})
        dates = result.get('dates') or {}
        service = dates.get('service') or {}
        if isinstance(service, dict) and service.get('start'):
            result['dates'] = {**dates, 'service': {**service,
                'start': identity.birth_date(service['start']) or service['start'],
                'end': identity.birth_date(service.get('end') or service['start']) or service.get('end') or service['start']}}
        return result
    return (encounter(original) == encounter(requested)
            and all(original.get(key) == requested.get(key)
                    for key in (set(original) | set(requested)) - {'payerId', 'provider', 'subscriber', 'dependent', 'encounter'}))


