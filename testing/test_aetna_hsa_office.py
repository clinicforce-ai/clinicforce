
import pytest

from app.insurance import arrival_zero_default, encounter_summary
from app.insurance.collection import aetna_hsa_office


def booked():
    def row(kind, amount=None, *, level='FAMILY', network='IN_NETWORK',
            stc='30', period='', percent=None, note=''):
        return {'kind': kind, 'amount_cents': amount, 'percent': percent,
                'coverage_level': level, 'network': network, 'service_type_code': stc,
                'time_period': period, 'plan_association': 'medical', 'plan_index': 0,
                'payer_note': note}

    options = [
        row('copay', 0, stc='98', note='Specialist Visit or Evaluation Telemedicine Specialist Visit'),
        row('coinsurance', stc='98', percent='10.0',
            note='Primary Care Visit or Evaluation Specialist Visit or Evaluation'),
        row('deductible', 400000, period='CALENDAR_YEAR'),
        row('deductible', 0, period='REMAINING'),
        row('out_of_pocket', 800000, period='CALENDAR_YEAR'),
        row('out_of_pocket', 500000, period='REMAINING'),
    ]
    for period in ('CALENDAR_YEAR', 'REMAINING'):
        options += [row('deductible', 0, level='INDIVIDUAL', period=period),
                    row('out_of_pocket', 0, level='INDIVIDUAL',
                        network='IN_AND_OUT_OF_NETWORK', period=period)]
    identity = {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}
    lines = [{'code': code, 'id': code, 'units': 1, 'allowed_cents': fee,
              'allowed_basis': 'aetna_fee_schedule', 'rate_resolution': {'status': 'RESOLVED'},
              'benefits': {'identity': identity, 'active': True, 'service_date_matches': True}}
             for code, fee in [('99203', 10005), ('99204', 13555), ('99205', 18005)]]
    return {'payer': 'Aetna', 'payment_mode': 'insurance', 'appointment_id': 'synthetic',
            'checked_at': '2026-12-22T15:00:00Z', 'eligibility_request_state': 'complete',
            'service_date': '2026-12-22', 'appointment_context': {'place_of_service': '11'},
            'nmct_fixed_office_copay_advance_enabled': True, 'identity': identity,
            'plan_details': {'stedi': {'names': [aetna_hsa_office.PRODUCT]}},
            'benefits': {'active': True, 'identity': identity, 'service_date_matches': True,
                         'returned_service_dates': {'start': '2026-12-22'},
                         'network_status': 'in_network', 'network_source': 'clinic_product_roster',
                         'coverage_evidence': {'status': 'ACTIVE'}, 'reported_options': options},
            'price_range': {'mode': 'alternatives', 'lines': lines},
            'codes': [{'code': line['code'], 'units': 1} for line in lines]}


def test_booked_hsa_alternative_coinsurance_uses_lowest_proposed_level():
    result = booked()
    guidance = arrival_zero_default.apply(result, {'amount_cents': None})
    assert guidance['amount_cents'] == 1001
    assert guidance['basis'] == aetna_hsa_office.BASIS
    summary = encounter_summary.build({**result, 'collection_guidance': guidance})
    assert summary['collect_today_cents'] == 1001
    assert not summary['integrity_error']
    assert '$10.01–$18.01' in guidance['reason']


def test_verified_payments_reduce_the_advance_and_summary_rechecks():
    result = booked()
    review = {'payments': {'amount_cents': 300, 'reference': 'synthetic'}}
    guidance = arrival_zero_default.apply(result, {'amount_cents': None}, review)
    assert guidance['amount_cents'] == 701
    assert encounter_summary.build({**result, 'collection_guidance': guidance}, review)['collect_today_cents'] == 701
    guidance['amount_cents'] = 702
    assert encounter_summary.build({**result, 'collection_guidance': guidance}, review)['collect_today_cents'] is None


def test_prior_date_hsa_calculation_defers_until_automatic_visit_date_check():
    result = booked()
    result['benefits'].update(service_date_matches=False, returned_service_dates={'start': '2026-12-19'})
    for line in result['price_range']['lines']:
        line['benefits']['service_date_matches'] = False
    guidance = arrival_zero_default.apply(result, {'amount_cents': None})
    assert guidance['amount_cents'] == 0
    assert guidance['basis'] == 'claim_after_service'
    assert '$10.01–$18.01' in guidance['reason']


@pytest.mark.parametrize('edit', ['positive_copay', 'positive_individual_limit', 'missing_fee',
                                  'telemedicine_only', 'secondary', 'adverse', 'other_product'])
def test_unproven_family_only_cost_share_cannot_set_advance(edit):
    result = booked()
    options = result['benefits']['reported_options']
    if edit == 'positive_copay':
        options[0]['amount_cents'] = 2500
    elif edit == 'positive_individual_limit':
        next(row for row in options if row['kind'] == 'out_of_pocket' and
             row['coverage_level'] == 'INDIVIDUAL')['amount_cents'] = 200000
    elif edit == 'missing_fee':
        result['price_range']['lines'][0]['allowed_cents'] = None
    elif edit == 'telemedicine_only':
        options[1]['payer_note'] = 'Telemedicine Specialist Visit'
    elif edit == 'secondary':
        result['benefits']['has_secondary'] = True
    elif edit == 'adverse':
        result['price_range']['lines'][0]['benefits']['active'] = False
    else:
        result['plan_details']['stedi']['names'] = ['Aetna Choice POS II']
    assert aetna_hsa_office.quote(result) is None
