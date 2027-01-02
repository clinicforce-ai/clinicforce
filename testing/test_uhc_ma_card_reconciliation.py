import asyncio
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


@pytest.mark.parametrize('status, expected, missing_echo', [
    ('not_qmb', 1000, False), ('qmb', 0, False), ('unconfirmed', 0, False),
    ('not_qmb', 1000, "missing_limit"),
    ('not_qmb', 1000, True), ('qmb', 0, True), ('unconfirmed', 0, True),
])
def test_booked_ma_uses_retained_protection_and_reconciles_uhc_route(policy, monkeypatch, status, expected, missing_echo):
    from app.api.routers.commercial_flow import commercial_previsit_protection as protection
    from app.api.routers.commercial_flow.commercial_previsit_card_resolution import confirm_booked_ecw_policy

    inputs, source, card = policy
    source.update(appointment_id='booked', billing_provider={'npi': '1234567893'})
    day = inputs['service_date']
    payload = {'payerId': '87726', 'provider': {'npi': '1234567890'},
               'subscriber': {'memberId': '123456789', 'firstName': 'Pat', 'lastName': 'Example',
                              'dateOfBirth': '1950-01-01'},
               'plans': [{'name': 'LPPO-UNITEDHEALTHCARE GROUP MEDICARE ADVANTAGE (PP'}]}
    plan = api.commercial.plan_details(payload)
    comparison = identity.stedi_response_identity(payload, _coverage_snapshot(inputs, source))
    terms = {'active': True, 'copay_cents': 1000, 'copay_id': 'office-row', 'copay_period': 'DAY',
             'deductible_remaining_cents': 0, 'coinsurance_percent': '0', 'oop_remaining_cents': 200000,
             'reported_options': [{'id': 'office-row', 'kind': 'copay', 'amount_cents': 1000,
                                   'service_type_code': 'BY', 'payer_note': 'OFFICE VISIT SPECIALIST',
                                   'time_period': 'DAY', 'coverage_level': 'INDIVIDUAL',
                                   'network': 'IN_AND_OUT_OF_NETWORK'}]}
    benefits = {**terms, 'identity': comparison, 'plan_details': plan, 'service_date_matches': True,
                'network_status': 'in_network', 'network_source': 'clinic_library_contract'}
    result = {'id': 'case', 'appointment_id': 'booked', 'service_date': day, 'payer': 'United Healthcare',
              'payment_mode': 'insurance', 'eligibility_request_state': 'complete',
              'nmct_fixed_office_copay_advance_enabled': True, 'identity': comparison, 'benefits': benefits,
              'plan_details': {'stedi': plan}, 'appointment_context': {'place_of_service': '11'},
              'selected_ids': ['office'], 'card_check': {'status': 'conflict', 'conflicts': ['member_id']},
              'price_range': {'mode': 'services', 'copay_application': 'nmct_visit', 'lines': [
                  {'id': 'office', 'code': '99213', 'units': 1, 'benefits': terms, 'allowed_cents': 9633,
                   'nmct_copay_type': 'Specialist office visit', 'issues': []}]}}
    assert confirm_booked_ecw_policy(result, payload, inputs, source, 'KMQTZ')
    assert result['card_check']['status'] == 'payer_verified'
    monkeypatch.setattr(api.network_participation, 'is_nmct_practice', lambda _: True)
    monkeypatch.setattr(protection.stedi_financial, 'credentials', lambda _: 'test')
    monkeypatch.setattr(api.object_store, 'verified_json', lambda *_: payload)

    async def check(*args, retained_only):
        assert retained_only
        assert args[4:6] == (day, day)
        return {'status': status, 'reference': 'synthetic', 'service_date': day}

    monkeypatch.setattr(protection.prebooking_secondary, 'verify_medicare_protection', check)
    case = {'previsit': {'request_state': 'complete'}, 'previsit_raw_object_key': 'key',
            'previsit_raw_sha256': 'digest', 'previsit_context': {
                'result': result, 'inputs': inputs, 'source': source, 'payer_id': 'KMQTZ'}}
    if missing_echo:
        payload['id'] = 'ec_example'
        benefits.update(service_date_matches=None, coverage_evidence={'status': 'ACTIVE'})
        terms.update(service_date_matches=None)
        source['rendering_provider']['npi'] = payload['provider']['npi']
        request = {'payerId': 'KMQTZ', 'provider': payload['provider'], 'subscriber': payload['subscriber'],
                   'encounter': {'dates': {'service': {'start': day}},
                                 'services': [{'system': 'STC', 'value': '98'}]}}

        if missing_echo == 'missing_limit':
            benefits.update(oop_remaining_cents=None, service_coverage_confirmed=True)
            terms.update(oop_remaining_cents=None, service_coverage_confirmed=True,
                         network_status='in_network', deductible_applies=False)
            terms['reported_options'][0]['network'] = 'IN_NETWORK'
            result['codes'] = [{'id': 'office', 'code': '99213', 'units': 1}]
            result['price_range']['lines'][0]['issues'] = ['Confirm the remaining individual out-of-pocket maximum.']
        async def read_request(*args):
            return request

        monkeypatch.setattr(protection, 'retained_request', read_request)
        assert protection.dated_office_request(request, payload, source, 'KMQTZ', day)
        for change in ({'payerId': 'other'}, {'provider': {'npi': 'other'}},
                       {'subscriber': {**payload['subscriber'], 'memberId': 'other'}},
                       {'encounter': {**request['encounter'], 'dates': {'service': {'start': '2026-12-18'}}}}):
            assert not protection.dated_office_request({**request, **change}, payload, source, 'KMQTZ', day)
    asyncio.run(protection.restore(case, 'practice'))
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == expected
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == expected
    if status == 'not_qmb':
        assert result['billing_protection']['source'] == 'CMS HETS'
        assert not protection.bound_protection({**result, 'service_date': '2026-12-18'},
                                               result['billing_protection'], plan, 'KMQTZ')
        payment = {'payments': {'amount_cents': 300, 'reference': 'paid'}}
        assert collection_guidance.build(result, payment)['amount_cents'] == (700 if missing_echo == 'missing_limit' else 1000)
        if missing_echo == 'missing_limit':
            assert guidance['visit_copay_evidence']['scope'] == 'refundable_ma_office'
            for key, value in [('oop_remaining_cents', 0), ('service_date_matches', False),
                               ('qmb_status', 'protected'), ('oop_remaining_conflict_ids', ['conflict'])]:
                altered = deepcopy(result)
                altered['benefits'][key] = value
                assert not collection_guidance.build(altered)['amount_cents']
