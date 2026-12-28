"""Medicare Advantage specialist office benefits and safe check-in collection."""

import pytest

from app.insurance import commercial, collection_guidance, encounter_summary

DAY = '2026-12-22'
PRODUCT = 'LPPO-AARP MEDICARE ADVANTAGE GIVEBACK FROM UHC TX-'
IDENTITY = {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}


def receipt():
    def row(stc, **details):
        return {'service': {'system': 'STC', 'value': stc}, 'coverageLevel': 'INDIVIDUAL',
                'network': {'indicator': 'IN_NETWORK'}, **details}

    return {'payerId': '87726', 'subscriber': {'memberId': 'SYNTHETIC'}, 'plans': [{'benefits': {
        'statuses': [row('30', status='ACTIVE_COVERAGE', planCoverageDescription=PRODUCT),
                     row('98', status='ACTIVE_COVERAGE')],
        'coPayment': [row('98', amount='0', timePeriod='VISIT'),
                      row('BY', amount='45', timePeriod='DAY', messages=['OFFICE VISIT SPECIALIST']),
                      row('BY', amount='0', timePeriod='VISIT', messages=['OFFICE VISIT PRIMARY CARE PROV'])],
        'coInsurance': [row('98', percent='0', timePeriod='VISIT'),
                        row('BY', percent='0', timePeriod='DAY', messages=['OFFICE VISIT SPECIALIST']),
                        row('BY', percent='0', timePeriod='VISIT', messages=['OFFICE VISIT PRIMARY CARE PROV'])],
        'deductible': [row('30', amount='0', timePeriod='CALENDAR_YEAR', network={'indicator': 'IN_AND_OUT_OF_NETWORK'})],
        'outOfPocket': [row('30', amount='8000', timePeriod='REMAINING', insuranceType='PREFERRED_PROVIDER_ORGANIZATION_PPO')],
    }}]}


def normalize(raw, specialties=['Neurology']):
    return commercial.normalize_stedi_271(raw, '98', True, procedure_code='99213',
        service_date=DAY, place_of_service='11', provider_specialties=specialties,
        office_service_types=['98', 'BQ', 'BY', '1'])


def booked(terms):
    benefits = {**terms, 'identity': IDENTITY, 'network_source': 'clinic_library_contract',
                'qmb_status': 'unknown'}
    return {'payer': 'UnitedHealthcare', 'payment_mode': 'insurance',
            'appointment_id': 'synthetic-appointment', 'service_date': DAY,
            'checked_at': '2026-12-21T20:00:00Z', 'eligibility_request_state': 'complete',
            'nmct_fixed_office_copay_advance_enabled': True,
            'appointment_context': {'place_of_service': '11'}, 'identity': IDENTITY,
            'plan_details': {'stedi': {'names': [PRODUCT]}}, 'benefits': benefits,
            'selected_ids': ['office'], 'codes': [{'id': 'office', 'code': '99213', 'units': 1}],
            'price_range': {'mode': 'services', 'lines': [{'id': 'office', 'code': '99213',
                'units': 1, 'allowed_cents': None, 'benefits': terms}]}}


def test_specialist_by_benefit_takes_precedence_over_generic_98():
    terms = normalize(receipt())
    assert terms['copay_cents'] == 4500
    assert terms['coinsurance_percent'] == '0'


def test_unverified_qmb_medical_office_copay_has_zero_arrival():
    result = booked(normalize(receipt()))
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 0
    assert guidance['basis'] == 'claim_after_service'
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 0


def test_primary_care_keeps_generic_office_benefit():
    assert normalize(receipt(), ['Family Medicine'])['copay_cents'] == 0


def test_commercial_plan_does_not_use_medicare_priority():
    raw = receipt()
    raw['plans'][0]['benefits']['statuses'][0]['planCoverageDescription'] = 'UHC Choice Plus'
    assert normalize(raw)['copay_cents'] == 0


@pytest.mark.parametrize('change', [
    {'eligibility_request_state': 'partial'},
    {'card_check': {'status': 'conflict'}},
    {'identity': {'status': 'review', 'differences': [{'field': 'birth_date'}]}},
])
def test_unverified_qmb_rule_requires_eligible_booked_visit(change):
    result = {**booked(normalize(receipt())), **change}
    guidance = collection_guidance.build(result)
    assert (guidance.get('collection_rule') or {}).get('reference') != (
        'NMCT UHC Medicare Advantage office check-in hold for unverified QMB status')


def test_booked_medical_hmo_limit_with_vision_and_automatic_protection():
    raw = receipt()
    rows = raw['plans'][0]['benefits']
    hmo = 'HEALTH_MAINTENANCE_ORGANIZATION_HMO_MEDICARE_RISK'
    rows['statuses'][0].update(insuranceType=hmo, planCoverageDescription='Medicare Advantage HMO')
    rows['statuses'].append({**rows['statuses'][0], 'insuranceType': None, 'planCoverageDescription': 'Vision'})
    rows['outOfPocket'][0].update(insuranceType=hmo, amount='20')
    terms = normalize(raw)
    assert terms['oop_remaining_cents'] == 2000
    result = booked(terms)
    result['plan_details']['stedi'] = terms['plan_details']
    result['billing_protection'] = {'status': 'not_qmb', 'service_date': DAY, 'verified_at': DAY,
                                    'identity_binding': IDENTITY['binding'], 'reference': 'synthetic'}
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 2000
    assert guidance['visit_copay_evidence']['copay_cents'] == 4500
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 2000
    for status in ('qmb', 'unknown'):
        result['billing_protection']['status'] = status
        assert collection_guidance.build(result)['amount_cents'] in (None, 0)
    rows['outOfPocket'][0]['insuranceType'] = None
    assert normalize(raw)['oop_remaining_cents'] is None
