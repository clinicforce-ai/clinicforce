"""Synthetic Blue Access specialist tier evidence and arrival collection."""

from copy import deepcopy

from app.insurance import collection_guidance, commercial, encounter_summary, visit_estimate
from testing.synthetic_policy import ADVANCE_POLICY


DAY = '2026-12-16'
IDENTITY = {'status': 'matched', 'binding': 'synthetic-blue-access-member', 'match_version': 2}


def office_271():
    office = {'service': {'system': 'STC', 'value': '98'},
              'coverageLevel': 'INDIVIDUAL', 'network': {'indicator': 'IN_NETWORK'}}
    general = {'service': {'system': 'STC', 'value': '30'},
               'coverageLevel': 'INDIVIDUAL', 'network': {'indicator': 'IN_NETWORK'}}
    return {'payerId': 'QDTRP',
        'subscriber': {'dates': {'service': {'start': DAY}}},
        'plans': [{'name': 'BLUE ACCESS PPO', 'benefits': {
            'statuses': [{'status': 'Active Coverage', **general}],
            'coPayment': [
                {**office, 'amount': '50', 'timePeriod': 'VISIT',
                 'messages': ['SPECIALIST', 'ANTHEM DIAMOND PROVIDER']},
                {**office, 'amount': '75', 'timePeriod': 'VISIT', 'messages': ['SPECIALIST']},
                {**office, 'amount': '25', 'timePeriod': 'VISIT',
                 'messages': ['ANTHEM DIAMOND PROVIDER', 'INCLUSIONS FAMILY PLANNING']},
                {**office, 'amount': '50', 'timePeriod': 'VISIT',
                 'messages': ['INCLUSIONS FAMILY PLANNING']}],
            'deductible': [
                {**office, 'amount': '0', 'timePeriod': 'CALENDAR_YEAR',
                 'messages': ['SPECIALIST']},
                {**office, 'amount': '0', 'timePeriod': 'CALENDAR_YEAR',
                 'messages': ['SPECIALIST', 'ANTHEM DIAMOND PROVIDER']},
                {**office, 'amount': '0', 'timePeriod': 'CALENDAR_YEAR',
                 'messages': ['INCLUSIONS FAMILY PLANNING']},
                {**office, 'amount': '0', 'timePeriod': 'CALENDAR_YEAR',
                 'messages': ['ANTHEM DIAMOND PROVIDER', 'INCLUSIONS FAMILY PLANNING']},
                {**general, 'amount': '437', 'timePeriod': 'REMAINING'}],
            'outOfPocket': [{**general, 'amount': '3074.24', 'timePeriod': 'REMAINING'}],
        }}]}


def visit():
    raw = office_271()
    benefits = commercial.normalize_stedi_271(
        raw, '98', True, service_date=DAY, place_of_service='11',
        procedure_code='99203', provider_specialties=['Neurology'])
    benefits.update(identity=IDENTITY, network_status='in_network',
                    network_source='clinic_group_agreement', oop_remaining_cents=307424,
                    coverage_evidence={'status': 'ACTIVE', 'start': DAY})
    codes = [{'id': str(code), 'code': str(code), 'units': 1, 'modifiers': [],
              'source': 'conditional office E/M alternative'} for code in (99203, 99204, 99205)]
    rates = [{'code': str(code), 'allowed_cents': cents,
              'source_reference': 'library:synthetic-blue-access-fee'}
             for code, cents in ((99203, 10117), (99204, 15160), (99205, 20023))]
    price = visit_estimate.price_lines(codes, rates, benefits,
        {'cost_share': 'payer_returned', 'office_service_types': ['98'],
         'provider_specialties': ['Neurology'], 'place_of_service': '11'},
        payload=raw, service_date=DAY, alternatives=True)
    return {'payer': 'Blue Cross Blue Shield Tx', 'stedi_payer': {'id': 'QDTRP'},
        'payment_mode': 'insurance', 'service_date': DAY,
        'checked_at': DAY + 'T16:30:00+00:00', 'requested_service_types': ['98'],
        'plan_details': {'stedi': {'names': ['BLUE ACCESS PPO']}},
        'reason': 'Abnormal imaging and headaches',
        'appointment_context': {'place_of_service': '11',
                                'rendering_provider': {'roles': ['Neurology']}},
        'service_plan': {'kind': 'office', 'method': 'appointment', 'recommended_ids': []},
        'codes': codes, 'selected_ids': [], 'service_selection_status': 'preview',
        'nmct_fixed_office_copay_advance_enabled': True,
        'collection_policy': ADVANCE_POLICY,
        'card_check': {'status': 'unavailable'},
        'identity': IDENTITY, 'benefits': benefits,
        'network_evidence': {'decision': 'confirmed_participating'},
        'price_range': price}


def test_tier_ambiguity_collects_only_the_common_specialist_floor():
    result = visit()
    assert result['benefits']['copay_cents'] is None
    assert all(line['benefits']['copay_cents'] is None for line in result['price_range']['lines'])
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 5000
    assert guidance['collection_rule']['mode'] == 'bcbstx_specialist_tier_floor'
    assert guidance['payer_reported_office_copay_options_cents'] == [5000, 7500]
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 5000
    assert 'refundable' in guidance['reason'].lower()


