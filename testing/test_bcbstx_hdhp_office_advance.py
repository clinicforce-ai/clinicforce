"""A sourced family deductible default supports a deductible-first office advance."""
from copy import deepcopy

import pytest
from app.insurance import collection_guidance, commercial, encounter_summary, visit_estimate
from testing.synthetic_policy import ADVANCE_POLICY


DAY = '2026-12-23'
IDENTITY = {'status': 'matched', 'binding': 'synthetic-hdhp-member', 'match_version': 2}


def visit(*, deductible='1200', oop='2400', default_note=True, waiver=False):
    office = {'service': {'system': 'STC', 'value': '98'},
              'coverageLevel': 'INDIVIDUAL', 'network': {'indicator': 'IN_NETWORK'}}
    general = {**office, 'service': {'system': 'STC', 'value': '30'}}
    family = {**general, 'coverageLevel': 'FAMILY'}
    name = 'SF HDHP HERITAGE'
    raw = {'payerId': 'QDTRP', 'subscriber': {'dates': {'service': {'start': DAY}}},
           'plans': [{'name': name, 'benefits': {
               'statuses': [{**general, 'status': 'Active Coverage'}],
               'coPayment': [{**office, 'network': {'indicator': 'IN_AND_OUT_OF_NETWORK'},
                              'amount': '0', 'messages': ['BENEFITCLASS-SPECIALIST']}],
               'coInsurance': [{**office, 'percent': '0.2', 'messages': ['BENEFITCLASS-SPECIALIST']}],
               'deductible': [{**family, 'amount': '3400', 'timePeriod': 'CALENDAR_YEAR'},
                              {**family, 'amount': deductible, 'timePeriod': 'REMAINING',
                               'messages': ['DEDUCTIBLE APPLIES TO ALL BENEFITS UNLESS OTHERWISE INDICATED.']
                               if default_note else []},
                              {**office, 'amount': '0', 'messages': ['BENEFITCLASS-NICOTINE DEPENDENCY',
                               'DEDUCTIBLE DOES NOT APPLY TO THIS BENEFIT']}],
               'outOfPocket': [{**general, 'amount': '5000', 'timePeriod': 'CALENDAR_YEAR'},
                               {**general, 'amount': oop, 'timePeriod': 'REMAINING'},
                               {**family, 'amount': '10000', 'timePeriod': 'CALENDAR_YEAR'},
                               {**family, 'amount': '8000', 'timePeriod': 'REMAINING'}],
           }}]}
    if waiver:
        raw['plans'][0]['benefits']['deductible'].append({**office, 'amount': '0',
            'messages': ['BENEFITCLASS-SPECIALIST', 'DEDUCTIBLE DOES NOT APPLY TO THIS BENEFIT']})
    benefits = commercial.normalize_stedi_271(raw, '98', True, service_date=DAY,
        procedure_code='99213', place_of_service='11', provider_specialties=['Neurology'],
        office_service_types=['98', 'BQ', 'BY', '1'])
    benefits.update(identity=IDENTITY, network_source='clinic_library_contract')
    codes = [{'id': 'office', 'code': '99213', 'units': 1, 'modifiers': []}]
    rates = [{'code': '99213', 'allowed_cents': 8015, 'basis': 'bcbstx_rate_fallback',
              'source_reference': 'library:synthetic-fee'}]
    price = visit_estimate.price_lines(codes, rates, benefits,
        {'cost_share': 'payer_returned', 'office_service_types': ['98', 'BQ', 'BY', '1'],
         'provider_specialties': ['Neurology'], 'place_of_service': '11'},
        payload=raw, service_date=DAY)
    return {'payment_mode': 'insurance', 'payer': 'Blue Cross Blue Shield Tx',
        'stedi_payer': {'id': 'QDTRP'}, 'service_date': DAY,
        'eligibility_request_state': 'complete', 'checked_at': '2026-12-21T14:00:00Z',
        'plan_details': {'stedi': {'names': [name]}}, 'reason': '6 week follow-up',
        'appointment_context': {'place_of_service': '11', 'rendering_provider': {'roles': ['Neurology']}},
        'codes': codes, 'selected_ids': ['office'], 'service_selection_status': 'preview',
        'service_plan': {'recommended_ids': ['office']},
        'nmct_bcbstx_refundable_advance_enabled': True, 'collection_policy': deepcopy(ADVANCE_POLICY),
        'identity': IDENTITY, 'card_check': {'status': 'unavailable'},
        'benefits': benefits, 'price_range': price}


def test_hdhp_office_advance_applies_explicit_family_deductible_before_coinsurance():
    result = visit()
    terms = result['price_range']['lines'][0]['benefits']
    assert terms['deductible_balance_scope'] == 'family_fallback'
    assert terms['deductible_applies'] is True
    assert result['price_range']['complete']
    calculation = result['price_range']['lines'][0]['calculation']
    assert calculation['deductible_cents'] == 8015
    assert calculation['coinsurance_cents'] == 0
    assert calculation['coinsurance_percent'] == '20.0'
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 8015
    summary = encounter_summary.build({**result, 'collection_guidance': guidance})
    assert summary['collect_today_cents'] == 8015
    assert summary['integrity_error'] is None
    assert summary['complete'] is True


@pytest.mark.parametrize(('deductible', 'oop', 'expected'), [('40', '2400', 4803), ('40', '30', 3000)])
def test_family_deductible_first_then_coinsurance_and_oop_cap(deductible, oop, expected):
    result = visit(deductible=deductible, oop=oop)
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == expected
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == expected
    review = {'payments': {'reference': 'synthetic receipt', 'amount_cents': 1100}}
    assert collection_guidance.build(result, review)['amount_cents'] == expected - 1100


def test_family_default_needs_source_and_respects_specialist_exception():
    for result in (visit(default_note=False), visit(waiver=True)):
        terms = result['price_range']['lines'][0]['benefits']
        assert terms.get('deductible_default_source') != 'bcbstx_heritage_family_deductible'
        assert collection_guidance.build(result)['amount_cents'] != 8015


@pytest.mark.parametrize('change', [
    lambda r: r['benefits'].update(active=False),
    lambda r: r['benefits'].update(has_secondary=True),
    lambda r: r['benefits'].update(network_status='unknown'),
    lambda r: r['identity'].update(status='review'),
    lambda r: r['card_check'].update(status='conflict'),
    lambda r: r['collection_policy'].update(mode='collect_verified_copay'),
    lambda r: r['price_range']['lines'][0]['benefits']['requirements']['authorization'].update(status='denied'),
])
def test_family_default_advance_respects_collection_gates(change):
    result = visit()
    result['identity'] = deepcopy(result['identity'])
    change(result)
    assert collection_guidance.build(result)['amount_cents'] != 8015
