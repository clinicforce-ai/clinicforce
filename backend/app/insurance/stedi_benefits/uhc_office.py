"""Interpret UHC's highest-tier annotations on otherwise identical office rows."""

import re
from decimal import Decimal, InvalidOperation
from app.insurance import insurance_product

from app.insurance.stedi_benefits.fields import (
    _benefit_notes, _network_indicator, _procedure, _stedi_cents, _stedi_entries, choice_plus_271, coverage_kind, plan_details,
)


def medical_hmo_limit(row: dict, payload: dict, medical: list[dict], plan_rows: list[dict], notes: str) -> bool:
    """Match a UHC STC 30 HMO limit to the medical status beside a separate vision status."""
    hmo_type = 'HEALTH_MAINTENANCE_ORGANIZATION_HMO_MEDICARE_RISK'
    return (row.get('code') == 'G' and row.get('insuranceType') == hmo_type
            and len(payload.get('plans') or []) == 1 and len(medical) == 1
            and medical[0].get('insuranceType') == hmo_type
            and str(payload.get('payerId') or '') in {'87726', 'KMQTZ'}
            and not re.search(r'\b(?:DENTAL|VISION|PHARMACY|PRESCRIPTION|RX|HEARING)\b', notes)
            and all(coverage_kind(other, payload) == 'supplementary'
                    and other.get('insuranceType') != hmo_type
                    for other in plan_rows if other.get('status') and other is not medical[0]))


def highest_tier_duplicate(payload: dict, rows: list[dict]) -> bool:
    """A tier label alone does not change the reported copay or percentage."""
    return (str(payload.get('payerId') or '') in {'KMQTZ', '87726'}
            and all(_network_indicator(row) in {'Y', 'YES', 'IN_NETWORK'}
                    and [note.strip().upper() for note in _benefit_notes(row.get('messages'))]
                    in ([], ['HIGHEST BENEFIT']) for row in rows))


def zero_additional_office_limit(payload: dict, row: dict, *, office: bool,
                                 place_of_service: str | None,
                                 coinsurance: dict | None) -> bool:
    """Zero additional covered dollars is not a cap on a contracted office fee."""
    try:
        percent = Decimal(str((coinsurance or {}).get('percent') or '0'))
    except (InvalidOperation, ValueError):
        return False
    labels = _benefit_notes([row.get('messages'), row.get('additionalInformation')])
    return (percent.is_finite() and percent > 0 and office and place_of_service == '11'
            and str(payload.get('payerId') or '') in {'KMQTZ', '87726'}
            and row.get('code') == 'F' and row.get('serviceTypeCodes') == ['BY']
            and _network_indicator(row) in {'Y', 'YES', 'IN_NETWORK'}
            and _stedi_cents(row.get('benefitAmount')) == 0
            and not row.get('quantity')
            and all(label.strip().upper() in
                    {'HIGHEST BENEFIT', 'ADDITIONAL COVERED PER OCCURRENCE'}
                    for label in labels))


def zero_additional_diagnostic_limit(payload: dict, row: dict, service: str,
                                     pos: str | None, coinsurance: dict | None) -> bool:
    """An additional-dollar field leaves the separately returned diagnostic benefit in place."""
    raw_percent = (coinsurance or {}).get('benefitPercent', (coinsurance or {}).get('percent'))
    try:
        percent = Decimal(str(raw_percent))
    except (InvalidOperation, ValueError):
        return False
    if (service != '73' or pos != '11' or not percent.is_finite() or not 0 <= percent <= 100
            or row.get('code') != 'F' or row.get('serviceTypeCodes') != ['73']
            or _procedure(row) or row.get('quantity')
            or _network_indicator(row) not in {'Y', 'YES', 'IN_NETWORK'}
            or _stedi_cents(row.get('benefitAmount')) != 0
            or (row.get('timeQualifier') or row.get('timeQualifierCode')) not in {'VISIT', '27'}
            or not choice_plus_271(payload)):
        return False
    labels = _benefit_notes([row.get('messages'), row.get('additionalInformation')])
    # A zero-cost diagnostic benefit can include both an unlabelled EB/F row
    # and its explicitly labelled additional-dollar counterpart. Require
    # that counterpart before disregarding an unlabelled zero limitation.
    if percent == 0 and not labels:
        scope_fields = ('code', 'serviceTypeCodes', 'coverageLevel', 'timeQualifier',
                        'timeQualifierCode', 'quantity', 'placesOfService')
        for peer in _stedi_entries(payload):
            if (all(peer.get(key) == row.get(key) for key in scope_fields)
                    and _network_indicator(peer) == _network_indicator(row)
                    and _stedi_cents(peer.get('benefitAmount')) == 0
                    and not _procedure(peer)):
                peer_labels = _benefit_notes([peer.get('messages'), peer.get('additionalInformation')])
                if peer_labels and all(label.strip().upper() in
                        {'HIGHEST BENEFIT', 'ADDITIONAL COVERED PER OCCURRENCE'} for label in peer_labels):
                    labels = peer_labels
                    break
    return (all(label.strip().upper() in {'HIGHEST BENEFIT', 'ADDITIONAL COVERED PER OCCURRENCE'}
                for label in labels)
            and (percent > 0 or 'ADDITIONAL COVERED PER OCCURRENCE' in
                 {label.strip().upper() for label in labels}))


def ma_specialist_office_priority(payload: dict, rows: list[dict]) -> bool:
    """Use UHC Medicare Advantage's explicitly named specialist BY schedule."""
    if (str(payload.get('payerId') or '') not in {'87726', 'KMQTZ'}
            or not insurance_product.is_medicare_advantage(plan_details(payload)['names'])):
        return False
    def specialist(row):
        return ('BY' in (row.get('serviceTypeCodes') or []) and not _procedure(row)
                and _network_indicator(row) in {'Y', 'YES', 'IN_NETWORK', 'W', 'IN_AND_OUT_OF_NETWORK'}
                and not row.get('quantity') and not row.get('diagnosis')
                and (row.get('timeQualifier') or row.get('timeQualifierCode')) in {'VISIT', '27', 'DAY', '7'}
                and [note.strip().upper() for note in _benefit_notes([row.get('messages'), row.get('additionalInformation')])]
                    == ['OFFICE VISIT SPECIALIST'])
    return {row.get('code') for row in rows if specialist(row)} >= {'A', 'B'}


def saved_ma_specialist_needs_reprice(result: dict, source: dict) -> bool:
    """Find a legacy generic office row superseded by a named BY specialist row."""
    from app.insurance import commercial, provider_specialty
    plan = (result.get('plan_details') or {}).get('stedi') or {}
    if (not commercial.is_united_healthcare_payer(result)
            or not insurance_product.is_medicare_advantage(plan.get('names'))
            or (result.get('appointment_context') or {}).get('place_of_service') != '11'
            or provider_specialty.office_role((source.get('rendering_provider') or {}).get('roles') or []) != 'specialist'):
        return False
    lines = (result.get('price_range') or {}).get('lines') or []
    return any((terms := line.get('benefits') or {}).get('resolved_service_type') == '98'
               and any(row.get('kind') == 'copay' and row.get('service_type_code') == 'BY'
                       and row.get('network') in {'Y', 'IN_NETWORK'}
                       and str(row.get('payer_note') or '').strip().upper() == 'OFFICE VISIT SPECIALIST'
                       for row in terms.get('reported_options') or [])
               for line in lines)
