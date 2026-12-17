from copy import deepcopy

import pytest
from app.api.routers import commercial_estimator as api

from app.api.routers.commercial_flow import commercial_recovery_cards as cards
from app.api.routers.commercial_flow.commercial_ecw_evidence import _coverage_snapshot
from app.insurance import collection_guidance, encounter_summary, identity


@pytest.fixture
def policy():
    inputs = {'member_id': '123456789', 'relationship': '18', 'service_date': '2026-12-17',
              'patient': {'patient_first_name': 'Pat', 'patient_last_name': 'Example',
                          'patient_birth_date': '1950-01-01'},
              'subscriber': {'firstName': 'Pat', 'lastName': 'Example', 'birthDate': '1950-01-01'}}
    source = {'_patient_id': 'patient', 'coverage_id': 'policy', 'active_coverages': 1,
              'payer': 'UHC Medicare', 'rendering_provider': {'npi': '1234567890',
                  'first_name': 'Provider', 'last_name': 'Example'}}
    card = {'status': 'read', 'source': 'ecw_card', 'count': 2, 'fields': {
        'member_id': '123456789-00', 'payer': 'UnitedHealthcare'}}
    return inputs, source, card


def test_uhc_printed_suffix_permits_one_ecw_inquiry(policy):
    inputs, source, card = policy
    check = api._compare_card_hints(card, inputs, source)
    assert check['status'] == 'conflict'
    assert cards._unique_ecw_member_conflict(check, _coverage_snapshot(inputs, source))
    assert inputs['member_id'] == '123456789'
    for changed in ({'member_id': '123456789-01'}, {'member_name': 'Other Person'},
                    {'birth_date': '1960-01-01'}, {'payer': 'Optum'}):
        altered = {**card, 'fields': {**card['fields'], **changed}}
        check = api._compare_card_hints(altered, inputs, source)
        assert not cards._unique_ecw_member_conflict(check, _coverage_snapshot(inputs, source))
        assert not cards.prepare_uhc_medicare_ecw_check(check, _coverage_snapshot(inputs, source), source)
    wrong_payer = api._compare_card_hints({**card, 'fields': {'payer': 'Optum'}}, inputs, source)
    assert not cards.prepare_uhc_medicare_ecw_check(wrong_payer, _coverage_snapshot(inputs, source), source)


@pytest.mark.parametrize('readable_card', [True, False])
def test_uhc_policy_requires_a_matching_payer_and_provider(policy, readable_card):
    inputs, source, card = policy
    if not readable_card:
        card['fields'] = {}
    names = ['LPPO-UNITEDHEALTHCARE GROUP MEDICARE ADVANTAGE (PP']
    result = {'card_check': api._compare_card_hints(card, inputs, source),
              'benefits': {'active': True, 'plan_details': {'names': names}}}
    assert cards.prepare_uhc_medicare_ecw_check(result['card_check'], _coverage_snapshot(inputs, source), source)
    payload = {'payerId': '87726', 'subscriber': {'memberId': '123456789',
               'firstName': 'Pat', 'lastName': 'Example', 'dateOfBirth': '1950-01-01'},
               'provider': {'npi': '1234567890'}}
    for override in ({'memberId': '999999999'}, {'dateOfBirth': '1960-01-01'}, {'lastName': 'Other'}):
        attempt = deepcopy(result)
        changed = {**payload, 'subscriber': {**payload['subscriber'], **override}}
        cards.confirm_uhc_medicare_ecw_check(attempt, changed, inputs, source, 'KMQTZ')
        assert 'uhc_medicare_ecw_response_match' not in attempt['card_check']
    wrong_provider = deepcopy(result)
    cards.confirm_uhc_medicare_ecw_check(
        wrong_provider, {**payload, 'provider': {'npi': '9999999999'}}, inputs, source, 'KMQTZ')
    assert 'uhc_medicare_ecw_response_match' not in wrong_provider['card_check']
    cards.confirm_uhc_medicare_ecw_check(result, payload, inputs, source, 'KMQTZ')
    assert result['card_check']['status'] == ('matched' if readable_card else 'unverified')
    assert bool(result['card_check'].get('payer_response_match')) == readable_card
    assert result['card_check']['uhc_medicare_ecw_response_match'] is True
    assert result['card_check']['conflicts'] == []

    terms = {'active': True, 'copay_cents': 1000, 'coinsurance_percent': '0',
             'deductible_remaining_cents': 0, 'oop_remaining_cents': 246977}
    result.update(payment_mode='insurance', payer='UHC Medicare', service_date='2026-12-17',
                  checked_at='2026-12-17T15:00:00Z', appointment_context={'place_of_service': '11'},
                  selected_ids=['office'], nmct_fixed_office_copay_advance_enabled=True,
                  identity=identity.stedi_response_identity(payload, _coverage_snapshot(inputs, source)),
                  price_range={'mode': 'services', 'complete': False, 'lines': [{
                      'id': 'office', 'code': '99214', 'units': 1, 'allowed_cents': None, 'benefits': terms}]})
    result['benefits'].update(terms, qmb_status='unknown')
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 0
    assert guidance['basis'] == 'claim_after_service'
    assert guidance['services'][0]['copay_cents'] == 1000
    summary = encounter_summary.build({**result, 'collection_guidance': guidance})
    assert summary['collect_today_cents'] == 0
    assert summary['integrity_error'] is None
    result['benefits']['service_date_matches'] = False
    assert collection_guidance.build(result)['amount_cents'] is None
