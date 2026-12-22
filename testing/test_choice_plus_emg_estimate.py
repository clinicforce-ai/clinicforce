"""Regression for the provisional Choice Plus diagnostic advance."""
from unittest.mock import patch

import pytest

from app.api.routers import commercial_estimator as api
from app.insurance import collection_guidance, commercial, encounter_summary, payer_fees


DAY = '2026-12-17'
IDENTITY = {'status': 'matched', 'match_version': 2, 'binding': 'fixture-member'}
CODES = [{'id': 'ncs', 'code': '95908', 'units': 1}, {'id': 'emg', 'code': '95886', 'units': 1}]


def evidence(cob_end, service_date_echo=None):
    def row(service, **details):
        return {'service': {'system': 'STC', 'value': service}, 'coverageLevel': 'INDIVIDUAL',
                'network': {'indicator': 'IN_NETWORK'}, **details}

    return {'payerId': '87726', 'payer': {'name': {'organization': 'UnitedHealthcare'}},
            'subscriber': {'memberId': 'SYNTHETIC', **({'dates': {'service': service_date_echo}}
                           if service_date_echo else {})},
            'plans': [{'benefits': {
                'statuses': [row('30', status='ACTIVE_COVERAGE', planCoverageDescription='UNITEDHEALTHCARE CHOICE PLUS'),
                             row('30', status='ACTIVE_COVERAGE', planCoverageDescription='Synthetic vision'),
                             row('73', status='ACTIVE_COVERAGE', planCoverageDescription='UNITEDHEALTHCARE CHOICE PLUS')],
                'otherOrAdditionalPayer': [row('30', relatedEntities=[{'type': 'PRIMARY_PAYER',
                    'name': {'organization': 'BCBS OF TEXAS'}}],
                    dates={'coordinationOfBenefits': {'start': '2026-08-18', 'end': cob_end}},
                    additionalInformation={'memberId': 'SYNTHETIC'})],
                'coPayment': [row('73', amount='0', timePeriod='VISIT')],
                'coInsurance': [row('73', percent='0.1', timePeriod='VISIT')],
                'deductible': [row('30', amount='0', timePeriod='CALENDAR_YEAR')],
                'limitations': [row('73', amount='0', timePeriod='VISIT',
                                    messages=['ADDITIONAL COVERED PER OCCURRENCE'])],
                'outOfPocket': [row('30', amount='900', timePeriod='REMAINING', insuranceType='COMMERCIAL'),
                                row('30', amount='0', timePeriod='CALENDAR_YEAR')],
            }}]}


@pytest.mark.parametrize(('cob_end', 'date_echo', 'expected'), [
    ('2026-09-01', None, 1914),
    (DAY, None, None),
    (None, None, None),
    ('invalid-date', None, None),
    ('2026-09-01', '2026-12-16', None),
])
def test_choice_plus_emg_ignores_only_expired_coordination(
    cob_end, date_echo, expected,
):
    raw = evidence(cob_end, date_echo)
    terms = commercial.normalize_stedi_271(raw, '73', True, service_date=DAY, place_of_service='11')
    terms.update(identity=IDENTITY, network_source='clinic_library_contract')
    inputs = {'service_date': DAY, 'place_of_service': '11', 'rendering_provider': {'npi': '1234567890'}}
    source = {'payer_plan_bound': False, 'active_coverages': 1, 'rendering_provider': inputs['rendering_provider']}
    uhc = {'id': 'synthetic-uhc', 'line_id': 'emg', 'code': '95886', 'units': 1,
           'allowed_cents': 8600, 'basis': 'payer_fee_schedule'}

    def reference(result, *_):
        result['temporary_rate_reference'] = {'reference_place_of_service': '11', 'lines': [
            {'id': 'ncs', 'code': '95908', 'units': 1, 'unit_reference_cents': 10540,
             'source_reference': 'library:synthetic-bcbstx'}]}

    with patch.object(payer_fees, 'active_schedule', return_value=True), \
         patch.object(payer_fees, 'matching_rates', return_value=[uhc]), \
         patch.object(api.network_participation, 'is_nmct_practice', return_value=True), \
         patch('app.api.routers.commercial_flow.commercial_previsit_rate_fallback._attach_temporary_blue_cross_rates',
               side_effect=reference):
        price, _ = api._previsit_range('synthetic-clinic', inputs, source, '87726', CODES, terms,
                                       payload=raw, payer_name='UnitedHealthcare')
    result = {'payer': 'UnitedHealthcare', 'service_date': DAY, 'payment_mode': 'insurance',
              'appointment_id': 'synthetic-booking',
              'checked_at': '2026-12-17T15:00:00Z', 'eligibility_request_state': 'complete',
              'appointment_context': {'place_of_service': '11'}, 'nmct_fixed_office_copay_advance_enabled': True,
              'codes': CODES, 'selected_ids': ['ncs', 'emg'], 'service_selection_status': 'selected',
              'benefits': terms, 'price_range': price}
    guidance = collection_guidance.build(result)
    result['collection_guidance'] = guidance
    summary = encounter_summary.build(result)
    assert guidance.get('amount_cents') == summary['collect_today_cents'] == expected
    if expected is not None:
        assert price['patient_max_cents'] == expected
        assert summary['integrity_error'] is None


