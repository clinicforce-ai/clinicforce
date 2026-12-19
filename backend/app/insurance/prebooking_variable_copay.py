"""Bind the payer's documented variable practitioner copay to the actual 270."""
from __future__ import annotations

import re

from app.insurance import identity, prebooking, prebooking_271, provider_specialty, stedi_payers
from app.insurance.stedi_benefits.fields import _benefit_notes, _network_indicator, _procedure, _stedi_cents, _stedi_entries, plan_details
from app.insurance.stedi_benefits.status import dated_rows
from app.logs.collection_audit import collection_event

REFERENCE = 'https://www.surest.com/resources/variablecopay-edicompanionguide.pdf#page=3'
MESSAGE = 'AMOUNT VARIES BY PRACTITIONER'
_PAYER_IDS = {'87726', 'KMQTZ', '25463'}


def needs_proof(payload: dict) -> bool:
    return (payload.get('payerId') in _PAYER_IDS and MESSAGE in str(payload.get('x12') or '').upper()
            and any(row.get('code') == 'B' and {'BY', 'BZ', '98'} & set(row.get('serviceTypeCodes') or [])
                and {'OFFICE VISIT', MESSAGE} <= {note.strip().upper() for note in _benefit_notes(row.get('messages'))}
                for row in _stedi_entries(payload)))


def _office_row(row: dict, stc: str, *, raw: bool) -> bool:
    labels = {note.strip().upper() for note in _benefit_notes([row.get('messages'), row.get('additionalInformation')])}
    return (row.get('code') == 'B' and row.get('serviceTypeCodes') == [stc]
            and str(row.get('coverageLevelCode') or row.get('coverageLevel') or '').upper() in {'IND', 'INDIVIDUAL'}
            and _network_indicator(row) in {'Y', 'YES', 'IN_NETWORK'}
            and str(row.get('timeQualifierCode') or row.get('timeQualifier') or '').upper() in {'27', 'VISIT'}
            and not _procedure(row) and not row.get('diagnosis') and not row.get('diagnoses')
            and not row.get('placesOfService') and labels == {'OFFICE VISIT', MESSAGE}
            and _stedi_cents(row.get('benefitAmount')) is not None
            and (raw or type(row.get('plan_index')) is int))


def bind_request(payload: dict, body: dict, details: dict, rendering_npi: str, day: str,
                 *, implicit_current_day: bool = False, payer_route: dict | None = None,
                 provider_role: str | None = None) -> dict:
    """Keep the exact and range rows from one verified professional-office receipt.

    The published EDI protocol marks an exact practitioner match with an
    ordinary EB copay and the MSG. Range loops have the 8H/M2 quantity codes.
    This evidence interprets the message but does not establish participation,
    waive other cost sharing, or identify the member's marketing product.
    """
    provider = body.get('provider') or {}
    echo = payload.get('provider') or {}
    encounter = body.get('encounter') or {}
    asked_day = ((encounter.get('dates') or {}).get('service') or {}).get('start')
    person = (provider.get('name') or {}).get('person') or {}
    route = payer_route or {}
    route_ids = {route.get('stediId'), route.get('primaryPayerId'), *(route.get('aliases') or [])}
    same_payer = body.get('payerId') == payload.get('payerId') or (
        {body.get('payerId'), payload.get('payerId')} <= route_ids
        and (route.get('transactionSupport') or {}).get('eligibilityCheck') in {'SUPPORTED', 'ENROLLMENT_REQUIRED'})
    if (not needs_proof(payload) or body.get('payerId') not in _PAYER_IDS
            or provider.get('npi') != rendering_npi or echo.get('npi') != rendering_npi
            or not all(person.get(key) for key in ('firstName', 'lastName'))
            or (encounter.get('placeOfService') or {}).get('code') != '11'
            or not same_payer
            or (identity.birth_date(asked_day) != day if asked_day else not implicit_current_day)
            or not prebooking.matches_identity(body, details) or not prebooking.matches_identity(payload, details)
            or len(payload.get('plans') or []) != 1 or len(plan_details(payload)['names']) != 1):
        return payload
    raw, invalid_raw = dated_rows(payload, prebooking_271._raw_rows(payload, details, rendering_npi, variable_ranges=True), day)
    structured, invalid = dated_rows(payload, _stedi_entries(payload), day)
    if invalid or invalid_raw:
        return payload
    exact_raw = [row for row in raw if _office_row(row, 'BY', raw=True) and not row.get('variable_quantity_qualifier')]
    exact = [row for row in structured if _office_row(row, 'BY', raw=False) and not row.get('quantity')]
    if len(exact) != 1 or len(exact_raw) != 1:
        return payload
    amount = _stedi_cents(exact[0].get('benefitAmount'))
    if _stedi_cents(exact_raw[0].get('benefitAmount')) != amount:
        return payload
    ranges_raw = [row for row in raw if _office_row(row, 'BZ', raw=True) and row.get('variable_quantity_qualifier')]
    ranges = [row for row in structured if _office_row(row, 'BZ', raw=False) and row.get('quantity')]
    qualifiers = {'8H': 'MINIMUM', 'M2': 'MAXIMUM'}
    raw_values = {qualifiers[row['variable_quantity_qualifier']]: _stedi_cents(row.get('benefitAmount')) for row in ranges_raw}
    structured_values = {(row.get('quantity') or {}).get('qualifier'): _stedi_cents(row.get('benefitAmount')) for row in ranges}
    if (len(ranges) != 2 or len(ranges_raw) != 2 or set(raw_values) != {'MINIMUM', 'MAXIMUM'}
            or raw_values != structured_values or not raw_values['MINIMUM'] <= amount <= raw_values['MAXIMUM']):
        return payload
    commercial_medical = any(row.get('plan_index') == exact[0].get('plan_index') and row.get('code') == 'status'
        and row.get('status') == 'ACTIVE_COVERAGE' and '30' in row.get('serviceTypeCodes', [])
        and row.get('insuranceType') in {'COMMERCIAL', 'C1'} for row in structured) and any(
        row.get('code') == 'status' and row.get('status') == 'ACTIVE_COVERAGE'
        and '30' in row.get('serviceTypeCodes', []) and row.get('insuranceTypeCode') == 'C1' for row in raw)
    collection_event('prebooking_variable_copay_bound', stage='eligibility', outcome='accepted',
        source='payer_edi_guide', reason_code='exact_practitioner_not_range', amount_cents=amount,
        evidence_paths=[exact[0]['evidence_path'], exact_raw[0]['evidence_path'],
                        *[row['evidence_path'] for row in [*ranges, *ranges_raw]]])
    return {**payload, '_prebooking_variable_practitioner_copay': {
        'npi': rendering_npi, 'service_date': day, 'amount_cents': amount, 'row_id': exact[0]['evidence_path'],
        'raw_id': exact_raw[0]['evidence_path'], 'range_ids': [row['evidence_path'] for row in [*ranges, *ranges_raw]],
        'commercial_medical': commercial_medical, 'provider_role': provider_role, 'reference': REFERENCE}}


