"""Bind a payer's secondary-plan statement to eCW's ordered visit coverages."""

from datetime import date
import re

from app.insurance.stedi_benefits.fields import _dates_apply, _stedi_entries, coverage_kind, eligibility_errors


def other_payer_applies(row: dict, day: str | None) -> bool:
    """Keep undated or malformed other-payer evidence and use explicit COB periods."""
    if not day:
        return True
    coverage = []
    try:
        for fields in (row.get('dates'), row.get('benefitsDateInformation')):
            if not isinstance(fields, dict):
                continue
            window = fields.get('coordinationOfBenefits')
            if isinstance(window, dict):
                start, end = window.get('start'), window.get('end')
                if start and end and date.fromisoformat(start) > date.fromisoformat(end):
                    return True
            if isinstance(window, str) and re.fullmatch(r'\d{8}-\d{8}', window) and window[:8] > window[9:]:
                return True
            if window:
                coverage.append(_dates_apply({'eligibility': window}, day))
    except (TypeError, ValueError):
        return True
    return not coverage or any(coverage)


def _normal(value: object) -> str:
    return re.sub(r'[^a-z0-9]', '', str(value or '').casefold())


def _active_on(row: dict, day: str) -> bool:
    period = row.get('period') or {}
    return (row.get('status') == 'active' and
            (not period.get('start') or str(period['start'])[:10] <= day) and
            (not period.get('end') or day <= str(period['end'])[:10]))


def _same_payer(returned: str, ecw_names: list[str]) -> bool:
    other = _normal(returned)
    return bool(other) and any(
        _normal(name) == other or other == 'medicare' and _normal(name).startswith('medicare')
        for name in ecw_names if isinstance(name, str))


def primary_secondary_order(payload: dict, coverage: dict, source: dict, day: str) -> dict | None:
    """Verify one primary eCW policy and one payer-named secondary policy."""
    if (not day or coverage.get('active_coverages') != 2 or not coverage.get('coverage_id')
            or len(payload.get('plans') or []) > 1):
        return None
    records = [row for row in source.get('coverage_records') or []
               if isinstance(row, dict) and _active_on(row, day)]
    if len(records) != 2:
        return None
    primary = next((row for row in records if row.get('id') == coverage['coverage_id']), None)
    secondary = next((row for row in records if row.get('id') != coverage['coverage_id']), None)
    if (not primary or not secondary or type(primary.get('order')) is not int
            or type(secondary.get('order')) is not int
            or primary['order'] >= secondary['order']):
        return None
    reported = []
    for row in _stedi_entries(payload):
        if (row.get('code') != 'R' or not other_payer_applies(row, day) or row.get('insuranceType') == 'MEDICARE_PART_A'
                or row.get('serviceTypeCodes') and not {'30', '98'} & set(row['serviceTypeCodes'])):
            continue
        dates = (row.get('dates') or {}).get('eligibility') or {}
        if dates.get('start') and str(dates['start'])[:10] > day or dates.get('end') and str(dates['end'])[:10] < day:
            continue
        for entity in row.get('relatedEntities') or row.get('benefitsRelatedEntities') or []:
            if not isinstance(entity, dict) or str(entity.get('type') or entity.get('entityIdentifier') or '').upper().replace(' ', '_') != 'SECONDARY_PAYER':
                continue
            name = ((entity.get('name') or {}).get('organization') if isinstance(entity.get('name'), dict)
                    else entity.get('entityName'))
            if isinstance(name, str) and name.strip():
                reported.append((name.strip(), row['evidence_path']))
    if len({_normal(name) for name, _ in reported}) != 1 or not reported:
        return None
    payer = reported[0][0]
    if not _same_payer(payer, secondary.get('payer') or []):
        return None
    return {'status': 'verified', 'primary_payer_id': payload.get('payerId'), 'secondary_payer': payer,
            'evidence_paths': list(dict.fromkeys(path for _, path in reported))}


