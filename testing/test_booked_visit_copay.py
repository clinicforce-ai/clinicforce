"""Visit copay collection uses positive, applicable payer evidence only."""
from copy import deepcopy

import pytest

from app.insurance import collection_guidance, encounter_summary
from app.insurance.collection.visit_copay import BASIS, quote


def booked(copay=3500, payer='Synthetic Commercial'):
    option = {'id': 'office-copay', 'kind': 'copay', 'service_type_code': '98',
              'network': 'IN_NETWORK', 'coverage_level': 'INDIVIDUAL', 'time_period': 'VISIT',
              'amount_cents': copay}
    benefits = {'active': True, 'service_date_matches': True, 'network_status': 'in_network',
                'network_source': 'clinic_library_contract', 'oop_remaining_cents': 10000,
                'identity': {'status': 'matched', 'match_version': 2, 'binding': 'synthetic'},
                'plan_details': {'names': [payer]}, 'reported_options': [option]}
    return {'appointment_id': 'synthetic-appointment', 'payer': payer,
            'service_date': '2026-12-22', 'checked_at': '2026-12-21T20:00:00Z',
            'eligibility_request_state': 'complete', 'payment_mode': 'insurance',
            'nmct_fixed_office_copay_advance_enabled': True,
            'appointment_context': {'place_of_service': '11'}, 'benefits': benefits,
            'price_range': {'mode': 'services', 'lines': [
                {'id': 'test', 'code': '95908', 'units': 1, 'benefits': {'active': True},
                 'allowed_cents': 10000, 'issues': ['Unresolved diagnostic benefits']}]}}


@pytest.mark.parametrize('payer', ['Synthetic Commercial', 'Aetna Open Access', 'UnitedHealthcare Choice Plus'])
def test_positive_visit_copay_is_collectible_once_for_booked_clinic_visit(payer):
    result = booked(payer=payer)
    guidance = collection_guidance.build(result)
    assert guidance['basis'] == BASIS
    assert guidance['amount_cents'] == 3500
    result['collection_guidance'] = guidance
    assert encounter_summary.build(result)['collect_today_cents'] == 3500
    result['collection_guidance']['amount_cents'] = 3501
    assert encounter_summary.build(result)['collect_today_cents'] is None


@pytest.mark.parametrize('copay', [0, None])
def test_zero_or_missing_visit_copay_preserves_existing_calculation(copay):
    result = booked(copay)
    assert quote(result) is None
    with_copay = collection_guidance.build(result)
    result['benefits']['reported_options'] = []
    assert collection_guidance.build(result) == with_copay


def test_full_copay_with_positive_remaining_balance_and_recorded_payment():
    result = booked()
    result['benefits']['oop_remaining_cents'] = 2000
    review = {'payments': {'reference': 'synthetic-payment', 'amount_cents': 500}}
    guidance = collection_guidance.build(result, review)
    assert guidance['amount_cents'] == 3500
    result['collection_guidance'] = guidance
    assert encounter_summary.build(result, review)['collect_today_cents'] == 3500


@pytest.mark.parametrize('change', ['conflict', 'secondary', 'protected', 'inactive', 'ambiguous',
                                    'out_of_network', 'no_collection', 'unrelated', 'procedure'])
def test_copay_does_not_override_member_or_service_protections(change):
    result = booked()
    benefits = result['benefits']
    if change == 'conflict':
        benefits['coverage_status_conflict'] = True
    elif change == 'secondary':
        benefits['has_secondary'] = True
    elif change == 'protected':
        benefits['qmb_status'] = 'protected'
    elif change == 'inactive':
        benefits['active'] = False
    elif change == 'ambiguous':
        row = deepcopy(benefits['reported_options'][0])
        row.update(id='other', amount_cents=0)
        benefits['reported_options'].append(row)
    elif change == 'out_of_network':
        benefits['network_status'] = 'out_of_network'
    elif change == 'no_collection':
        result['billing_note'] = {'kind': 'no_collection'}
    elif change == 'unrelated':
        benefits['reported_options'][0]['service_type_code'] = '86'
    elif change == 'procedure':
        benefits['reported_options'][0]['procedure_code'] = '99213'
    assert quote(result) is None
    assert collection_guidance.build(result)['basis'] != BASIS