def test_tier_floor_deducts_verified_visit_payment():
    result = visit()
    guidance = collection_guidance.build(result, {'payments': {
        'reference': 'synthetic-receipt', 'amount_cents': 2000}})
    assert guidance['amount_cents'] == 3000


def test_tier_floor_stops_on_conflicting_or_different_care():
    original = visit()
    for change in (
        lambda r: r.update(reason='Family planning consultation'),
        lambda r: r['benefits'].update(oop_remaining_cents=0),
        lambda r: r['benefits'].update(has_secondary=True),
        lambda r: r['benefits'].update(network_status='unknown', network_source=None),
        lambda r: r['card_check'].update(status='conflict'),
        lambda r: r['appointment_context'].update(place_of_service='10'),
        lambda r: r['collection_policy'].update(mode='defer_to_claim'),
        lambda r: r['price_range']['lines'].append({'id': 'mri', 'code': '70551', 'units': 1,
                                                    'benefits': {}}),
    ):
        result = deepcopy(original)
        change(result)
        assert collection_guidance.build(result)['amount_cents'] != 5000


def deductible_visit():
    result = visit()
    raw = office_271()
    plan = raw['plans'][0]
    plan['name'] = 'PREFERRED_PROVIDER_ORG_(PPO)'
    terms = plan['benefits']
    office = {'service': {'system': 'STC', 'value': '98'},
              'coverageLevel': 'INDIVIDUAL', 'network': {'indicator': 'IN_NETWORK'}}
    general = {**office, 'service': {'system': 'STC', 'value': '30'}}
    terms['coPayment'] = []
    terms['coInsurance'] = [{**office, 'percent': '0.20', 'messages': ['SPECIALIST']}]
    terms['deductible'] = [{**general, 'amount': '4000', 'timePeriod': 'CALENDAR_YEAR'},
                           {**general, 'amount': '500', 'timePeriod': 'REMAINING'}]
    terms['outOfPocket'] = [{**general, 'amount': '6000', 'timePeriod': 'CALENDAR_YEAR'},
                            {**general, 'amount': '1500', 'timePeriod': 'REMAINING'}]
    benefits = commercial.normalize_stedi_271(raw, '98', True, service_date=DAY,
        place_of_service='11', provider_specialties=['Neurology'])
    benefits.update(identity=IDENTITY, network_source='clinic_library_contract')
    rates = [{'code': code, 'allowed_cents': fee,
              'basis': 'bcbstx_rate_fallback', 'source_reference': 'library:synthetic-fees'}
             for code, fee in [('99203', 10000), ('99204', 15000), ('99205', 20000)]]
    price = visit_estimate.price_lines(result['codes'], rates, benefits,
        {'cost_share': 'payer_returned', 'office_service_types': ['98'],
         'provider_specialties': ['Neurology'], 'place_of_service': '11'},
        payload=raw, service_date=DAY, alternatives=True)
    result.update(benefits=benefits, price_range=price, plan_details={'stedi': {'names': [plan['name']]}})
    return result


def test_deductible_office_alternatives_have_one_refundable_arrival_amount():
    result = deductible_visit()
    assert result['price_range']['complete']
    assert result['price_range']['patient_min_cents'] == 10000
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 10000
    assert guidance['collection_rule']['mode'] == 'bcbstx_office_alternative_advance'
    assert result['selected_ids'] == []
    summary = encounter_summary.build({**result, 'collection_guidance': guidance})
    assert summary['collect_today_cents'] == 10000
    assert summary['integrity_error'] is None
    assert summary['estimated_later_balance_cents'] is None
    review = {'payments': {'reference': 'synthetic receipt', 'amount_cents': 2500}}
    assert collection_guidance.build(result, review)['amount_cents'] == 7500
    review['payments']['amount_cents'] = 15000
    assert collection_guidance.build(result, review)['amount_cents'] == 0


def test_deductible_office_advance_keeps_financial_and_coverage_gates():
    result = deductible_visit()
    for change in (
        lambda r: r['benefits'].update(has_secondary=True),
        lambda r: r['benefits'].update(network_status='unknown'),
        lambda r: r['benefits'].update(service_date_matches=False),
        lambda r: r['card_check'].update(status='conflict'),
        lambda r: r['collection_policy'].update(mode='collect_verified_copay'),
        lambda r: r['price_range'].update(complete=False),
        lambda r: r['price_range']['lines'][0]['benefits'].update(deductible_applies=False),
        lambda r: r['price_range']['lines'][0]['calculation'].update(patient_cents=1),
        lambda r: r['price_range']['lines'][0]['benefits'].update(source_errors=[{'kind': 'invalid'}]),
        lambda r: r['price_range']['lines'][0]['benefits'].update(requirements={'authorization': {'status': 'denied'}}),
        lambda r: r['selected_ids'].append('99203'),
    ):
        unsafe = deepcopy(result)
        change(unsafe)
        assert collection_guidance.build(unsafe).get('collection_rule', {}).get('mode') != 'bcbstx_office_alternative_advance'
