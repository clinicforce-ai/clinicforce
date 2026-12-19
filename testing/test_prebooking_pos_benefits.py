"""Retain exact encounter financial scope when a payer returns a generic default."""

import pytest

from app.insurance import commercial
from test_prebooking_financial_agent import DAY, NPI, payer_response


def pos_response():
    payload = payer_response('98')
    common = {'coverageLevel': 'INDIVIDUAL', 'network': {'indicator': 'IN_NETWORK'}}
    office = {**common, 'service': {'system': 'STC', 'value': '98'}, 'priorAuthIndicator': 'NOT_REQUIRED'}
    exact = {**office, 'placesOfService': [{'code': code} for code in ('02', '10', '11', '12', '81')]}
    general = {**common, 'service': {'system': 'STC', 'value': '30'}}
    payload['plans'][0]['benefits'].update(
        coPayment=[{**exact, 'amount': '25'}, {**office, 'amount': '0'}],
        coInsurance=[{**exact, 'percent': '0'}, {**office, 'percent': '0'}],
        deductible=[{**general, 'timePeriod': 'CONTRACT', 'amount': '3000'},
                    {**general, 'timePeriod': 'REMAINING', 'amount': '3000'}],
        outOfPocket=[{**general, 'timePeriod': 'CONTRACT', 'amount': '3000'},
                     {**general, 'timePeriod': 'REMAINING', 'amount': '3000'}],
    )
    return payload


def normalize(payload, pos, prebooking=True):
    return commercial.normalize_stedi_271(payload, '98', True, procedure_code='99213',
        service_date=DAY, place_of_service=pos, provider_npi=NPI, provider_specialties=['Neurology'],
        visit_context={'prebooking': prebooking})


@pytest.mark.parametrize('pos', ['10', '11'])
def test_explicit_location_cost_share_overrides_same_scope_generic_default(pos):
    terms = normalize(pos_response(), pos)
    assert terms['copay_cents'] == 2500
    assert terms['coinsurance_percent'] == '0'
    assert terms['deductible_remaining_cents'] == 300000
    assert terms['oop_remaining_cents'] == 300000
    assert terms.get('deductible_applies') is None
    assert terms['deductible_applicability'] == 'UNKNOWN'
    assert terms['copay_id'] == 'plans[0].benefits.coPayment[0]'
    assert terms['resolved_copay_place_of_service'] == pos
    assert any(row['id'] == 'plans[0].benefits.coPayment[1]' and row['amount_cents'] == 0
               for row in terms['reported_options'])


def test_generic_cost_share_applies_outside_explicit_location_set():
    terms = normalize(pos_response(), '19')
    assert terms['copay_cents'] == 0
    assert terms['copay_id'] == 'plans[0].benefits.coPayment[1]'


def test_booked_path_preserves_existing_selection():
    assert normalize(pos_response(), '10', prebooking=False)['copay_cents'] is None


def test_location_is_not_an_override_for_a_different_qualifier():
    payload = pos_response()
    payload['plans'][0]['benefits']['coPayment'][1]['messages'] = ['Deductible waived']
    assert normalize(payload, '10')['copay_cents'] is None


def test_competing_location_specific_values_remain_unresolved():
    payload = pos_response()
    copays = payload['plans'][0]['benefits']['coPayment']
    copays.append({**copays[0], 'amount': '50'})
    assert normalize(payload, '10')['copay_cents'] is None
