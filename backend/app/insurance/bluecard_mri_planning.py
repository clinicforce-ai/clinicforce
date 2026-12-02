"""Disclosed BlueCard office plus pelvis MRI planning math."""

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from app.insurance.identity import patient_benefits_bound
from app.insurance.network_participation import verified_in_network


def estimate(result: dict, service_date: str) -> dict | None:
    """Show a conditional share; an absent MRI benefit never authorizes collection."""
    benefits = result.get('benefits') or {}
    identity = result.get('identity') or benefits.get('identity') or {}
    price = result.get('price_range') or {}
    reference = result.get('temporary_rate_reference') or {}
    lines = price.get('lines') or []
    codes = result.get('codes') or []
    refs = reference.get('lines') or []
    plan_names = ((result.get('plan_details') or {}).get('stedi') or {}).get('names') or []
    check = result.get('cpt_authorization') or {}
    if (result.get('payment_mode') == 'cash' or result.get('reference_benefits')
            or result.get('service_date') not in (None, service_date)
            or not '2026-05-01' <= service_date <= '2026-12-31'
            or (result.get('stedi_payer') or {}).get('id') != 'QDTRP'
            or len(plan_names) != 1 or 'PPO' not in str(plan_names[0]).upper()
            or str(result.get('payer') or '').casefold().find('blue') < 0
            or benefits.get('active') is not True or benefits.get('service_date_matches') is False
            or benefits.get('has_secondary') or benefits.get('network_conflict')
            or benefits.get('coverage_status_conflict') or benefits.get('coverage_dates_invalid')
            or benefits.get('historical_only') or benefits.get('source_errors')
            or not patient_benefits_bound(identity) or not verified_in_network(benefits)
            or (result.get('card_check') or {}).get('status') in {'conflict', 'mismatch', 'multiple_cards'}
            or price.get('mode') != 'services' or price.get('service_issues')
            or reference.get('complete') is not True or len(lines) != len(codes) or len(refs) != 2
            or len(lines) != 2 or len(result.get('selected_ids') or []) != 2
            or check.get('state') != 'complete' or check.get('network') != 'in_network'
            or check.get('pos') != '11' or check.get('service_date') != service_date
            or check.get('patient_binding') != identity.get('binding')
            or benefits.get('deductible_remaining_cents') != 0
            or type(benefits.get('oop_remaining_cents')) is not int
            or benefits['oop_remaining_cents'] <= 0):
        return None
    by_id = {line.get('id'): line for line in lines}
    fees = {row.get('id'): row for row in refs}
    selected = {row.get('id'): row for row in codes}
    if len(by_id) != 2 or len(fees) != 2 or set(by_id) != set(fees) != set(selected) != set(result['selected_ids']):
        return None
    office = next((line for line in lines if str(line.get('code') or '') in {
        *map(str, range(99202, 99206)), *map(str, range(99212, 99216))}), None)
    mri = next((line for line in lines if line.get('code') == '72195'), None)
    if not office or not mri:
        return None
    office_terms, mri_terms = office.get('benefits') or {}, mri.get('benefits') or {}
    if (office_terms.get('resolved_service_type') != '98'
            or mri_terms.get('resolved_service_type') != '62'
            or office_terms.get('copay_cents') not in (None, 0)
            or mri_terms.get('copay_cents') not in (None, 0)
            or any(term.get('active') is not True or term.get('network_status') != 'in_network'
                   or term.get('service_date_matches') is False or term.get('source_errors')
                   or term.get('deductible_remaining_cents') != 0
                   or term.get('oop_remaining_cents') != benefits['oop_remaining_cents']
                   for term in (office_terms, mri_terms))):
        return None
    try:
        percent = Decimal(str(office_terms['coinsurance_percent']))
        mri_percent = (Decimal(str(mri_terms['coinsurance_percent']))
                       if mri_terms.get('coinsurance_percent') is not None else percent)
    except (KeyError, InvalidOperation, TypeError):
        return None
    if (not percent.is_finite() or not mri_percent.is_finite()
            or not 0 < percent <= 100 or mri_percent != percent):
        return None
    assumed_mri = mri_terms.get('coinsurance_percent') is None
    shares = []
    for line in (office, mri):
        row = fees[line['id']]
        selected_code = selected[line['id']]
        units = line.get('units')
        unit_fee = row.get('unit_reference_cents')
        source = str(row.get('source_reference') or '')
        if (selected_code.get('code') != line.get('code') or selected_code.get('units') != units
                or line.get('modifiers') or selected_code.get('modifiers')
                or row.get('code') != line.get('code') or row.get('units') != units or row.get('modifiers')
                or type(units) is not int or units != 1
                or type(unit_fee) is not int or not 0 < unit_fee <= 100_000_000
                or (not source.startswith('library:') if line is office else
                    'bcbstx.com/' not in source)):
            return None
        share = int((Decimal(unit_fee) * percent / 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
        shares.append({'code': line['code'], 'units': 1, 'reference_cents': unit_fee,
                       'coinsurance_cents': share, 'source_reference': source})
    reference_total = sum(row['reference_cents'] for row in shares)
    coinsurance = sum(row['coinsurance_cents'] for row in shares)
    patient_share = min(coinsurance, benefits['oop_remaining_cents'])
    if patient_share <= 0:
        return None
    assumption = ('MRI coinsurance was not returned; the office percentage is assumed for the MRI. '
                  if assumed_mri else 'The same percentage was returned for both services. ')
    return {'basis': 'bcbstx_bluecard_mri_proxy', 'status': 'provisional',
            'reference_total_cents': reference_total, 'coinsurance_percent': str(percent),
            'copay_cents': 0, 'copay_unconfirmed': True, 'deductible_cents': 0,
            'coinsurance_cents': coinsurance, 'oop_reduction_cents': coinsurance - patient_share,
            'oop_remaining_cents': benefits['oop_remaining_cents'],
            'patient_share_cents': patient_share, 'lines': shares,
            'rate_source': reference.get('source') or 'Blue Cross Texas fee references',
            'deductible_source': 'Member-bound Stedi remaining individual medical deductible',
            'message': ('Conditional planning share: each fee reference × the office coinsurance rate, '
                        'rounded per CPT, then capped by the remaining individual out-of-pocket balance. '
                        + assumption + 'No fixed copay was returned for either CPT, so this share excludes copays. '
                        'The published MRI price is not this member’s confirmed BlueCard allowance. '
                        'Collection requires an approved refundable clinic deposit rule or a member-specific estimate.')}
