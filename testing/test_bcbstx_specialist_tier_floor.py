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