@pytest.mark.parametrize(('limit_amount', 'quantity', 'annotated', 'expected'), [
    ('0', None, True, 0),
    ('0', None, False, None),
    ('20', None, True, None),
    ('0', {'qualifier': 'VISITS', 'value': '1'}, True, None),
])
def test_choice_plus_zero_cost_diagnostic_bundle(limit_amount, quantity, annotated, expected):
    raw = evidence('2026-09-01')
    payer = raw['plans'][0]['benefits']
    payer['coInsurance'][0]['percent'] = '0'
    # An office visit copay must not be applied to a diagnostic-only bundle.
    payer['coPayment'].append({**payer['coPayment'][0], 'amount': '35',
                              'service': {'system': 'STC', 'value': '98'}})
    payer['limitations'][0]['amount'] = limit_amount
    if quantity:
        payer['limitations'][0]['quantity'] = quantity
    unlabelled = dict(payer['limitations'][0])
    unlabelled.pop('messages')
    if annotated:
        payer['limitations'].append(unlabelled)
    else:
        payer['limitations'] = [unlabelled]
    codes = [CODES[0], {**CODES[1], 'code': '95885'}]
    terms = commercial.normalize_stedi_271(raw, '73', True, service_date=DAY, place_of_service='11')
    terms.update(identity=IDENTITY, network_source='clinic_library_contract')
    inputs = {'service_date': DAY, 'place_of_service': '11', 'rendering_provider': {'npi': '1234567890'}}
    source = {'payer_plan_bound': True, 'active_coverages': 1, 'rendering_provider': inputs['rendering_provider']}

    def reference(result, *_):
        result['temporary_rate_reference'] = {'reference_place_of_service': '11', 'lines': [
            {'id': line['id'], 'code': line['code'], 'units': 1, 'unit_reference_cents': 6000,
             'source_reference': 'library:synthetic-bcbstx'} for line in codes]}

    with patch.object(payer_fees, 'active_schedule', return_value=True), \
         patch.object(payer_fees, 'matching_rates', return_value=[]), \
         patch.object(api.network_participation, 'is_nmct_practice', return_value=True), \
         patch('app.api.routers.commercial_flow.commercial_previsit_rate_fallback._attach_temporary_blue_cross_rates',
               side_effect=reference):
        price, _ = api._previsit_range('synthetic-clinic', inputs, source, '87726', codes, terms,
                                       payload=raw, payer_name='UnitedHealthcare')
    result = {'payer': 'UnitedHealthcare', 'service_date': DAY, 'payment_mode': 'insurance',
              'checked_at': '2026-12-17T15:00:00Z', 'eligibility_request_state': 'complete',
              'appointment_context': {'place_of_service': '11'}, 'nmct_fixed_office_copay_advance_enabled': True,
              'codes': codes, 'selected_ids': ['ncs', 'emg'], 'service_selection_status': 'selected',
              'benefits': terms, 'price_range': price}
    guidance = collection_guidance.build(result)
    result['collection_guidance'] = guidance
    summary = encounter_summary.build(result)
    assert guidance.get('amount_cents') == summary['collect_today_cents'] == expected
    if expected is not None:
        assert price['patient_max_cents'] == expected
        assert summary['integrity_error'] is None