async def bind_retained_request(payload: dict, body: dict, details: dict, npi: str, day: str,
                                payer_name: str, api_key: str) -> dict:
    """Verify the historical gateway alias against Stedi's current directory."""
    import httpx
    try:
        route = await stedi_payers.search_payer(payer_name, [body.get('payerId'), payload.get('payerId')], api_key)
    except (httpx.HTTPError, ValueError, TypeError):
        return payload
    practitioner = await provider_specialty.lookup(npi)
    role = practitioner.get('office_role') if practitioner.get('npi') == npi else None
    return bind_request(payload, body, details, npi, day, payer_route=route, provider_role=role)


def superseded_office_row(row: dict, exact: dict) -> bool:
    """Other service schedules under specialist-office STC do not set this E/M copay."""
    if (row.get('evidence_path') == exact.get('evidence_path') or row.get('code') != 'B'
            or row.get('serviceTypeCodes') != ['BY'] or _procedure(row)
            or row.get('plan_index') != exact.get('plan_index')
            or _network_indicator(row) != _network_indicator(exact)
            or row.get('coverageLevel') != exact.get('coverageLevel')
            or row.get('timeQualifier') != exact.get('timeQualifier')
            or row.get('diagnosis') or row.get('diagnoses') or row.get('placesOfService')):
        return False
    labels = {note.strip().upper() for note in _benefit_notes([row.get('messages'), row.get('additionalInformation')])}
    if not row.get('quantity') and labels in (set(), {'OFFICE VISIT'}):
        return True  # Same scope except the payer's confirmed practitioner match.
    range_labels = {MESSAGE, 'AMOUNT VARIES BY LOCATION'}
    service_labels = labels - range_labels
    if ((row.get('quantity') or {}).get('qualifier') in {'MINIMUM', 'MAXIMUM'}
            and labels & range_labels and service_labels
            and all(not re.search(r'\b(?:OFFICE|VISIT|CONSULT\w*|SPECIALIST|PHYSICIAN|PROVIDER|TIER|PRIMARY CARE|ONLY|EXCEPT|UNLESS)\b', note)
                    for note in service_labels)):
        # A service-labeled range for another treatment is still reportable,
        # but it cannot override the exact practitioner-specific office visit.
        return True
    return bool(labels and all(re.search(r'\b(?:TESTING|VIRTUAL|TELEHEALTH|TELEMEDICINE|PREVENTIVE|PRIMARY CARE|RETAIL CLINIC)\b', note)
                               for note in labels))