def reported_secondary_payer(payload: dict, day: str) -> dict | None:
    """Expose one dated medical secondary-payer name without asserting claim order."""
    if not day or not payload.get('payerId') or eligibility_errors(payload):
        return None
    reported = []
    for row in _stedi_entries(payload):
        if (row.get('code') != 'R' or not other_payer_applies(row, day) or row.get('insuranceType') == 'MEDICARE_PART_A'
                or coverage_kind(row, payload) != 'medical'):
            continue
        dates = (row.get('dates') or {}).get('eligibility') or {}
        services = row.get('serviceTypeCodes') or []
        if services and not {'30', '98'} & set(services):
            continue
        if not services and (len(payload.get('plans') or []) > 1 or not dates.get('start')
                             or not _dates_apply(row.get('dates') or {}, day)):
            continue
        if dates.get('start') and str(dates['start'])[:10] > day or dates.get('end') and str(dates['end'])[:10] < day:
            continue
        for entity in row.get('relatedEntities') or row.get('benefitsRelatedEntities') or []:
            if (not isinstance(entity, dict) or
                    str(entity.get('type') or entity.get('entityIdentifier') or '').upper().replace(' ', '_') != 'SECONDARY_PAYER'):
                continue
            name = ((entity.get('name') or {}).get('organization') if isinstance(entity.get('name'), dict)
                    else entity.get('entityName'))
            if isinstance(name, str) and name.strip():
                reported.append((name.strip(), row['evidence_path']))
    if len({_normal(name) for name, _ in reported}) != 1 or not reported:
        return None
    return {'status': 'reported', 'payer': reported[0][0],
            'evidence_paths': list(dict.fromkeys(path for _, path in reported))}


def reported_medicare_part_b_secondary(payload: dict, day: str) -> dict | None:
    """Keep a dated medical Part B report separate from verified claim order."""
    if not day or not payload.get('payerId') or eligibility_errors(payload):
        return None
    paths = []
    for row in _stedi_entries(payload):
        if (row.get('code') != 'R' or not other_payer_applies(row, day) or row.get('insuranceType') == 'MEDICARE_PART_A'
                or coverage_kind(row, payload) != 'medical'):
            continue
        dates = (row.get('dates') or {}).get('eligibility') or {}
        services = row.get('serviceTypeCodes') or []
        if services and not {'30', '98'} & set(services):
            continue
        if not services and (len(payload.get('plans') or []) > 1 or not dates.get('start')
                             or not _dates_apply(row.get('dates') or {}, day)):
            continue
        if dates.get('start') and str(dates['start'])[:10] > day or dates.get('end') and str(dates['end'])[:10] < day:
            continue
        for entity in row.get('relatedEntities') or row.get('benefitsRelatedEntities') or []:
            if (not isinstance(entity, dict) or
                    str(entity.get('type') or entity.get('entityIdentifier') or '').upper().replace(' ', '_') != 'SECONDARY_PAYER'):
                continue
            name = ((entity.get('name') or {}).get('organization') if isinstance(entity.get('name'), dict)
                    else entity.get('entityName'))
            if re.fullmatch(r'MEDICARE\s*(?:PART\s*)?B', str(name or '').strip(), re.I):
                paths.append(row['evidence_path'])
    return {'status': 'reported', 'payer': 'Original Medicare Part B',
            'evidence_paths': list(dict.fromkeys(paths))} if paths else None


def verified_primary_order(result: dict) -> bool:
    """Only the selected first eCW policy with one named secondary qualifies."""
    order = ((result.get('benefits') or {}).get('primary_secondary_order') or {})
    recovery = result.get('recovery') or {}
    if (order.get('status') != 'verified' or not order.get('primary_payer_id')
            or not order.get('secondary_payer') or not order.get('evidence_paths')
            or recovery.get('reason_code') not in {None, 'multiple_active_policies'}):
        return False
    return (recovery.get('active_policy_count') == 2 if
            recovery.get('reason_code') == 'multiple_active_policies' else True)
