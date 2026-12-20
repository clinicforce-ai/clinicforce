"""Compare original eligibility request scope without broadening it."""
from app.insurance import identity


def _person_name(record):
    return (record.get("name") or {}).get("person") or record


def _normalized_provider_name(name):
    if not isinstance(name, dict):
        return {}
    if isinstance(name.get("person"), dict):
        return {"person": {key: identity.normalized(value) for key, value in name["person"].items() if value}}
    return {"organization": identity.normalized(name.get("organization"))}

def same_request(original, requested, aliases=None):
    first, second = (identity.normalized(row.get('payerId')) for row in (original, requested))
    aliases = aliases or {}
    if not first or not second or aliases.get(first, first) != aliases.get(second, second):
        return False
    left_provider, right_provider = original.get('provider') or {}, requested.get('provider') or {}
    if not left_provider.get('npi') or any(left_provider.get(key) != right_provider.get(key)
            for key in (set(left_provider) | set(right_provider)) - {'name'}):
        return False
    # Stedi can infer the NPPES name when the caller omitted it. An explicitly
    # submitted practitioner or organization is meaningful request scope.
    if right_provider.get('name') and _normalized_provider_name(left_provider.get('name')) != _normalized_provider_name(right_provider['name']):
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
        left_name, right_name = _person_name(first), _person_name(second)
        if any(identity.normalized(left_name.get(key)) != identity.normalized(right_name.get(key))
               for key in ('firstName', 'lastName', 'middleName', 'suffix', 'prefix')):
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


