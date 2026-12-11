"""Synthetic regressions for the result-first workflow; no live payer traffic."""
import asyncio
import hashlib
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from app.api.routers import commercial_estimator as api, staff
from app.api.routers.commercial_flow.commercial_previsit_catalog import build_catalog
from app.api.routers.commercial_flow.commercial_previsit_finish import _payer_plan_pricing_source, _stedi_display_policy
from app.api.routers.commercial_flow.commercial_previsit_pricing import _previsit_range
from app.api.routers.commercial_flow import commercial_previsit_saved_pricing as saved_pricing
from app.api.routers.commercial_flow.commercial_previsit_saved_identity import refresh_saved_stedi_identity
from app.insurance import collection_guidance, commercial, ecw_backend, identity, network_participation, visit_estimate

DAY = date.today().isoformat()


def policy():
    return {'coverage_id': 'policy-a', 'payer_id': 'payer-a', 'member_id': 'ABC123', 'active_coverages': 1,
            'patient_first': 'Alex', 'patient_last': 'Morgan', 'patient_birth_date': '2001-02-03',
            'subscriber_first': 'Sam', 'subscriber_last': 'Other', 'relationship': '19'}


def test_repeated_cash_schedule_rows_offer_one_choice_per_cpt(monkeypatch):
    monkeypatch.setattr(api.commercial_store, 'list_connections', lambda *_: [])
    monkeypatch.setattr(api.practice_prices, 'current', lambda *_: {'rows': [
        {'code': '99203', 'description': 'Office visit', 'price_kind': 'unit'},
        {'code': '99203', 'description': 'Office visit', 'price_kind': 'unit'},
    ]})
    _, _, _, available, _ = build_catalog(
        api, {}, {'practice_id': 'synthetic-clinic'},
        {'service_date': DAY, 'reason': 'consultation'}, {}, None, {}, '', None,
    )
    assert [row['code'] for row in available].count('99203') == 1


def test_skin_biopsy_catalog_offers_first_and_additional_site_codes(monkeypatch):
    monkeypatch.setattr(api.commercial_store, 'list_connections', lambda *_: [])
    monkeypatch.setattr(api.practice_prices, 'current', lambda *_: None)
    _, _, _, available, _ = build_catalog(
        api, {}, {'practice_id': 'synthetic-clinic'},
        {'service_date': DAY, 'reason': 'Skin Biopsy', 'visit_type': 'established'},
        {}, None, {}, '', None,
    )
    assert {row['code'] for row in available} >= {'11104', '11105'}
    assert next(row for row in available if row['code'] == '11105')['service_group'] == 'other'


def response(last='Morgan'):
    base = {'coverageLevelCode': 'IND', 'inPlanNetworkIndicatorCode': 'Y', 'serviceTypeCodes': ['30']}
    return {'subscriber': {'memberId': 'ABC123', 'firstName': 'Sam', 'lastName': 'Other'},
            'dependent': {'firstName': 'Alex', 'lastName': last, 'dateOfBirth': '2001-02-03', 'relationToSubscriber': 'CHILD'},
            'benefitsInformation': [{**base, 'code': '1', 'planCoverageDescription': 'Choice Medical'},
                {**base, 'code': 'C', 'timeQualifierCode': '29', 'benefitAmount': '0'},
                {**base, 'code': 'G', 'timeQualifierCode': '29', 'benefitAmount': '1000'},
                {**base, 'code': 'B', 'timeQualifierCode': '7', 'benefitAmount': '40',
                 'authOrCertIndicator': 'N', 'additionalInformation': [{'description': 'No referral required'}]}]}


def test_dependent_patient_is_compared_separately_from_policyholder():
    result = identity.compare(response(), policy())
    assert result['status'] == 'matched' and not result['policy_differences']
    assert not any('identity' in r for r in api._previsit_benefits(response(), policy(), DAY)['review_reasons'])
    raw = response('Mór-gan')
    raw['dependent']['dateOfBirth'] = '20010203'
    assert identity.compare(raw, policy())['status'] == 'matched'


def test_visit_estimate_uses_stedi_identity_when_ecw_member_and_subscriber_differ():
    recorded = {**policy(), 'member_id': 'ECW-OTHER', 'subscriber_first': 'Different',
                'subscriber_last': 'Person', 'patient_first': 'Another'}
    benefits = api._previsit_benefits(response(), recorded, DAY)
    assert benefits['identity']['reconciliation_rule'] == 'stedi_payer_response'
    assert identity.patient_benefits_bound(benefits['identity'])
    assert not any('identity' in reason.lower() or 'subscriber relationship' in reason.lower()
                   for reason in benefits['review_reasons'])
    incomplete = response()
    incomplete['subscriber'].pop('memberId')
    assert not identity.patient_benefits_bound(api._previsit_benefits(incomplete, recorded, DAY)['identity'])


def test_saved_identity_review_reuses_only_checksum_verified_stedi_response(monkeypatch):
    raw = json.dumps(response()).encode()
    monkeypatch.setattr(api.object_store, 'get_object_bytes', lambda key: raw)
    inputs = {'service_date': DAY, 'payer_id': 'payer-a', 'member_id': 'ECW-OTHER',
              'relationship': '19', 'subscriber': {'firstName': 'Different', 'lastName': 'Person'},
              'patient': {'patient_first_name': 'Another', 'patient_last_name': 'Morgan'}}
    case = {'previsit': {'request_state': 'complete'}, 'previsit_raw_object_key': 'synthetic-key',
            'previsit_raw_sha256': hashlib.sha256(raw).hexdigest(),
            'previsit_context': {'inputs': inputs, 'source': {'coverage_id': 'policy-a', 'active_coverages': 1}}}
    result = {'identity': {'status': 'review'}, 'benefits': {'active': True}}
    assert refresh_saved_stedi_identity(result, case)
    assert identity.patient_benefits_bound(result['identity'])
    assert result['insurance_details']['member_id'] == 'ABC123'
    assert result['insurance_details']['member_source'] == 'Stedi eligibility'
    rejected = {'identity': {'status': 'review'}, 'benefits': {'active': True}}
    assert not refresh_saved_stedi_identity(rejected,
        {**case, 'previsit_raw_sha256': '0' * 64})
    assert rejected['identity']['status'] == 'review'


def test_stedi_display_policy_replaces_ecw_member_group_and_subscriber():
    result = {'identity': identity.stedi_response_identity(response(), policy()),
              'insurance_details': {'member_id': 'ECW-OTHER', 'group_number': 'ECW-GROUP',
                                    'subscriber_last': 'ECW-OTHER'}}
    _stedi_display_policy(result, response(), {'group_number': 'PAYER-GROUP'})
    details = result['insurance_details']
    assert (details['member_id'], details['group_number'], details['subscriber_last']) == (
        'ABC123', 'PAYER-GROUP', 'Other')
    assert details['member_source'] == details['group_source'] == 'Stedi eligibility'


def test_uhc_choice_plus_self_registration_typo_uses_payer_identity():
    recorded = {'patient_id': 'patient-a', 'coverage_id': 'coverage-a', 'active_coverages': 1,
                'subscriber_patient_linked': True, 'relationship': '18', 'payer_id': '87726',
                'member_id': '12345678900', 'patient_birth_date': '1967-12-14',
                'subscriber_birth_date': '1967-12-14', 'patient_first': 'Scramento',
                'subscriber_first': 'Scramento', 'patient_last': 'Hernandez',
                'subscriber_last': 'Hernandez'}
    payer = {'payerId': '87726', 'subscriber': {'memberId': '12345678900',
             'dateOfBirth': '1967-12-14', 'name': {'person': {
                 'firstName': 'Sacramento', 'lastName': 'Hernandez-Gonzalez'}},
             'additionalInformation': {'group': {'number': 'GROUP1'}}},
             'plans': [{'benefits': {'statuses': [{'service': {'system': 'STC', 'value': '30'},
                 'status': 'ACTIVE_COVERAGE', 'planCoverageDescription': 'Choice Plus'}]}}]}
    matched = identity.compare(payer, recorded)
    assert matched['status'] == 'warning'
    assert matched['reconciliation_rule'] == 'payer_registration_variant'
    assert identity.patient_benefits_bound(matched)
    assert identity.payer_identity_verified(matched)
    for changed in ({'member_id': '12345678901'}, {'patient_birth_date': '1967-12-15'},
                    {'active_coverages': 2}, {'subscriber_patient_linked': False},
                    {'patient_last': 'Other'}, {'group_number': 'DIFFERENT'}):
        assert identity.compare(payer, {**recorded, **changed})['status'] == 'review'


def test_aetna_shortened_given_name_and_payer_dob_bind_one_self_policy():
    coverage = {'patient_id': 'synthetic-patient', 'coverage_id': 'synthetic-policy',
                'active_coverages': 1, 'subscriber_patient_linked': True,
                'relationship': '18', 'member_id': 'SYN123', 'group_number': 'SYN-GROUP',
                'patient_first': 'Taylor Morgan', 'patient_last': 'Rivera',
                'patient_birth_date': '1950-01-10', 'subscriber_first': 'Taylor Morgan',
                'subscriber_last': 'Rivera', 'subscriber_birth_date': '1950-01-10'}
    payer = {'payerId': '60054', 'subscriber': {'memberId': 'SYN123',
             'dateOfBirth': '1950-01-19', 'name': {'person': {
                 'firstName': 'TAYLOR', 'middleName': 'M', 'lastName': 'RIVERA'}},
             'dates': {'service': {'start': '2026-11-16'}},
             'additionalInformation': {'group': {'number': 'SYN-GROUP'}}},
             'plans': [{'benefits': {'statuses': [{'status': 'ACTIVE_COVERAGE',
                 'service': {'system': 'STC', 'value': '30'}}]}}]}
    matched = identity.compare(payer, coverage)
    assert matched['status'] == 'warning'
    assert matched['reconciliation_rule'] == 'aetna_payer_demographics'
    assert identity.patient_benefits_bound(matched)
    assert identity.payer_identity_verified(matched)
    assert {row['field'] for row in matched['differences']} == {'first_name', 'birth_date'}
    benefits = api._previsit_benefits(payer, coverage, '2026-11-17')
    assert benefits['identity']['status'] == 'matched'
    assert benefits['active'] is True and benefits['service_date_matches'] is False
    for changed in ({'member_id': 'OTHER'}, {'patient_last': 'Other'},
                    {'active_coverages': 2}, {'subscriber_patient_linked': False},
                    {'group_number': 'OTHER'}, {'other_active_coverage': True},
                    {'subscriber_first': 'Different'}):
        assert identity.compare(payer, {**coverage, **changed})['status'] == 'review'


def test_uhc_middle_initial_reconciles_one_self_policy_without_hiding_differences():
    coverage = {'patient_id': 'synthetic-patient', 'coverage_id': 'synthetic-policy',
                'active_coverages': 1, 'subscriber_patient_linked': True,
                'relationship': '18', 'payer_id': 'KMQTZ', 'member_id': 'SYN123456',
                'patient_first': 'Jordan Lee', 'patient_last': 'Rivera',
                'patient_birth_date': '1950-01-10', 'subscriber_first': 'Jordan Lee',
                'subscriber_last': 'Rivera', 'subscriber_birth_date': '1950-01-10'}
    payer = {'payerId': 'KMQTZ', 'subscriber': {'memberId': 'SYN123456',
             'dateOfBirth': '1950-01-10', 'name': {'person': {
                 'firstName': 'JORDAN', 'middleName': 'L', 'lastName': 'RIVERA'}},
             'additionalInformation': {'group': {'number': 'SYN-GROUP'}}},
             'plans': [{'name': 'LPPO-UNITEDHEALTHCARE GROUP MEDICARE ADVANTAGE (PPO)',
                        'benefits': {'statuses': [{'status': 'ACTIVE_COVERAGE',
                            'service': {'system': 'STC', 'value': '30'}}]}}]}
    matched = identity.compare(payer, coverage)
    assert matched['status'] == 'warning'
    assert matched['reconciliation_rule'] == 'uhc_middle_name_variant'
    assert {row['field'] for row in matched['differences']} == {'first_name'}
    assert {row['field'] for row in matched['policy_differences']} == {'subscriber_first'}
    assert identity.patient_benefits_bound(matched)
    assert identity.payer_identity_verified(matched)
    for changed in ({'member_id': 'OTHER'}, {'patient_birth_date': '1950-01-11'},
                    {'patient_last': 'Other'}, {'active_coverages': 2},
                    {'other_active_coverage': True},
                    {'group_number': 'OTHER'}, {'subscriber_first': 'Other'}):
        assert identity.compare(payer, {**coverage, **changed})['status'] == 'review'
    wrong_middle = deepcopy(payer)
    wrong_middle['subscriber']['name']['person']['middleName'] = 'Q'
    assert identity.compare(wrong_middle, coverage)['status'] == 'review'


def test_uhc_choice_plus_specialist_provider_role_copay_wins_over_generic_office_rows():
    scope = {'coverageLevel': 'INDIVIDUAL', 'network': {'indicator': 'IN_NETWORK'},
             'placesOfService': [{'code': '10'}]}
    office = {**scope, 'service': {'system': 'STC', 'value': '98'}}
    physician = {**scope, 'service': {'system': 'STC', 'value': 'BY'}}
    payer = {'payerId': '87726', 'subscriber': {'memberId': 'SYNTHETIC1'},
             'plans': [{'name': 'Choice Plus', 'benefits': {
                 'statuses': [{'service': {'system': 'STC', 'value': '30'},
                               'status': 'ACTIVE_COVERAGE'}],
                 'coPayment': [{**office, 'amount': 25}, {**office, 'amount': 0},
                               {**physician, 'amount': 25}, {**physician, 'amount': 0},
                               {**physician, 'amount': 50, 'messages': ['Provider Role OTHER']}],
                 'coInsurance': [{**physician, 'percent': 0}],
             }}]}
    specialist = commercial.normalize_stedi_271(payer, '98', True, office_visit=True,
        procedure_code='99213', office_service_types=['98', 'BQ', 'BY', '1'],
        place_of_service='10', provider_specialties=['Neurology'])
    assert specialist['copay_cents'] == 5000
    assert specialist['coinsurance_percent'] == '0'
    assert commercial.normalize_stedi_271(payer, '98', True, office_visit=True,
        procedure_code='99213', office_service_types=['98', 'BY', '1'],
        place_of_service='10', provider_specialties=['Family Medicine'])['copay_cents'] is None
    specialist.update(network_status='in_network', network_source='clinic_library_contract')
    matched = {'status': 'warning', 'match_version': 2, 'binding': 'synthetic-binding',
               'reconciliation_rule': 'payer_registration_variant'}
    line = {'id': 'office', 'code': '99213', 'units': 1, 'benefits': deepcopy(specialist),
            'conditions': ['Estimated using the returned policy; patient names differ between eCW and the payer.']}
    result = {'payer': 'United Healthcare', 'benefits': specialist, 'identity': matched,
              'plan_details': {'stedi': {'names': ['Choice Plus']}},
              'telehealth': {'place_of_service': '10', 'modality': 'audio_video'},
              'appointment_context': {'place_of_service': '10',
                                      'rendering_provider': {'roles': ['Neurology']}},
              'price_range': {'mode': 'services', 'complete': False, 'conditional': True,
                              'lines': [line], 'service_issues': []},
              'service_selection_status': 'preview', 'service_plan': {'recommended_ids': ['office']},
              'codes': [{'id': 'office', 'code': '99213'}]}
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 5000
    assert guidance['collection_rule']['mode'] == 'uhc_choice_plus_registration_copay'
    assert collection_guidance.build(result, {'payments': {'reference': 'synthetic receipt',
        'amount_cents': 1500}})['amount_cents'] == 3500
    wrong_role = deepcopy(result)
    wrong_role['appointment_context']['rendering_provider']['roles'] = ['Family Medicine']
    assert collection_guidance.build(wrong_role)['amount_cents'] is None
    wrong_network = deepcopy(result)
    wrong_network['benefits']['network_status'] = 'unknown'
    assert collection_guidance.build(wrong_network)['amount_cents'] is None


def test_saved_uhc_registration_response_rebinds_and_reprices_with_library_contract(monkeypatch):
    raw = json.dumps({'payerId': '87726', 'subscriber': {'memberId': 'SYNTHETIC1'}}).encode()
    case = {'previsit': {'request_state': 'complete'}, 'previsit_raw_object_key': 'synthetic-key',
            'previsit_raw_sha256': hashlib.sha256(raw).hexdigest(),
            'previsit_context': {'payer_id': '87726', 'inputs': {'service_date': '2026-11-14',
                'place_of_service': '10'}, 'source': {}}}
    result = {'payer': 'United Healthcare', 'identity': {'status': 'review'},
              'benefits': {'active': True}, 'price_range': {'lines': []}}
    fresh = {'active': True, 'service_date_matches': True,
             'identity': {'status': 'warning', 'match_version': 2, 'binding': 'synthetic',
                          'reconciliation_rule': 'payer_registration_variant'}}
    monkeypatch.setattr(saved_pricing._api.object_store, 'get_object_bytes', lambda _: raw)
    monkeypatch.setattr(saved_pricing._api, '_case_benefits', lambda *_: fresh)
    saved_pricing.refresh_saved_uhc_registration_benefits(result, case)
    assert result['identity']['reconciliation_rule'] == 'payer_registration_variant'
    assert result['benefits'] is fresh
    tampered = deepcopy(case)
    tampered['previsit_raw_sha256'] = '0' * 64
    blocked = {'payer': 'United Healthcare', 'identity': {'status': 'review'},
               'benefits': {'active': True}}
    saved_pricing.refresh_saved_uhc_registration_benefits(blocked, tampered)
    assert blocked['identity']['status'] == 'review'
    called = []
    monkeypatch.setattr(saved_pricing.payer_fees, 'schedule_for_result', lambda _: None)
    monkeypatch.setattr(saved_pricing, '_reprice_saved_new_network',
                        lambda *args: called.append(args))
    result['benefits'].update(network_status='in_network', network_source='clinic_library_contract')
    route = {'id': 'route-a', 'display_name': 'United Healthcare',
             'status': 'staff_guidance_enabled'}
    saved_pricing.refresh_saved_network_pricing(result, case, 'primary', route, ('unknown', None))
    assert called and called[0][-1] == route


@pytest.mark.parametrize(('basis', 'status'), [
    ('bcbstx_rate_fallback', 'RESOLVED'),
    ('clinic_contract', 'RATE_UNAVAILABLE'),
])
def test_saved_visit_reprices_after_a_fee_is_added(monkeypatch, basis, status):
    result = {'payer': 'Synthetic insurer',
              'identity': {'status': 'matched', 'match_version': 2, 'binding': 'synthetic'},
              'benefits': {'active': True, 'service_date_matches': True,
                           'network_status': 'in_network', 'network_source': 'clinic_library_contract'},
              'price_range': {'lines': [{'allowed_basis': basis,
                                         'rate_resolution': {'status': status}}]}}
    case = {'previsit_context': {'payer_id': 'synthetic-route',
                                 'inputs': {'service_date': '2026-12-03'},
                                 'source': {'payer_plan_bound': None}}}
    route = {'id': 'synthetic-route', 'display_name': 'Synthetic insurer'}
    calls = []
    monkeypatch.setattr(saved_pricing.payer_fees, 'schedule_for_result', lambda _: None)
    monkeypatch.setattr(saved_pricing.group_contract_support, 'eligibility_route', lambda *_: None)
    monkeypatch.setattr(saved_pricing, '_reprice_saved_new_network', lambda *args: calls.append(args))
    saved_pricing.refresh_saved_network_pricing(result, case, 'synthetic-clinic', route,
                                                ('in_network', 'clinic_library_contract'))
    assert calls and calls[0][-1] == route

    result['identity']['status'] = 'review'
    calls.clear()
    saved_pricing.refresh_saved_network_pricing(result, case, 'synthetic-clinic', route,
                                                ('in_network', 'clinic_library_contract'))
    assert not calls


@pytest.mark.parametrize(('payer_name', 'linked', 'expected'), [
    ('Blue Cross Blue Shield Tx', True, True),
    ('Blue Cross and Blue Shield of Texas', True, True),
    ('BCBS of Texas', True, True),
    ('Aetna', True, False),
    ('Blue Cross and Blue Shield of Texas', False, False),
])
def test_bcbstx_epo_rule_uses_current_library_contract_when_provider_rate_record_is_missing(
        monkeypatch, payer_name, linked, expected):
    from app.api.routers.commercial_flow import commercial_previsit_pricing as pricing
    from app.api.routers.commercial_flow import commercial_previsit_rate_fallback as fallback
    from fastapi import HTTPException

    captured = []
    monkeypatch.setattr(pricing._api.network_participation, 'nmct_library_contract',
        lambda *_: {'id': 'synthetic-contract'} if linked else None)
    monkeypatch.setattr(pricing._api.staff_store, 'list_library', lambda *_: [])
    monkeypatch.setattr(pricing._api, '_previsit_practice_path',
        lambda *_: (_ for _ in ()).throw(HTTPException(409,
            'This practice has no single verified provider-network record for this eCW provider and location.')))
    monkeypatch.setattr(fallback, 'apply_missing_commercial_rates', lambda *args: args[3])
    monkeypatch.setattr(fallback, 'annotate_missing_rate_prompts', lambda *_: None)
    monkeypatch.setattr(pricing._api.visit_estimate, 'price_lines',
        lambda codes, rates, benefits, rules, **kwargs: captured.append(rules) or
            {'mode': 'services', 'complete': False, 'lines': []})
    pricing._previsit_range('primary', {'service_date': '2026-12-03', 'place_of_service': '11'},
        {'payer_plan_bound': True}, 'synthetic-route',
        [{'id': 'office', 'code': '99203', 'units': 1}],
        {'network_status': 'in_network', 'network_source': 'clinic_library_contract'},
        network_evidence={'decision': 'confirmed_participating',
                          'document_id': 'synthetic-contract'},
        payer_name=payer_name)
    assert bool(captured[0].get('bcbstx_epo_office')) is expected


def test_saved_pelvis_mri_with_old_office_scope_reprices_from_protected_response(monkeypatch):
    result = {'payer': 'Blue Cross Blue Shield Tx',
              'benefits': {'network_status': 'in_network', 'network_source': 'clinic_product_roster'},
              'price_range': {'lines': [{'code': '72195', 'allowed_cents': None,
                                         'benefits': {'resolved_service_type': '98',
                                                      'coinsurance_percent': '20.0'}}]}}
    case = {'previsit_context': {'payer_id': 'QDTRP', 'source': {'payer_plan_bound': None}}}
    route = {'id': 'bcbs', 'display_name': 'Blue Cross Blue Shield Tx'}
    calls = []
    monkeypatch.setattr(saved_pricing.payer_fees, 'schedule_for_result', lambda _: None)
    monkeypatch.setattr(saved_pricing.group_contract_support, 'eligibility_route', lambda *_: None)
    monkeypatch.setattr(saved_pricing, '_reprice_saved_new_network', lambda *args: calls.append(args))
    saved_pricing.refresh_saved_network_pricing(result, case, 'synthetic-clinic', route,
                                                ('in_network', 'clinic_product_roster'))
    assert calls and calls[0][-1] == route


def test_saved_uhc_office_middle_name_rebinds_from_protected_response_and_reprices(monkeypatch):
    raw = json.dumps({'payerId': 'KMQTZ', 'subscriber': {'memberId': 'SYN123456'}}).encode()
    case = {'previsit': {'request_state': 'complete'}, 'previsit_raw_object_key': 'synthetic-key',
            'previsit_raw_sha256': hashlib.sha256(raw).hexdigest(),
            'previsit_context': {'payer_id': 'KMQTZ', 'inputs': {'service_date': '2026-11-19',
                'place_of_service': '11'}, 'source': {}}}
    result = {'payer': 'United Healthcare', 'identity': {'status': 'review'},
              'benefits': {'active': True, 'network_status': 'in_network',
                           'network_source': 'clinic_library_contract'},
              'price_range': {'lines': []}}
    fresh = {'active': True, 'service_date_matches': True,
             'network_status': 'in_network', 'network_source': 'clinic_library_contract',
             'identity': {'status': 'warning', 'match_version': 2, 'binding': 'synthetic',
                          'reconciliation_rule': 'uhc_middle_name_variant'}}
    monkeypatch.setattr(saved_pricing._api.object_store, 'get_object_bytes', lambda _: raw)
    monkeypatch.setattr(saved_pricing._api, '_case_benefits', lambda *_: fresh)
    assert saved_pricing.refresh_saved_uhc_registration_benefits(result, case) is True
    assert result['identity']['reconciliation_rule'] == 'uhc_middle_name_variant'
    called = []
    monkeypatch.setattr(saved_pricing.payer_fees, 'schedule_for_result', lambda _: None)
    monkeypatch.setattr(saved_pricing, '_reprice_saved_new_network',
                        lambda *args: called.append(args))
    route = {'id': 'synthetic-route', 'display_name': 'United Healthcare'}
    saved_pricing.refresh_saved_network_pricing(result, case, 'synthetic-clinic', route,
        ('in_network', 'clinic_library_contract'), identity_refreshed=True)
    assert called and called[0][-1] == route
    tampered = deepcopy(case)
    tampered['previsit_raw_sha256'] = '0' * 64
    blocked = {'payer': 'United Healthcare', 'identity': {'status': 'review'},
               'benefits': {'active': True}}
    assert saved_pricing.refresh_saved_uhc_registration_benefits(blocked, tampered) is False
    assert blocked['identity']['status'] == 'review'


def test_payer_matched_dependent_does_not_trigger_repeat_policy_recovery():
    recorded = {**policy(), 'subscriber_first': 'Alex', 'subscriber_last': 'Morgan', 'relationship': '18'}
    matched = identity.compare(response(), recorded)
    assert matched['reconciliation_rule'] == 'payer_matched_patient'
    assert matched['policy_differences']
    assert not identity.unresolved_policy_difference(matched)

    different_patient = response()
    different_patient['dependent']['dateOfBirth'] = '2001-02-04'
    assert identity.unresolved_policy_difference(identity.compare(different_patient, recorded))


def test_payer_matched_life_partner_dependent_binds_stale_self_registration():
    recorded = {**policy(), 'subscriber_first': 'Alex', 'subscriber_last': 'Morgan',
                'relationship': '18', 'group_number': 'GROUP-A'}
    payer = response()
    payer['dependent']['relationToSubscriber'] = 'LIFE_PARTNER'
    payer['plans'] = [{'groupNumber': 'GROUP-A'}]
    comparison = identity.compare(payer, recorded)
    assert comparison['status'] == 'warning'
    assert comparison['reconciliation_rule'] == 'payer_matched_patient'
    assert identity.patient_benefits_bound(comparison)
    assert not identity.unresolved_policy_difference(comparison)

    payer['dependent']['dateOfBirth'] = '2001-02-04'
    assert identity.compare(payer, recorded)['status'] == 'review'


def test_named_specialist_exceptions_do_not_override_neurology_office_copay():
    scope = {'coverageLevel': 'INDIVIDUAL', 'network': {'indicator': 'IN_NETWORK'},
             'service': {'value': '98', 'system': 'STC'}}
    medical = {**scope, 'service': {'value': '30', 'system': 'STC'}}
    payer = {'payerId': '84980', 'subscriber': {'memberId': 'ABC123'},
             'dependent': {'relationToSubscriber': 'LIFE_PARTNER'},
             'plans': [{'name': 'Synthetic medical EPO', 'benefits': {
                 'statuses': [{'status': 'ACTIVE_COVERAGE', 'coverageLevel': 'FAMILY',
                               'service': {'value': '30', 'system': 'STC'}}],
                 'coPayment': [
                     {**scope, 'amount': 70, 'timePeriod': 'CONTRACT',
                      'messages': ['SPECIALIST APPLY ONLY 1 COPAYMENT, PER DATE OF SERVICE, PER PROVIDER']},
                     {**scope, 'amount': 25, 'timePeriod': 'CONTRACT',
                      'messages': ['SPECIALIST NURSE PRACTITIONERS APPLY ONLY 1 COPAYMENT, PER DATE OF SERVICE, PER PROVIDER']},
                     {**scope, 'amount': 25, 'timePeriod': 'CONTRACT',
                      'messages': ['SPECIALIST OB/GYN APPLY ONLY 1 COPAYMENT, PER DATE OF SERVICE, PER PROVIDER']},
                     {**scope, 'amount': 50, 'timePeriod': 'CONTRACT',
                      'messages': ['SPECIALIST DERMATOLOGIST APPLY ONLY 1 COPAYMENT, PER DATE OF SERVICE, PER PROVIDER']},
                     {**scope, 'amount': 0, 'messages': ['SPECIALIST ONDUO DIABETES PROGRAM']},
                     {**scope, 'amount': 0, 'messages': ['SPECIALIST WELL360 MOTION PROGRAM']},
                     {**scope, 'amount': 50, 'timePeriod': 'CONTRACT',
                      'messages': ['SPECIALIST TELEMEDICINE VENDOR APPLY ONLY 1 COPAYMENT, PER DATE OF SERVICE, PER PROVIDER']}],
                 'coInsurance': [{**scope, 'percent': 0, 'messages': ['SPECIALIST']}],
                 'deductible': [{**scope, 'amount': 0, 'messages': ['SPECIALIST']}],
                 'limitations': [
                     {**medical, 'network': {'indicator': 'IN_AND_OUT_OF_NETWORK'},
                      'messages': ['LIMITS DO NOT APPLY FOR MH/SA DIAGNOSIS FOR SERVICES BILLED WITH A PRIMARY DIAGNOSIS OF MH/SA']},
                     {**scope, 'messages': ['SPECIALIST TELEMEDICINE VENDOR AMWELL']},
                     {**scope, 'messages': ['SPECIALIST SERVICES FOR ONDUO PROGRAMS VIRTUAL VISITS AND DISEASE MANAGEMENT']}],
                 'outOfPocket': [
                     {**medical, 'amount': 6250, 'timePeriod': 'CALENDAR_YEAR', 'messages': ['AGGREGATE']},
                     {**medical, 'amount': 6250, 'timePeriod': 'CALENDAR_YEAR', 'messages': ['TOTAL MAXIMUM AGGREGATE']},
                     {**medical, 'amount': 4484.61, 'timePeriod': 'REMAINING', 'messages': ['AGGREGATE']},
                     {**medical, 'amount': 4484.61, 'timePeriod': 'REMAINING', 'messages': ['TOTAL MAXIMUM AGGREGATE']}],
             }}]}
    terms = commercial.normalize_stedi_271(payer, '98', True, office_visit=True,
        procedure_code='99203', office_service_types=['98', 'BQ', 'BY', '1'],
        place_of_service='11', provider_specialties=['Neurology'])
    assert terms['active'] is True
    assert terms['copay_cents'] == 7000
    assert terms['copay_period'] == 'CONTRACT'
    assert terms['coinsurance_percent'] == '0'
    assert terms['deductible_applies'] is False
    assert terms['oop_remaining_cents'] == 448461
    assert not any('benefit limits' in reason for reason in terms['review_reasons'])

    dermatologist = commercial.normalize_stedi_271(payer, '98', True, office_visit=True,
        procedure_code='99203', office_service_types=['98', 'BQ', 'BY', '1'],
        place_of_service='11', provider_specialties=['Dermatology'])
    assert dermatologist['copay_cents'] == 5000
    unknown_role = commercial.normalize_stedi_271(payer, '98', True, office_visit=True,
        procedure_code='99203', office_service_types=['98', 'BQ', 'BY', '1'],
        place_of_service='11')
    assert unknown_role['copay_cents'] is None

    terms.update(network_status='in_network', network_source='clinic_library_contract')
    price = visit_estimate.price_lines([{'id': 'office', 'code': '99203', 'units': 1}],
        [{'code': '99203', 'allowed_cents': 10117}], terms,
        {'cost_share': 'payer_returned', 'place_of_service': '11',
         'provider_office_role': 'specialist', 'provider_specialties': ['Neurology'],
         'office_service_types': ['98', 'BQ', 'BY', '1']}, payload=payer, service_date='2026-11-12')
    result = {'payer': 'BCBSTX', 'benefits': terms,
              'identity': {'status': 'matched', 'match_version': 2, 'binding': 'synthetic'},
              'price_range': price,
              'collection_policy': {'mode': 'collect_verified_copay', 'approved_by': 'synthetic-admin',
                                    'approved_at': '2026-11-12', 'reference': 'synthetic policy'}}
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 7000
    assert guidance['basis'] == 'office_copay'

    bluecard = {**result, 'benefits': {**terms, 'network_source': 'clinic_group_agreement'},
                'collection_policy': {},
                'network_evidence': {'product_network_source': 'signed_bluecard_agreement',
                                     'home_plan': 'Highmark Pennsylvania'},
                'plan_details': {'stedi': {'names': ['BCBS EPO, NATIONAL MED/SURG']}},
                'appointment_context': {'place_of_service': '11',
                                        'rendering_provider': {'roles': ['Neurology']}}}
    current = collection_guidance.build(bluecard)
    assert current['amount_cents'] == 7000
    assert current['collection_rule']['mode'] == 'bluecard_epo_neurology_office_copay'
    assert collection_guidance.build(bluecard, {'payments': {
        'reference': 'synthetic receipt', 'amount_cents': 2500}})['amount_cents'] == 4500

    wrong_role = deepcopy(bluecard)
    wrong_role['appointment_context']['rendering_provider']['roles'] = ['Dermatology']
    assert collection_guidance.build(wrong_role)['amount_cents'] is None
    wrong_network = deepcopy(bluecard)
    wrong_network['network_evidence']['product_network_source'] = None
    assert collection_guidance.build(wrong_network)['amount_cents'] is None


def test_identical_specialist_and_generic_office_oop_rows_share_one_balance():
    office = {'service': {'system': 'STC', 'value': '98'},
              'network': {'indicator': 'IN_NETWORK'}, 'coverageLevel': 'INDIVIDUAL',
              'timePeriod': 'REMAINING', 'amount': '3370.64'}
    payer = {'payerId': 'synthetic', 'subscriber': {'memberId': 'synthetic'},
             'plans': [{'benefits': {'statuses': [{
                 'service': {'system': 'STC', 'value': '30'}, 'status': 'ACTIVE_COVERAGE'}],
                 'outOfPocket': [office, {**office, 'messages': ['PHY VISIT - SPECIALIST']}]}}]}
    terms = commercial.normalize_stedi_271(payer, '98', True, office_visit=True,
        procedure_code='99213', place_of_service='10', provider_specialties=['Neurology'])
    assert terms['oop_remaining_cents'] == 337064
    assert not terms['oop_remaining_conflict_ids']
    payer['plans'][0]['benefits']['outOfPocket'][1]['amount'] = '3300'
    conflicting = commercial.normalize_stedi_271(payer, '98', True, office_visit=True,
        procedure_code='99213', place_of_service='10', provider_specialties=['Neurology'])
    assert conflicting['oop_remaining_cents'] is None
    assert len(conflicting['oop_remaining_conflict_ids']) == 2


def test_dependent_with_one_letter_surname_error_and_stale_subscriber_still_binds():
    recorded = {**policy(), 'subscriber_first': 'Alex', 'subscriber_last': 'Morgan', 'relationship': '18',
                'group_number': 'GROUP-A'}
    payer = response('Morgaan')
    payer['subscriber']['groupNumber'] = 'GROUP-A'
    matched = identity.compare(payer, recorded)
    assert matched['status'] == 'warning'
    assert matched['reconciliation_rule'] == 'payer_matched_patient'
    assert identity.patient_benefits_bound(matched)
    assert not identity.unresolved_policy_difference(matched)
    assert matched['differences'][0]['field'] == 'last_name'

    another_person = response('Different')
    assert identity.compare(another_person, recorded)['status'] == 'review'


def test_payer_reported_specialist_copay_survives_the_same_identity_correction():
    scope = {'coverageLevel': 'INDIVIDUAL', 'network': {'indicator': 'IN_NETWORK'},
             'service': {'value': '98', 'system': 'STC'}}
    payer = {'payerId': '84980',
             'subscriber': {'name': {'person': {'firstName': 'Sam', 'lastName': 'Other'}},
                            'memberId': 'ABC123', 'groupNumber': 'GROUP-A'},
             'dependent': {'name': {'person': {'firstName': 'Alex', 'lastName': 'Morgaan'}},
                           'dateOfBirth': '2001-02-03', 'relationToSubscriber': 'SPOUSE'},
             'plans': [{'name': 'Example PPO', 'benefits': {
                 'statuses': [{'status': 'ACTIVE_COVERAGE', 'coverageLevel': 'FAMILY',
                               'service': {'value': '30', 'system': 'STC'}}],
                 'coPayment': [{**scope, 'amount': 60, 'timePeriod': 'VISIT',
                                'messages': ['SPECIALIST']}],
                 'deductible': [{**scope, 'amount': 0, 'messages': ['SPECIALIST']}],
                 'outOfPocket': [{**scope, 'amount': 4434.28, 'timePeriod': 'REMAINING'}],
             }}]}
    recorded = {**policy(), 'subscriber_first': 'Alex', 'subscriber_last': 'Morgan',
                'relationship': '18', 'group_number': 'GROUP-A'}
    benefits = api._previsit_benefits(payer, recorded, '2026-11-03')
    assert benefits['identity']['status'] == 'matched'
    assert benefits['active'] is True and benefits['copay_cents'] == 6000
    assert benefits['deductible_applies'] is False
    benefits.update(network_status='in_network', network_source='clinic_library_contract')
    price = visit_estimate.price_lines([{'id': 'office', 'code': '99204', 'units': 1}],
        [{'code': '99204', 'allowed_cents': 15160}], benefits,
        {'cost_share': 'payer_returned', 'place_of_service': '11',
         'provider_office_role': 'specialist'}, payload=payer, service_date='2026-11-03')
    result = {'payer': 'BCBSTX', 'benefits': benefits, 'identity': benefits['identity'],
              'price_range': price, 'collection_policy': {
                  'mode': 'collect_verified_copay', 'approved_by': 'synthetic-admin',
                  'approved_at': '2026-11-03', 'reference': 'synthetic policy'}}
    assert price['patient_min_cents'] == 6000
    assert collection_guidance.build(result)['amount_cents'] == 6000


def test_missing_payer_member_or_patient_anchors_cannot_bind_benefits():
    raw = response()
    raw['subscriber'].pop('memberId')
    check = identity.compare(raw, policy())
    assert check['status'] == 'review' and check['missing_fields'] == ['member_id']
    raw = response()
    raw['dependent'].pop('firstName')
    raw['dependent'].pop('dateOfBirth')
    check = identity.compare(raw, policy())
    assert check['status'] == 'review' and check['missing_fields'] == ['patient_demographics']
    raw = response()
    raw['dependent'].pop('relationToSubscriber')
    check = identity.compare(raw, policy())
    assert check['status'] == 'review' and check['missing_fields'] == ['relationship']


def test_validated_ecw_saved_benefits_bind_by_patient_and_coverage_reference():
    from test_ecw_benefits import saved_response
    raw = {'_ecw_response': saved_response()}
    coverage = {'patient_id': 'p', 'coverage_id': 'coverage-1'}
    assert identity.compare(raw, coverage)['status'] == 'matched'
    assert identity.compare(raw, {**coverage, 'patient_id': 'other'})['status'] == 'review'
    assert identity.compare(raw, {**coverage, 'coverage_id': 'other'})['status'] == 'review'


def test_name_resolution_is_bound_to_patient_policy_and_payer_not_visit():
    raw = response('Former')
    current = identity.compare(raw, policy())
    assert current['status'] == 'warning' and current['can_confirm']
    evidence = {'binding': current['binding'], 'reference': 'Payer call 123', 'actor_id': 'reviewer', 'verified_at': DAY}
    assert identity.compare(raw, {**policy(), 'appointment_id': 'next'}, evidence)['status'] == 'reconciled'
    assert identity.compare(raw, {**policy(), 'patient_first': ' ALEX '}, evidence)['status'] == 'reconciled'
    for key, value in [('member_id', 'DIFFERENT'), ('patient_birth_date', '2002-02-03'), ('payer_id', 'other')]:
        changed = identity.compare(raw, {**policy(), key: value}, evidence)
        assert changed['status'] != 'reconciled'
    assert not identity.compare(raw, {**policy(), 'member_id': ''})['can_confirm']
    public = staff.public({'patient': {'id': 'p', 'insurance_identities': {'private': evidence}}})
    assert public['patient'] == {'id': 'p'}


def test_true_duplicates_resolve_but_hidden_restrictions_remain_distinct():
    raw = response()
    raw['benefitsInformation'].append(deepcopy(raw['benefitsInformation'][-1]))
    benefits = commercial.normalize_stedi_271(raw, '98', True, procedure_code='99204', service_date=DAY)
    assert benefits['copay_cents'] == 4000 and len(benefits['selected_benefit_ids']) == 2
    raw['benefitsInformation'][-1]['placeOfService'] = '22'
    assert commercial.normalize_stedi_271(raw, '98', True)['copay_cents'] is None


def test_subscriber_employee_and_spouse_office_terms_are_selected_without_reclassifying_accumulators():
    raw = {'payerId': '60054', 'subscriber': {'memberId': 'SYN123',
           'dates': {'service': {'start': '2026-11-09'}}}, 'plans': [{'name': 'Synthetic POS medical',
           'benefits': {
               'statuses': [{'status': 'ACTIVE_COVERAGE', 'coverageLevel': 'EMPLOYEE_AND_SPOUSE',
                             'service': {'system': 'STC', 'value': '30'}}],
               'coPayment': [{'amount': '60', 'coverageLevel': 'EMPLOYEE_AND_SPOUSE',
                              'network': {'indicator': 'IN_NETWORK'},
                              'service': {'system': 'STC', 'value': '98'},
                              'messages': ['Specialist Visit or Evaluation,COPAY INCLUDED IN OOP']}],
               'coInsurance': [{'percent': '0', 'coverageLevel': 'EMPLOYEE_AND_SPOUSE',
                                'network': {'indicator': 'IN_NETWORK'},
                                'service': {'system': 'STC', 'value': '98'},
                                'messages': ['Specialist Visit or Evaluation']}],
               'limitations': [{'coverageLevel': 'EMPLOYEE_AND_SPOUSE',
                                'network': {'indicator': 'IN_NETWORK'},
                                'service': {'system': 'STC', 'value': '98'},
                                'messages': ['Specialist Visit or Evaluation/Plan Ded Waived']}],
               'deductible': [{'amount': '0', 'coverageLevel': 'INDIVIDUAL',
                               'network': {'indicator': 'IN_NETWORK'},
                               'timePeriod': 'REMAINING',
                               'service': {'system': 'STC', 'value': '30'}}],
           }}]}
    terms = commercial.normalize_stedi_271(raw, '98', True, office_visit=True,
                                            procedure_code='99203', service_date='2026-11-10')
    assert terms['active'] is True
    assert terms['service_date_matches'] is False
    assert terms['copay_cents'] == 6000
    assert terms['coinsurance_percent'] == '0'
    assert terms['deductible_applies'] is False
    assert terms['copay_id'] == 'plans[0].benefits.coPayment[0]'

    raw['dependent'] = {'relationToSubscriber': 'CHILD'}
    child = commercial.normalize_stedi_271(raw, '98', True, office_visit=True,
                                            procedure_code='99203', service_date='2026-11-10')
    assert child['copay_cents'] is None


def test_payer_policy_referral_sentence_is_a_required_signal():
    raw = response()
    raw['benefitsInformation'][-1]['additionalInformation'] = []
    raw['benefitsInformation'].append({'code': 'D', 'serviceTypeCodes': ['98'],
        'coverageLevelCode': 'IND',
        'messages': ['This policy requires that services be referred by a primary care physician.']})
    terms = commercial.normalize_stedi_271(raw, '98', True, procedure_code='99203', service_date=DAY)
    assert terms['referral_signal'] == 'required'


def test_office_service_hierarchy_respects_notes_and_dates():
    raw = response()
    base = raw['benefitsInformation'].pop()
    raw['benefitsInformation'] += [
        {**base, 'serviceTypeCodes': ['98']},
        {**base, 'serviceTypeCodes': ['BY'], 'benefitAmount': '80', 'messages': [{'message': 'INJECTIONS'}]},
        {**base, 'serviceTypeCodes': ['5'], 'benefitAmount': '25'},
        {**base, 'serviceTypeCodes': ['BY'], 'benefitAmount': '50', 'benefitsDateInformation': {'planEnd': '20000101'}},
    ]
    benefits = commercial.normalize_stedi_271(raw, '98', True, procedure_code='99204', service_date=DAY)
    assert benefits['copay_cents'] == 4000 and benefits['resolved_service_type'] == '98'
    raw['benefitsInformation'].append({**base, 'serviceTypeCodes': ['BQ'], 'benefitAmount': '30'})
    neuro = commercial.normalize_stedi_271(raw, '98', True, procedure_code='99204', service_date=DAY, office_service_types=['BQ', 'BY', '98'])
    assert neuro['copay_cents'] == 3000 and neuro['resolved_service_type'] == 'BQ'
    assert len(neuro['reported_options']) == 7  # Full payer evidence remains available.


def test_daily_copay_is_allocated_once_and_zero_percent_is_not_an_extra_charge():
    raw = response()
    raw['benefitsInformation'].append({**raw['benefitsInformation'][-1], 'code': 'A', 'benefitPercent': '0'})
    codes = [{'id': 'office', 'code': '99204', 'units': 1}, {'id': 'test', 'code': '93000', 'units': 1}]
    rates = [{'code': row['code'], 'allowed_cents': 15000} for row in codes]
    benefits = commercial.normalize_stedi_271(raw, '98', True)
    result = visit_estimate.price_lines(codes, rates, benefits, {'cost_share': 'payer_returned', 'service_type_by_code': {'93000': '98'}}, payload=raw, service_date=DAY)
    assert result['complete'] and result['patient_max_cents'] == 4000
    assert [row['calculation']['copay_cents'] for row in result['lines']] == [4000, 0]


def test_zero_oop_gives_conditional_result_without_clearing_identity_or_collecting():
    raw = response('Former')
    raw['benefitsInformation'][2]['benefitAmount'] = '0'
    benefits = api._previsit_benefits(raw, policy(), DAY)
    price = visit_estimate.price_lines([{'id': 'office', 'code': '99204', 'units': 1}], [], benefits, {}, payload=raw, service_date=DAY)
    assert visit_estimate.planning_estimate(price, benefits, benefits['identity']) is None
    confirmed = {**benefits, 'network_status': 'in_network'}  # Synthetic provider participation.
    planning = visit_estimate.planning_estimate(price, confirmed, benefits['identity'])
    assert planning['amount_cents'] == 0 and not planning['collectable']
    assert len(planning['assumptions']) == 1
    assert visit_estimate.arrival_collection(price, benefits, {})['amount_cents'] is None
    for changes in [{'active': False}, {'network_status': 'out_of_network'}, {'has_secondary': True}, {'service_date_matches': False}, {'review_reasons': ['Verify payer dates']}]:
        assert visit_estimate.planning_estimate(price, {**confirmed, **changes}, benefits['identity']) is None
    assert visit_estimate.planning_estimate(price, confirmed, {'status': 'review', 'can_confirm': False}) is None
    price['lines'][0]['benefits']['requirements']['authorization']['status'] = 'denied'
    assert visit_estimate.planning_estimate(price, confirmed, benefits['identity']) is None


def test_ecw_context_preserves_comments_and_financial_fields_without_coding_them():
    comment = 'Patient wrote: headaches; please explain treatment.\nDo not change my words.'
    visit = {'resourceType': 'Encounter', 'id': 'v', 'comment': comment,
             'extension': [{'url': 'https://ehr.test/General_Notes', 'valueString': 'Payment preference: insurance'},
                           {'url': 'https://ehr.test/visit-copay', 'valueMoney': {'value': 250, 'currency': 'USD'}}],
             'text': {'div': '<div><p>Visit context</p><script>hidden()</script></div>'}}
    fields = ecw_backend.appointment_fields(visit)
    assert fields[0]['text'] == comment
    assert any(row['text'] == '250 USD' for row in fields)
    assert fields[-1]['text'] == 'Visit context'
    assert not ecw_backend._visit_context(visit, [], [], [])


def test_general_notes_fill_only_missing_policy_fields_from_labeled_header():
    header = 'Patient payment preference : Example Health - Texas, Subscriber No. : ( ABC123 )'
    fields = [{'label': 'General Notes', 'text': header + '\nPatient entered comments on healow : symptoms and preferences', 'source': 'Encounter/v/GeneralNotes'}]
    fallback = ecw_backend.appointment_insurance_fallback
    assert fallback(fields, None, None, 1) == {'payer': 'Example Health - Texas', 'member_id': 'ABC123', 'source': 'Encounter/v/GeneralNotes'}
    assert fallback(fields, 'ABC123', None, 1)['payer'] == 'Example Health - Texas'
    assert fallback(fields, None, 'Example Health - Texas', 1)['member_id'] == 'ABC123'
    assert fallback(fields, 'ABC123', 'Example Health - Texas', 1) == {}
    assert fallback(fields, 'OTHER', None, 1) == {}
    assert fallback(fields, None, 'Different Health', 1) == {}
    assert fallback(fields, None, None, 0) == fallback(fields, None, None, 1)
    assert fallback(fields, None, None, 2) == {}
    assert len(ecw_backend.appointment_insurance_candidates(fields)) == 1
    assert len(ecw_backend.appointment_insurance_candidates([
        *fields, {**fields[0], 'text': header.replace('ABC123', 'OTHER')}])) == 2
    assert fallback([*fields, {**fields[0], 'text': header.replace('ABC123', 'OTHER')}], None, None, 1) == {}
    assert fallback([{**fields[0], 'text': 'Patient entered comments on healow : ' + header}], None, None, 1) == {}
    assert fallback([{**fields[0], 'label': 'Patient comments'}], None, None, 1) == {}


def test_product_mapping_is_scoped_to_current_network_evidence_dates_and_plan(monkeypatch):
    payer = {'id': 'payer-a', 'category': 'commercial_medical', 'status': 'staff_guidance_enabled'}
    network = {'id': 'network', 'payer_connection_id': 'payer-a', 'status': 'verified', 'network_name': 'Choice PPO', 'billing_npi': '1',
               'rendering_npi': '2', 'location_id': 'office', 'place_of_service': '11', 'plan_matcher': 'CI',
               'effective_from': '2020-01-01', 'evidence_reference': 'contract-v1'}
    mapping = {'products': ['Choice Medical'], 'reference': 'Contract p2', 'actor_id': 'admin',
               'valid_from': DAY, 'valid_to': DAY, 'network_id': 'network', 'network_reference': 'contract-v1',
               'plan_scope': {'group_number': 'group-a', 'plan_number': None}}
    profile = {'payer_connection_id': 'payer-a', 'provider_network_id': 'network', 'status': 'staff_guidance_enabled',
               'plan_matcher': 'CI', 'rules': {'product_mappings': [mapping],
                   'plan_product_names': ['Choice Medical'],
                   'library_source': {'document_id': 'synthetic-contract', 'reference': 'contract-v1'}}}
    monkeypatch.setattr(api.commercial_store, 'connection', lambda *a: payer)
    monkeypatch.setattr(api.commercial_store, 'list_networks', lambda *a: [network])
    monkeypatch.setattr(api.commercial_store, 'list_profiles', lambda *a: [profile])
    inputs = {'payer_id': 'payer-a', 'service_date': DAY, 'rendering_provider': {'npi': '2'}, 'place_of_service': '11'}
    source = {'billing_provider': {'npi': '1'}, 'location_id': 'office', 'plan': 'CI',
              'payer_plan_names': ['Choice Medical'], 'payer_plan_scope': mapping['plan_scope']}
    assert api._practice_path('clinic', inputs, source)[2] == profile
    payer_network = {**source, 'payer_plan_names': ['Preferred Provider Option Plus Medical'],
                     'payer_network_names': ['Choice PPO']}
    assert api._practice_path('clinic', inputs, payer_network)[2] == profile
    for changes in [{'payer_network_names': ['Other PPO']},
                    {'payer_plan_names': ['A different named PPO']}]:
        with pytest.raises(HTTPException): api._practice_path('clinic', inputs, {**payer_network, **changes})
    for changes in [{'payer_plan_scope': {'group_number': 'another'}}, {'payer_plan_names': ['Other Medical']}]:
        with pytest.raises(HTTPException): api._practice_path('clinic', inputs, {**source, **changes})
    network['evidence_reference'] = 'contract-v2'
    with pytest.raises(HTTPException): api._practice_path('clinic', inputs, source)


def test_regional_ppo_cannot_inherit_a_general_uhc_contract_through_product_mapping(monkeypatch):
    product = 'UHC Complete Regional PPO Medicare Advantage'
    payer = {'id': 'uhc', 'category': 'commercial_medical', 'status': 'staff_guidance_enabled'}
    general = {'id': 'general', 'payer_connection_id': 'uhc', 'status': 'verified',
               'network_name': 'Choice Plus', 'billing_npi': '1', 'rendering_npi': '2',
               'location_id': 'office', 'place_of_service': '11', 'plan_matcher': 'Choice Plus',
               'effective_from': '2020-01-01', 'evidence_reference': 'library:general'}
    mapping = {'products': [product], 'reference': 'Admin claim', 'actor_id': 'admin',
               'valid_from': DAY, 'valid_to': DAY, 'network_id': 'general',
               'network_reference': 'library:general',
               'plan_scope': {'plan_number': 'plan-a', 'group_number': None}}
    general_profile = {'payer_connection_id': 'uhc', 'provider_network_id': 'general',
                       'status': 'staff_guidance_enabled', 'plan_matcher': 'Choice Plus',
                       'rules': {'product_mappings': [mapping]}}
    monkeypatch.setattr(api.commercial_store, 'connection', lambda *_: payer)
    monkeypatch.setattr(api.commercial_store, 'list_networks', lambda *_: [general])
    monkeypatch.setattr(api.commercial_store, 'list_profiles', lambda *_: [general_profile])
    inputs = {'payer_id': 'uhc', 'service_date': DAY, 'rendering_provider': {'npi': '2'},
              'place_of_service': '11'}
    source = {'billing_provider': {'npi': '1'}, 'location_id': 'office', 'plan': 'Choice Plus',
              'payer_plan_names': [product], 'payer_plan_scope': mapping['plan_scope']}
    with pytest.raises(HTTPException, match='own exact-product provider contract'):
        api._practice_path('clinic', inputs, source)

    regional = {**general, 'id': 'regional', 'plan_matcher': product,
                'network_name': 'Regional PPO', 'evidence_reference': 'library:regional'}
    regional_profile = {**general_profile, 'provider_network_id': 'regional',
                        'plan_matcher': product, 'rules': {'plan_product_names': [product]}}
    monkeypatch.setattr(api.commercial_store, 'list_networks', lambda *_: [general, regional])
    monkeypatch.setattr(api.commercial_store, 'list_profiles', lambda *_: [general_profile, regional_profile])
    assert api._practice_path('clinic', inputs, {**source, 'plan': product})[1] == regional


@pytest.mark.parametrize('product', [
    'UHC Complete Regional PPO Medicare Advantage',
    'UHC Regional Medicare Advantage PPO',
    'UHC Complete Local PPO Medicare Advantage',
    'UnitedHealthcare Local Medicare Advantage PPO',
])
def test_excluded_medicare_advantage_ppo_names_require_their_own_network(product):
    payer = {'display_name': 'UnitedHealthcare'}
    assert api._excluded_ma_ppo_contract_mismatch([product], {'plan_matcher': 'Choice Plus'}, payer)
    assert not api._excluded_ma_ppo_contract_mismatch([product], {'plan_matcher': product}, payer)


def test_general_medicare_advantage_ppo_does_not_inherit_a_local_regional_exclusion():
    assert not api._excluded_ma_ppo_contract_mismatch(
        ['UnitedHealthcare Group Medicare Advantage (PPO)'], {'plan_matcher': 'Group PPO'},
        {'display_name': 'UnitedHealthcare'})


def test_renamed_uhc_connection_cannot_hide_a_payer_named_local_ppo():
    assert api._excluded_ma_ppo_contract_mismatch(
        ['UHC Complete Local PPO'], {'plan_matcher': 'Choice Plus'},
        {'id': 'opaque-connection', 'display_name': 'Choice Plus'})


def test_renamed_uhc_connection_alias_keeps_generic_local_ppo_out_of_general_contract():
    assert api._excluded_ma_ppo_contract_mismatch(
        ['Local PPO'], {'plan_matcher': 'Choice Plus'},
        {'id': 'opaque-connection', 'display_name': 'Choice Plus', 'aliases': ['United Healthcare']})


def test_uhc_local_ppo_appendix_does_not_set_another_payers_contract_scope():
    assert not api._excluded_ma_ppo_contract_mismatch(
        ['Blue Cross Local Medicare Advantage PPO'], {'plan_matcher': 'General PPO'},
        {'display_name': 'Blue Cross Blue Shield'})


def test_other_payer_can_use_its_sourced_local_ppo_product_mapping(monkeypatch):
    product = 'Blue Cross Local Medicare Advantage PPO'
    payer = {'id': 'bcbs', 'display_name': 'Blue Cross Blue Shield',
             'category': 'commercial_medical', 'status': 'staff_guidance_enabled'}
    network = {'id': 'bcbs-network', 'payer_connection_id': 'bcbs', 'status': 'verified',
               'network_name': 'General PPO', 'billing_npi': '1', 'rendering_npi': '2',
               'location_id': 'office', 'place_of_service': '11', 'plan_matcher': 'General PPO',
               'effective_from': '2020-01-01', 'evidence_reference': 'library:bcbs-contract'}
    scope = {'group_number': 'GROUP-A', 'plan_number': None}
    mapping = {'products': [product], 'reference': 'BCBS contract appendix', 'actor_id': 'admin',
               'valid_from': DAY, 'valid_to': DAY, 'network_id': 'bcbs-network',
               'network_reference': 'library:bcbs-contract', 'plan_scope': scope}
    profile = {'payer_connection_id': 'bcbs', 'provider_network_id': 'bcbs-network',
               'status': 'staff_guidance_enabled', 'plan_matcher': 'General PPO',
               'rules': {'product_mappings': [mapping], 'plan_product_names': [product],
                         'library_source': {'document_id': 'bcbs-contract',
                                            'reference': 'library:bcbs-contract'}}}
    monkeypatch.setattr(api.commercial_store, 'connection', lambda *_: payer)
    monkeypatch.setattr(api.commercial_store, 'list_networks', lambda *_: [network])
    monkeypatch.setattr(api.commercial_store, 'list_profiles', lambda *_: [profile])
    inputs = {'payer_id': 'bcbs', 'service_date': DAY, 'rendering_provider': {'npi': '2'},
              'place_of_service': '11'}
    source = {'billing_provider': {'npi': '1'}, 'location_id': 'office',
              'plan': product, 'payer_plan_names': [product], 'payer_plan_scope': scope}
    assert api._practice_path('clinic', inputs, source)[1] == network


def test_scoped_product_alias_can_select_the_network_before_product_validation(monkeypatch):
    payer = {'id': 'uhc', 'category': 'commercial_medical', 'status': 'staff_guidance_enabled'}
    network = {'id': 'choice', 'payer_connection_id': 'uhc', 'status': 'verified',
               'network_name': 'Choice Plus', 'billing_npi': '1', 'rendering_npi': '2',
               'location_id': 'office', 'place_of_service': '11', 'plan_matcher': 'Choice Plus',
               'effective_from': '2020-01-01', 'evidence_reference': 'library:choice-contract'}
    scope = {'group_number': 'GROUP-A', 'plan_number': None}
    mapping = {'products': ['POS CHOICE PLUS'], 'reference': 'Contract product appendix',
               'actor_id': 'clinic-admin', 'valid_from': DAY, 'valid_to': DAY,
               'network_id': 'choice', 'network_reference': 'library:choice-contract',
               'plan_scope': scope}
    profile = {'payer_connection_id': 'uhc', 'provider_network_id': 'choice',
               'status': 'staff_guidance_enabled', 'plan_matcher': 'Choice Plus',
               'rules': {'product_mappings': [mapping], 'plan_product_names': ['POS CHOICE PLUS'],
                         'library_source': {'document_id': 'choice-contract',
                                            'reference': 'library:choice-contract'}}}
    monkeypatch.setattr(api.commercial_store, 'connection', lambda *a: payer)
    monkeypatch.setattr(api.commercial_store, 'list_networks', lambda *a: [network])
    monkeypatch.setattr(api.commercial_store, 'list_profiles', lambda *a: [profile])
    inputs = {'payer_id': 'uhc', 'service_date': DAY,
              'rendering_provider': {'npi': '2'}, 'place_of_service': '11'}
    source = {'billing_provider': {'npi': '1'}, 'location_id': 'office',
              'plan': 'POS CHOICE PLUS', 'payer_plan_names': ['POS CHOICE PLUS'],
              'payer_plan_scope': scope}
    _, selected_network, selected_profile = api._practice_path('clinic', inputs, source)
    assert selected_network == network
    assert selected_profile['rate_plan_matcher'] == 'POS CHOICE PLUS'
    assert selected_profile['require_exact_rate_plan'] is True
    payer_named = {**source, 'plan': 'Choice Plus', 'payer_plan_bound': True}
    assert api._practice_path('clinic', inputs, payer_named)[2]['rate_plan_matcher'] == 'POS CHOICE PLUS'
    same_product_repeated = {**payer_named, 'payer_plan_names': ['POS CHOICE PLUS', 'pos choice plus']}
    assert api._practice_path('clinic', inputs, same_product_repeated)[2]['require_exact_rate_plan'] is True
    not_bound = {**payer_named, 'payer_plan_bound': False}
    assert 'rate_plan_matcher' not in api._practice_path('clinic', inputs, not_bound)[2]
    rate_profiles = []
    monkeypatch.setattr(api.commercial_store, 'matching_rates',
                        lambda _practice, rate_profile, *_: rate_profiles.append(rate_profile) or [])
    monkeypatch.setattr(api, '_network_contract_evidence', lambda *_: {'document_id': 'synthetic-contract'})
    api._previsit_range('clinic', inputs, source, 'uhc',
                        [{'id': 'office', 'code': '99203', 'source': 'eCW scheduled service', 'units': 1}],
                        {'active': True, 'network_status': 'in_network',
                         'network_source': 'clinic_library_contract'})
    assert rate_profiles[0]['rate_plan_matcher'] == 'POS CHOICE PLUS'
    profile['rules']['plan_product_names'] = ['Choice Plus']
    with pytest.raises(HTTPException):
        api._practice_path('clinic', inputs, source)
    profile['rules']['plan_product_names'] = ['POS CHOICE PLUS']
    for changed in ({'payer_plan_scope': {'group_number': 'OTHER', 'plan_number': None}},
                    {'plan': 'OTHER PRODUCT'},
                    {'payer_plan_names': ['OTHER PRODUCT']}):
        with pytest.raises(HTTPException):
            api._practice_path('clinic', inputs, {**source, **changed})
    network['evidence_reference'] = 'library:replacement'
    with pytest.raises(HTTPException):
        api._practice_path('clinic', inputs, source)


def test_single_matched_stedi_plan_can_supply_missing_ecw_contract_label(monkeypatch):
    payer = {'id': 'payer-a', 'category': 'commercial_medical', 'status': 'staff_guidance_enabled',
             'stedi_payer_id': 'uhc-route', 'display_name': 'United Healthcare'}
    network = {'id': 'network-a', 'payer_connection_id': 'payer-a', 'status': 'verified',
               'network_name': 'Choice Plus', 'billing_npi': '1', 'rendering_npi': '2',
               'location_id': 'office', 'place_of_service': '11', 'plan_matcher': 'Choice Plus',
               'effective_from': '2020-01-01', 'evidence_reference': 'library:synthetic-contract'}
    profile = {'payer_connection_id': 'payer-a', 'provider_network_id': 'network-a',
               'status': 'staff_guidance_enabled', 'plan_matcher': 'Choice Plus',
               'rules': {'plan_product_names': ['Choice Plus'], 'library_source': {
                   'document_id': 'synthetic-contract', 'reference': 'library:synthetic-contract',
                   'sha256': 'synthetic-hash'}}}
    monkeypatch.setattr(api.commercial_store, 'connection', lambda *_: payer)
    monkeypatch.setattr(api.commercial_store, 'list_networks', lambda *_: [network])
    monkeypatch.setattr(api.commercial_store, 'list_profiles', lambda *_: [profile])
    monkeypatch.setattr(api.commercial_store, 'list_connections', lambda *_: [payer])
    monkeypatch.setattr(api.staff_store, 'get_library', lambda *_: {
        'id': 'synthetic-contract', 'kind': 'contract', 'content_type': 'application/pdf',
        'sha256': 'synthetic-hash', 'label': 'Synthetic Choice Plus agreement'})
    monkeypatch.setattr(api, '_previsit_range', lambda *_, **__: ({'lines': []}, []))
    inputs = {'payer_id': 'payer-a', 'service_date': DAY,
              'rendering_provider': {'npi': '2'}, 'place_of_service': '11'}
    source = {'billing_provider': {'npi': '1'}, 'location_id': 'office',
              'payer_plan_names': ['Choice Plus']}
    benefits = {'active': True, 'service_date_matches': True}
    comparison = {'status': 'matched', 'binding': 'synthetic-current-binding', 'match_version': 2}
    with pytest.raises(HTTPException):
        api._previsit_practice_path('clinic', inputs, source)
    filled = _payer_plan_pricing_source(source, {'names': ['Choice Plus']}, benefits, comparison)
    assert filled['plan'] == 'Choice Plus'
    assert filled['pricing_plan_source'] == 'Stedi eligibility plan name'
    generic_ecw = {**source, 'plan': 'United Healthcare'}
    exact_payer_product = _payer_plan_pricing_source(generic_ecw, {'names': ['Choice Plus']}, benefits, comparison)
    assert exact_payer_product['plan'] == 'Choice Plus'
    assert exact_payer_product['pricing_plan_source'] == 'Stedi eligibility plan name'
    dated_benefits = {**benefits, 'service_date_matches': None,
                      'coverage_evidence': {'status': 'ACTIVE', 'start': '2026-01-01', 'end': '2026-12-31'}}
    assert _payer_plan_pricing_source(generic_ecw, {'names': ['Choice Plus']},
                                      dated_benefits, comparison, DAY)['plan'] == 'Choice Plus'
    future_start = (date.fromisoformat(DAY) + timedelta(days=1)).isoformat()
    assert _payer_plan_pricing_source(generic_ecw, {'names': ['Choice Plus']},
                                      {**dated_benefits, 'coverage_evidence': {'status': 'ACTIVE', 'start': future_start}},
                                      comparison, DAY) is generic_ecw
    assert _payer_plan_pricing_source({**source, 'plan': 'PPO'}, {'names': ['Choice Plus']},
                                      benefits, comparison)['plan'] == 'Choice Plus'
    assert _payer_plan_pricing_source(generic_ecw, {'names': ['Choice Plus', 'choice plus']},
                                      benefits, comparison)['plan'] == 'Choice Plus'
    assert _payer_plan_pricing_source(generic_ecw, {'names': ['United Healthcare', 'Choice Plus']},
                                      benefits, comparison)['plan'] == 'Choice Plus'
    assert api._previsit_practice_path('clinic', inputs, filled)[1] == network
    assert api._previsit_practice_path('clinic', inputs, exact_payer_product)[1] == network
    monkeypatch.setattr(api.commercial_store, 'matching_rates', lambda *_: [
        {'code': '99203', 'modifier': '', 'allowed_cents': 12000,
         'source_reference': 'library:synthetic-rate'}])
    monkeypatch.setattr(api.practice_prices, 'current', lambda *_: None)
    _, _, _, available, _ = build_catalog(api, {}, {'practice_id': 'clinic'}, inputs,
                                           source, None, {**filled, 'payer_plan_names': ['Choice Plus']},
                                           'uhc-route', {})
    assert any(row['code'] == '99203' and row.get('unit_allowed_cents') == 12000 for row in available)
    with monkeypatch.context() as missing_rates:
        missing_rates.setattr(api.commercial_store, 'matching_rates', lambda *_: [])
        missing_rates.setattr(api, '_previsit_range', _previsit_range)
        network_only = {'payer': 'United Healthcare',
                        'codes': [{'id': 'office', 'code': '99203', 'units': 1}], 'issues': []}
        network_benefits = {'active': True, 'service_date_matches': True, 'identity': comparison}
        api._attach_previsit_pricing(network_only, 'clinic', inputs, filled,
                                     'uhc-route', network_benefits, payload={})
        assert network_benefits['network_status'] == 'in_network'
        assert network_benefits['network_source'] == 'clinic_library_contract'
        assert network_only['network_evidence']['document_id'] == 'synthetic-contract'
        assert network_only['price_range']['lines'][0]['allowed_cents'] is None
    with monkeypatch.context() as no_contract:
        no_contract.setattr(api.staff_store, 'get_library', lambda *_: None)
        no_contract.setattr(api.staff_store, 'list_library', lambda *_: [])
        _, _, _, unlinked, _ = build_catalog(api, {}, {'practice_id': 'clinic'}, inputs,
                                               source, None, {**filled, 'payer_plan_names': ['Choice Plus']},
                                               'uhc-route', {})
        assert not any(row.get('unit_allowed_cents') is not None for row in unlinked)
        priced, issues = _previsit_range('clinic', inputs,
            {**filled, 'payer_plan_names': ['Choice Plus']}, 'payer-a',
            [{'id': 'office', 'code': '99203', 'units': 1}],
            {'active': True, 'network_status': 'unknown'}, payload={})
        assert priced['lines'][0]['allowed_cents'] is None
        assert any('contract linked' in issue.lower() for issue in issues)
    mixed_names = {**exact_payer_product, 'payer_plan_names': ['United Healthcare', 'Choice Plus'],
                   'payer_plan_bound': True}
    assert api._previsit_practice_path('clinic', inputs, mixed_names)[1] == network
    assert api._previsit_practice_path('clinic', inputs, mixed_names)[2].get('require_exact_rate_plan') is not True
    with pytest.raises(HTTPException):
        api._previsit_practice_path('clinic', inputs, {**mixed_names,
            'payer_plan_names': ['Choice Plus', 'Regional PPO']})
    assert _payer_plan_pricing_source(generic_ecw, {'names': ['Choice Plus', 'Regional PPO']},
                                      benefits, comparison) is generic_ecw
    assert _payer_plan_pricing_source(generic_ecw, {'names': ['Choice Plus']},
                                      benefits, {'status': 'review'}) is generic_ecw
    result = {'payer': 'United Healthcare', 'codes': [], 'issues': []}
    pricing_benefits = {**benefits, 'network_status': 'unknown'}
    api._attach_previsit_pricing(result, 'clinic', inputs, filled, 'uhc-route', pricing_benefits)
    assert pricing_benefits['network_status'] == 'in_network'
    assert result['network_evidence']['document_id'] == 'synthetic-contract'
    assert result['network_evidence']['product_source'] == 'Stedi eligibility plan name'
    assert _payer_plan_pricing_source(source, {'names': ['Choice Plus']}, benefits,
                                      {'status': 'matched', 'binding': 'legacy-binding'}) is source
    warned = _payer_plan_pricing_source(source, {'names': ['Choice Plus']}, benefits,
                                        {'status': 'warning', 'binding': 'corroborated-binding',
                                         'match_version': 2})
    assert warned['plan'] == 'Choice Plus'
    for plan, terms, identity_status in [
        ({'names': ['Choice Plus', 'Regional PPO']}, benefits, 'matched'),
        ({'names': ['Choice Plus']}, benefits, 'review'),
        ({'names': ['Choice Plus']}, {**benefits, 'service_date_matches': False}, 'matched'),
        ({'names': ['Choice Plus']}, {**benefits, 'active': False}, 'matched'),
        ({'names': ['PPO']}, benefits, 'matched'),
        ({'names': ['Preferred Provider Organization Plus Medical']}, benefits, 'matched'),
    ]:
        assert _payer_plan_pricing_source(source, plan, terms, {'status': identity_status}) is source
    assert _payer_plan_pricing_source({**source, 'plan': 'eCW product'},
                                      {'names': ['Choice Plus']}, benefits, comparison)['plan'] == 'eCW product'


def test_previsit_uses_the_unique_active_contract_when_payer_product_label_is_generic(monkeypatch):
    payer = {'id': 'payer-a', 'category': 'commercial_medical', 'status': 'staff_guidance_enabled'}
    network = {'id': 'network', 'payer_connection_id': 'payer-a', 'status': 'verified',
               'network_name': 'Blue Choice PPO', 'billing_npi': '1', 'rendering_npi': '2',
               'location_id': 'office', 'place_of_service': '11', 'plan_matcher': 'CI',
               'effective_from': '2020-01-01', 'evidence_reference': 'contract-v1'}
    profile = {'payer_connection_id': 'payer-a', 'provider_network_id': 'network',
               'status': 'staff_guidance_enabled', 'plan_matcher': 'CI', 'rules': {}}
    monkeypatch.setattr(api.commercial_store, 'connection', lambda *a: payer)
    monkeypatch.setattr(api.commercial_store, 'list_networks', lambda *a: [network])
    monkeypatch.setattr(api.commercial_store, 'list_profiles', lambda *a: [profile])
    inputs = {'payer_id': 'payer-a', 'service_date': DAY,
              'rendering_provider': {'npi': '2'}, 'place_of_service': '11'}
    source = {'billing_provider': {'npi': '1'}, 'location_id': 'office', 'plan': 'CI',
              'payer_plan_names': ['Preferred Provider Organization Plus Medical']}
    assert api._previsit_practice_path('clinic', inputs, source)[1] == network
    with pytest.raises(HTTPException):
        api._practice_path('clinic', inputs, source)


def test_network_pdf_points_only_to_its_uploaded_contract(monkeypatch):
    library_source = {'document_id': 'contract-a', 'reference': 'library:contract-a',
                      'sha256': 'source-hash', 'locator': 'Page 3, row 7'}
    network = {'network_name': 'Choice PPO', 'evidence_reference': 'library:contract-a'}
    profile = {'rules': {'library_source': library_source}}
    document = {'kind': 'contract', 'content_type': 'application/pdf', 'sha256': 'source-hash',
                'label': 'Signed Choice PPO contract'}
    monkeypatch.setattr(api.commercial_store, 'list_connections', lambda *_: [{'id': 'payer-a', 'stedi_payer_id': 'route-a', 'status': 'staff_guidance_enabled'}])
    monkeypatch.setattr(api, '_previsit_practice_path', lambda *_: ({}, network, profile))
    monkeypatch.setattr(api, '_previsit_range', lambda *_, **__: ({'lines': []}, []))
    lookup = MagicMock(return_value=document)
    monkeypatch.setattr(api.staff_store, 'get_library', lookup)

    def estimate(source=None):
        result = {'codes': [], 'issues': []}
        api._attach_previsit_pricing(result, 'clinic', {'service_date': DAY}, source or {}, 'route-a', {})
        return result.get('network_evidence') or {}

    assert estimate()['document_id'] == 'contract-a'
    assert estimate()['locator'] == 'Page 3, row 7'
    assert estimate({'pricing_plan_source': 'Stedi eligibility plan name'})['product_source'] == 'Stedi eligibility plan name'
    lookup.assert_called_with('contract-a', 'clinic')
    document['content_type'] = 'text/csv'
    assert 'document_id' not in estimate()
    document['content_type'] = 'application/pdf'
    profile['rules']['library_source']['reference'] = 'library:other-contract'
    assert 'document_id' not in estimate()


def test_payer_only_library_match_is_related_document_not_contract_rule(monkeypatch):
    network = {'network_name': 'Choice PPO', 'payer_connection_id': 'payer-a',
               'evidence_reference': 'contract-config'}
    monkeypatch.setattr(api.commercial_store, 'connection', lambda *_: {
        'id': 'payer-a', 'display_name': 'Example Health'})
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: [
        {'id': 'payer-pdf', 'kind': 'contract', 'content_type': 'application/pdf',
         'payer': 'Example Health', 'label': 'Example Health agreement'}])
    evidence = api._network_contract_evidence('clinic', network, {'rules': {}})
    assert evidence['related_document_id'] == 'payer-pdf'
    assert 'document_id' not in evidence


def test_current_library_contract_decides_network_independently_of_price(monkeypatch):
    payer = {'id': 'payer-a', 'stedi_payer_id': 'route-a', 'display_name': 'Example Health',
             'category': 'commercial_medical', 'status': 'staff_guidance_enabled'}
    network = {'id': 'network-a', 'payer_connection_id': payer['id'], 'status': 'verified',
               'network_name': 'Choice PPO', 'billing_npi': '1111111111', 'rendering_npi': '2222222222',
               'location_id': 'office', 'place_of_service': '11', 'plan_matcher': 'CI',
               'effective_from': '2020-01-01', 'evidence_reference': 'signed-scope'}
    profile = {'payer_connection_id': payer['id'], 'provider_network_id': network['id'],
               'status': 'staff_guidance_enabled', 'plan_matcher': 'CI', 'rules': {}}
    inputs = {'service_date': DAY, 'rendering_provider': {'npi': '2222222222'}, 'place_of_service': '11'}
    source = {'billing_provider': {'npi': '1111111111'}, 'location_id': 'office', 'plan': 'CI',
              'payer_plan_names': ['Preferred Provider Organization Plus Medical']}
    documents = [{'id': 'contract-a', 'kind': 'contract', 'content_type': 'application/pdf',
                  'payer': 'Example Health', 'label': 'Synthetic current agreement',
                  'effective_from': '2020-01-01'}]
    monkeypatch.setattr(api.commercial_store, 'list_connections', lambda *_: [payer])
    monkeypatch.setattr(api.commercial_store, 'connection', lambda *_: payer)
    monkeypatch.setattr(api.commercial_store, 'list_networks', lambda *_: [network])
    monkeypatch.setattr(api.commercial_store, 'list_profiles', lambda *_: [profile])
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: documents)
    monkeypatch.setattr(api, '_previsit_range', lambda *_, **__: ({'lines': []}, []))

    def estimate():
        result, benefits = {'codes': [], 'issues': []}, {'network_status': 'unknown'}
        api._attach_previsit_pricing(result, 'clinic', inputs, source, 'route-a', benefits)
        return result, benefits

    result, benefits = estimate()
    assert benefits['network_status'] == 'unknown'
    assert result['network_evidence']['related_document_id'] == 'contract-a'
    documents[0]['effective_to'] = '2020-12-31'
    result, benefits = estimate()
    assert benefits['network_status'] == 'unknown'
    assert result['network_evidence']['reason'] == 'The Clinical Library has no contract linked to this exact payer product and provider.'
    documents[0].pop('effective_to')
    documents.append({**documents[0], 'id': 'second-contract'})
    result, benefits = estimate()
    assert benefits['network_status'] == 'unknown'
    assert 'Multiple current payer contracts' in result['network_evidence']['reason']
    documents.clear()
    result, benefits = estimate()
    assert benefits['network_status'] == 'unknown'
    network['status'] = 'nonparticipating'
    result, benefits = estimate()
    assert benefits['network_status'] == 'out_of_network'
    assert benefits['network_source'] == 'clinic_nonparticipation_rule'
    network['status'] = 'verified'
    del source['location_id']
    result, benefits = estimate()
    assert benefits['network_status'] == 'unknown'


@pytest.mark.parametrize('payer_label, practice_id', [
    ('United Healthcare', 'clinic'), ('United Health Care', 'clinic'),
    ('Aetna', network_participation.NMCT_PRACTICE_ID), ('Cigna', 'clinic'), ('phcs', 'clinic'),
    ('Blue Cross Blue Shield of Texas · GA POS BLUECHOICE OA', 'clinic'),
])
def test_other_payers_use_scoped_blue_cross_library_rate_only_as_temporary_reference(monkeypatch, payer_label, practice_id):
    payer = {'id': 'bcbs', 'display_name': 'Blue Cross and Blue Shield of Texas',
             'stedi_payer_id': 'bcbs-route', 'status': 'staff_guidance_enabled'}
    network = {'id': 'bcbs-network', 'payer_connection_id': 'bcbs', 'status': 'verified',
               'billing_npi': '1111111111', 'rendering_npi': '2222222222',
               'location_id': 'office', 'place_of_service': '11', 'plan_matcher': 'CI',
               'effective_from': '2020-01-01', 'effective_to': None}
    profile = {'payer_connection_id': 'bcbs', 'provider_network_id': 'bcbs-network',
               'status': 'staff_guidance_enabled', 'plan_matcher': 'CI'}
    inputs = {'service_date': DAY, 'rendering_provider': {'npi': '2222222222'},
              'place_of_service': '11'}
    source = {'billing_provider': {'npi': '1111111111'}, 'location_id': 'office'}
    monkeypatch.setattr(api.commercial_store, 'list_connections', lambda *_: [payer])
    monkeypatch.setattr(api.commercial_store, 'list_networks', lambda *_: [network])
    monkeypatch.setattr(api.commercial_store, 'list_profiles', lambda *_: [profile])
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: [])
    monkeypatch.setattr(api.commercial_store, 'matching_rates', lambda *_, **__: [
        {'code': '99203', 'modifier': '', 'allowed_cents': 10117,
         'source_reference': 'library:synthetic-fee-schedule'}])
    result = {'payer': payer_label, 'codes': [{'code': '99203', 'units': 1}], 'issues': []}
    benefits = {'active': True, 'network_status': 'unknown'}
    api._attach_previsit_pricing(result, practice_id, inputs, source, 'uhc-route', benefits)
    if payer_label == 'Aetna':
        assert 'temporary_rate_reference' not in result
    else:
        assert result['temporary_rate_reference']['lines'][0]['unit_reference_cents'] == 10117
        assert result['temporary_rate_reference']['complete'] is True
    if payer_label == 'Cigna':
        inputs['place_of_service'] = '10'
        result = {'payer': payer_label, 'codes': [{'code': '99203', 'units': 1}], 'issues': []}
        api._attach_previsit_pricing(result, practice_id, inputs, source, 'uhc-route', benefits)
        assert result['temporary_rate_reference']['lines'][0]['unit_reference_cents'] == 10117
        assert result['temporary_rate_reference']['reference_place_of_service'] == '11'
        inputs['place_of_service'] = '11'
    assert result['price_range']['lines'][0]['allowed_cents'] is None
    assert benefits['network_status'] == 'unknown'
    if payer_label.startswith('Blue Cross'):
        from app.api.routers.commercial_flow import commercial_previsit_rate_reference as rate_reference
        result.pop('temporary_rate_reference')
        rate_reference.refresh_saved_temporary_rates(result, practice_id, inputs, source, payer)
        assert result['temporary_rate_reference']['lines'][0]['unit_reference_cents'] == 10117
        assert 'member product' in result['temporary_rate_reference']['message']
    source['location_id'] = 'different-office'
    result = {'payer': payer_label, 'codes': [{'code': '99203', 'units': 1}], 'issues': []}
    api._attach_previsit_pricing(result, practice_id, inputs, source, 'uhc-route', benefits)
    assert 'temporary_rate_reference' not in result


def test_2026_unmodified_cta_uses_published_bcbstx_reference_only(monkeypatch):
    from app.api.routers.commercial_flow import commercial_previsit_rate_reference as rate_reference
    payer = {'id': 'bcbs', 'display_name': 'Blue Cross and Blue Shield of Texas',
             'status': 'staff_guidance_enabled'}
    network = {'id': 'network', 'payer_connection_id': 'bcbs', 'status': 'verified',
               'billing_npi': '1111111111', 'rendering_npi': '2222222222',
               'location_id': 'office', 'place_of_service': '11', 'effective_from': '2026-01-01'}
    profile = {'payer_connection_id': 'bcbs', 'provider_network_id': 'network',
               'status': 'staff_guidance_enabled'}
    monkeypatch.setattr(api.commercial_store, 'list_connections', lambda *_: [payer])
    monkeypatch.setattr(api.commercial_store, 'list_networks', lambda *_: [network])
    monkeypatch.setattr(api.commercial_store, 'list_profiles', lambda *_: [profile])
    monkeypatch.setattr(api.commercial_store, 'matching_rates', lambda *_, **__: [
        {'code': '99214', 'modifier': '', 'allowed_cents': 11156,
         'source_reference': 'library:synthetic-fee-schedule'}])
    inputs = {'service_date': '2026-10-30', 'rendering_provider': {'npi': '2222222222'},
              'place_of_service': '11'}
    source = {'billing_provider': {'npi': '1111111111'}, 'location_id': 'office'}
    result = {'payer': 'Health Plans Incorporated', 'codes': [
        {'id': 'office', 'code': '99214', 'units': 1},
        {'id': 'head', 'code': '70496', 'units': 1},
        {'id': 'neck', 'code': '70498', 'units': 1}]}
    rate_reference._attach_temporary_blue_cross_rates(result, 'primary', inputs, source, result['payer'])
    reference = result['temporary_rate_reference']
    assert reference['complete'] is True
    assert [row['unit_reference_cents'] for row in reference['lines']] == [11156, 22719, 22693]
    assert reference['lines'][1]['source_reference'] == rate_reference.BCBSTX_2026_OTHER_CODES_SOURCE
    assert 'not Health Plans Incorporated contracted allowances' in reference['message']
    result['codes'][1]['modifiers'] = ['26']
    rate_reference._attach_temporary_blue_cross_rates(result, 'primary', inputs, source, result['payer'])
    assert [row['code'] for row in result['temporary_rate_reference']['lines']] == ['99214', '70498']
    inputs['service_date'] = '2027-01-01'
    rate_reference._attach_temporary_blue_cross_rates(result, 'primary', inputs, source, result['payer'])
    assert [row['code'] for row in result['temporary_rate_reference']['lines']] == ['99214']


def test_missing_humana_fee_can_use_unique_bcbstx_other_location_reference(monkeypatch):
    from app.api.routers.commercial_flow import commercial_previsit_rate_reference as rate_reference
    payer = {'id': 'bcbs', 'display_name': 'Blue Cross and Blue Shield of Texas',
             'status': 'staff_guidance_enabled'}
    network = {'id': 'network', 'payer_connection_id': 'bcbs', 'status': 'verified',
               'billing_npi': '1111111111', 'rendering_npi': '2222222222',
               'tin': '111111111',
               'location_id': 'other-office', 'place_of_service': '11',
               'effective_from': '2026-01-01'}
    profile = {'payer_connection_id': 'bcbs', 'provider_network_id': 'network',
               'status': 'staff_guidance_enabled'}
    monkeypatch.setattr(api.commercial_store, 'list_connections', lambda *_: [payer])
    monkeypatch.setattr(api.commercial_store, 'list_networks', lambda *_: [network])
    monkeypatch.setattr(api.commercial_store, 'list_profiles', lambda *_: [profile])
    monkeypatch.setattr(api.commercial_store, 'matching_rates', lambda *_, **__: [
        {'code': '95908', 'modifier': '', 'allowed_cents': 10511,
         'source_reference': 'library:synthetic-fee-schedule'}])
    inputs = {'service_date': '2026-12-11', 'rendering_provider': {'npi': '2222222222'},
              'place_of_service': '11'}
    source = {'billing_provider': {'npi': '1111111111', 'tin': '111111111'},
              'location_id': 'visit-office'}
    result = {'codes': [{'id': 'ncs', 'code': '95908', 'units': 1, 'modifiers': []}]}
    rate_reference._attach_temporary_blue_cross_rates(result, 'practice', inputs, source,
        'Humana Health Plan')
    assert 'temporary_rate_reference' not in result
    rate_reference._attach_temporary_blue_cross_rates(result, 'practice', inputs, source,
        'Humana Health Plan', allow_cross_location=True)
    reference = result['temporary_rate_reference']
    assert reference['reference_location_scope'] == 'same_provider_other_location'
    assert reference['lines'][0]['unit_reference_cents'] == 10511
    assert 'another clinic location' in reference['message']
    wrong_tin = {'codes': result['codes']}
    rate_reference._attach_temporary_blue_cross_rates(wrong_tin, 'practice', inputs,
        {**source, 'billing_provider': {'npi': '1111111111', 'tin': '222222222'}},
        'Humana Health Plan', allow_cross_location=True)
    assert 'temporary_rate_reference' not in wrong_tin
    monkeypatch.setattr(api.commercial_store, 'list_networks', lambda *_: [
        network, {**network, 'id': 'second-network', 'location_id': 'third-office'}])
    ambiguous = {'codes': result['codes']}
    rate_reference._attach_temporary_blue_cross_rates(ambiguous, 'practice', inputs, source,
        'Humana Health Plan', allow_cross_location=True)
    assert 'temporary_rate_reference' not in ambiguous


def test_unmodified_pelvis_mri_uses_published_bcbstx_reference_with_clinic_office_rate(monkeypatch):
    from app.api.routers.commercial_flow import commercial_previsit_rate_reference as rate_reference
    payer = {'id': 'bcbs', 'display_name': 'Blue Cross and Blue Shield of Texas',
             'stedi_payer_id': 'QDTRP', 'status': 'staff_guidance_enabled'}
    network = {'id': 'network', 'payer_connection_id': 'bcbs', 'status': 'verified',
               'billing_npi': '1111111111', 'rendering_npi': '2222222222',
               'location_id': 'office', 'place_of_service': '11', 'effective_from': '2026-01-01'}
    profile = {'payer_connection_id': 'bcbs', 'provider_network_id': 'network',
               'status': 'staff_guidance_enabled'}
    monkeypatch.setattr(api.commercial_store, 'list_connections', lambda *_: [payer])
    monkeypatch.setattr(api.commercial_store, 'list_networks', lambda *_: [network])
    monkeypatch.setattr(api.commercial_store, 'list_profiles', lambda *_: [profile])
    monkeypatch.setattr(api.commercial_store, 'matching_rates', lambda *_, **__: [
        {'code': '99203', 'modifier': '', 'allowed_cents': 10117,
         'source_reference': 'library:synthetic-fee-schedule'}])
    inputs = {'service_date': '2026-12-02', 'rendering_provider': {'npi': '2222222222'},
              'place_of_service': '11'}
    source = {'billing_provider': {'npi': '1111111111'}, 'location_id': 'office'}
    result = {'payer': 'Blue Cross Blue Shield Tx', 'codes': [
        {'id': 'office', 'code': '99203', 'units': 1},
        {'id': 'mri', 'code': '72195', 'units': 1}]}
    rate_reference._attach_temporary_blue_cross_rates(result, 'primary', inputs, source, result['payer'])
    reference = result['temporary_rate_reference']
    assert reference['complete'] is True
    assert [row['unit_reference_cents'] for row in reference['lines']] == [10117, 18964]
    assert reference['lines'][1]['source_reference'] == rate_reference.BCBSTX_2026_OTHER_CODES_SOURCE
    assert 'not Blue Cross Blue Shield Tx contracted allowances' in reference['message']
    result['codes'][1]['modifiers'] = ['26']
    rate_reference._attach_temporary_blue_cross_rates(result, 'primary', inputs, source, result['payer'])
    assert [row['code'] for row in result['temporary_rate_reference']['lines']] == ['99203']


def test_cigna_office_reference_prices_unselected_em_levels_separately(monkeypatch):
    from app.api.routers.commercial_flow import commercial_previsit_rate_reference as rate_reference
    payer = {'id': 'bcbs', 'display_name': 'Blue Cross and Blue Shield of Texas',
             'status': 'staff_guidance_enabled'}
    network = {'id': 'network', 'payer_connection_id': 'bcbs', 'status': 'verified',
               'billing_npi': '1111111111', 'rendering_npi': '2222222222',
               'location_id': 'office', 'place_of_service': '11', 'effective_from': '2026-01-01'}
    profile = {'payer_connection_id': 'bcbs', 'provider_network_id': 'network',
               'status': 'staff_guidance_enabled'}
    monkeypatch.setattr(api.commercial_store, 'list_connections', lambda *_: [payer])
    monkeypatch.setattr(api.commercial_store, 'list_networks', lambda *_: [network])
    monkeypatch.setattr(api.commercial_store, 'list_profiles', lambda *_: [profile])
    requested = []
    def matching_rates(*args):
        codes = [row['code'] for row in args[-1]]
        requested.extend(codes)
        return [{'code': code, 'modifier': '', 'allowed_cents': cents,
                 'source_reference': 'library:synthetic-fee-schedule'}
                for code, cents in [('99203', 13000), ('99204', 18049), ('99205', 24151)]
                if code in codes]
    monkeypatch.setattr(api.commercial_store, 'matching_rates', matching_rates)
    result = {'payer': 'Cigna', 'codes': [{'id': 'selected', 'code': '99203', 'units': 1}],
              'available_codes': [{'id': 'selected', 'code': '99203', 'units': 1},
                                  {'id': 'level-four', 'code': '99204', 'units': 1},
                                  {'id': 'level-five', 'code': '99205', 'units': 1}]}
    inputs = {'service_date': '2026-11-06', 'rendering_provider': {'npi': '2222222222'},
              'place_of_service': '11'}
    source = {'billing_provider': {'npi': '1111111111'}, 'location_id': 'office'}
    rate_reference._attach_temporary_blue_cross_rates(result, 'primary', inputs, source, 'Cigna')
    reference = result['temporary_rate_reference']
    assert requested == ['99203', '99204', '99205']
    assert [(row['code'], row['unit_reference_cents']) for row in reference['lines']] == [('99203', 13000)]
    assert [(row['code'], row['unit_reference_cents']) for row in reference['alternatives']] == [
        ('99204', 18049), ('99205', 24151)]
    assert reference['complete'] is True
    def conflicting_alternative(*args):
        if any(row['code'] == '99204' for row in args[-1]):
            raise commercial.CommercialError('Conflicting alternative rate')
        return [matching_rates(*args)[0]]
    monkeypatch.setattr(api.commercial_store, 'matching_rates', conflicting_alternative)
    result.pop('temporary_rate_reference')
    rate_reference._attach_temporary_blue_cross_rates(result, 'primary', inputs, source, 'Cigna')
    assert [row['code'] for row in result['temporary_rate_reference']['lines']] == ['99203']
    assert 'alternatives' not in result['temporary_rate_reference']


def test_requirement_candidates_include_suggested_cpts_without_expanding_the_selected_visit():
    rows = [{'id': 'office', 'code': '99204'}, {'id': 'test', 'code': '95911'},
            {'id': 'alternative', 'code': '99205'}, {'id': 'catalog', 'code': '95886'}]
    result = {'codes': [rows[0]], 'available_codes': rows,
              'suggestions': {'groups': [{'codes': [{'code': '95911'}]}]},
              'service_plan': {'recommended_ids': ['office', 'alternative']}}
    assert [row['code'] for row in api._requirement_candidates(result)] == ['95911', '99205']


def test_identity_review_persists_across_visits_and_rejects_stale_or_unauthorized_edits(monkeypatch):
    library_document = {'id': 'signed-contract', 'kind': 'contract', 'content_type': 'application/pdf',
                        'payer': 'Example Health', 'label': 'Synthetic contract',
                        'filename': 'synthetic-contract.pdf', 'sha256': 'digest',
                        'extraction': {'sha256': 'digest', 'pages': [{'number': 9,
                            'text': 'Provider will comply with all Referral and Preauthorization requirements set forth in the Policies and Procedures.'}],
                            'tables': []}}
    monkeypatch.setattr(api.library_pricing, 'prepare', lambda practice: [library_document])
    monkeypatch.setattr(api.staff_store, 'list_library', lambda practice: [library_document])
    monkeypatch.setattr(api.staff_store, 'get_library', lambda document_id, practice: library_document)
    inputs = {'service_date': DAY, 'payer_id': 'payer-a', 'member_id': 'ABC123', 'relationship': '19',
              'subscriber': {'firstName': 'Sam', 'lastName': 'Other'},
              'patient': {'patient_first_name': 'Alex', 'patient_last_name': 'Morgan', 'patient_birth_date': '2001-02-03'},
              'lines': [{'code': '99204', 'units': 1, 'service_status': 'scheduled'}], 'visit_type': 'new'}
    source = {'appointment_id': 'visit-a', 'coverage_id': 'policy-a', 'active_coverages': 1,
              'plan': 'CI', 'payer': 'Example Health'}
    session = {'practice_id': 'clinic', 'patient_id': 'patient', 'share_manifest_id': '', 'intake_id': 'intake',
               'staff': {'id': 'staff', 'role': 'staff', 'display_name': 'Reviewer'}, 'intake': {'fields': {}, 'patient': {'id': 'patient', 'given_name': 'Alex', 'family_name': 'Morgan', 'birth_date': '2001-02-03'}}}
    raw = response('Former'); raw['benefitsInformation'][2]['benefitAmount'] = '0'
    checked = datetime.now(timezone.utc).isoformat()
    result = {'checked_at': checked, 'check_id': 'case', 'issues': [], 'suggestions': None,
              'codes': api._previsit_codes(inputs), 'benefits': api._case_benefits(raw, inputs, source, {})}
    case = {'id': 'case', 'revision': 1, 'source_mode': 'commercial_previsit',
            'library_pricing': [{'document_id': 'signed-contract'}],
            'previsit': {'checked_at': checked}, 'previsit_raw_object_key': 'protected'}
    monkeypatch.setattr(api, '_session', AsyncMock(return_value=session))
    monkeypatch.setattr(api, '_ecw_practice_config', lambda *a: {})
    monkeypatch.setattr(api.ecw_backend, 'fetch_inputs', AsyncMock(return_value=(inputs, [], source)))
    monkeypatch.setattr(api.commercial_store, 'list_connections', lambda *a: [])
    monkeypatch.setattr(api.commercial_store, 'list_cpt_requirements', lambda *a: [])
    monkeypatch.setattr(api.practice_prices, 'current', lambda *a: None)
    monkeypatch.setattr(api.cpt_suggester, 'recommend_visit_plan', lambda i, s, rows: {
        'version': 2, 'recommended_ids': [rows[0]['id']], 'recommended_units': {rows[0]['id']: 1}})
    monkeypatch.setattr(api.store, 'get_case', lambda *a, **kw: case)
    monkeypatch.setattr(api.object_store, 'get_object_bytes', lambda *a: json.dumps(raw).encode())
    monkeypatch.setattr(api, '_save', lambda row, *a: {**row, 'revision': row['revision'] + 1})
    persist = MagicMock(side_effect=lambda patient, practice, proof: session['intake']['patient'].update(insurance_identities={proof['binding']: proof}))
    monkeypatch.setattr(api.staff_store, 'save_insurance_identity', persist)
    api._finish_previsit(result, case, inputs, source, raw, session, 'payer-a')
    assert result['requirement_evidence']['referral']['status'] == 'Verification required'
    assert result['requirement_evidence']['referral']['sources'][0]['page'] == 9
    token = result['context_token']
    emg = asyncio.run(api.update_visit_review('case', api.VisitReviewInput(context_token=token, revision=1, emg_required=True), None))
    assert emg['emg_option']['requested'] is True
    assert emg['selected_ids'] == result['selected_ids']
    assert emg['checked_at'] == result['checked_at']
    confirm = {'binding': result['identity']['binding'], 'reference': 'Patient card 123', 'notes': 'Patient verified former surname on this insurance.'}
    with pytest.raises(HTTPException) as unnecessary:
        asyncio.run(api.update_visit_review('case', api.VisitReviewInput(context_token=token, revision=1, identity_confirmation=confirm), None))
    assert unnecessary.value.status_code == 409
    assert persist.call_count == 0
    later_source = {**source, 'appointment_id': 'visit-b'}
    later = {**result, 'benefits': api._case_benefits(raw, inputs, later_source, {})}
    api._finish_previsit(later, {}, inputs, later_source, raw, session, 'payer-a')
    assert later['identity']['status'] == 'matched'
    with pytest.raises(HTTPException) as stale:
        asyncio.run(api.update_visit_review('case', api.VisitReviewInput(context_token=token, revision=0, identity_confirmation=confirm), None))
    assert stale.value.status_code == 409 and persist.call_count == 0
    with pytest.raises(HTTPException) as unauthorized:
        asyncio.run(api.update_visit_review('case', api.VisitReviewInput(context_token=token, revision=1, product_mapping={
            'reference': 'Contract', 'notes': 'Verified contract', 'valid_from': DAY, 'valid_to': DAY}), None))
    assert unauthorized.value.status_code == 403
    session['staff']['role'] = 'admin'
    with patch.object(api.commercial, 'plan_details', return_value={
            'names': ['UHC Complete Regional PPO Medicare Advantage']}), \
         patch.object(api, '_practice_path', return_value=({}, {'plan_matcher': 'Choice Plus'}, {'id': 'general'})), \
         patch.object(api.commercial_store, 'save_product_mapping') as saved_mapping:
        with pytest.raises(HTTPException, match='separate exact-product local or regional PPO agreement') as excluded:
            asyncio.run(api.update_visit_review('case', api.VisitReviewInput(context_token=token, revision=1,
                product_mapping={'reference': 'General UHC agreement', 'notes': 'This is only a general PPO agreement.',
                                 'valid_from': DAY, 'valid_to': DAY}), None))
        assert excluded.value.status_code == 422
        saved_mapping.assert_not_called()
    with patch.object(api.commercial, 'plan_details', return_value={'names': ['UHC Charter']}), \
         patch.object(api, '_practice_path', return_value=({}, {'plan_matcher': 'Choice Plus'},
             {'id': 'general', 'rules': {'plan_product_names': ['Choice Plus']}})), \
         patch.object(api.commercial_store, 'save_product_mapping') as saved_mapping:
        with pytest.raises(HTTPException, match='sourced exact-product profile') as excluded:
            asyncio.run(api.update_visit_review('case', api.VisitReviewInput(context_token=token, revision=1,
                product_mapping={'reference': 'General UHC agreement', 'notes': 'The member uses another product.',
                                 'valid_from': DAY, 'valid_to': DAY}), None))
        assert excluded.value.status_code == 422
        saved_mapping.assert_not_called()
    with pytest.raises(HTTPException) as mismatch:
        asyncio.run(api.update_visit_review('case', api.VisitReviewInput(context_token=token, revision=1, identity_confirmation={**confirm, 'binding': 'f' * 64}), None))
    assert mismatch.value.status_code == 409 and persist.call_count == 0


def test_name_difference_does_not_block_calculating_the_returned_policy():
    raw = response('Former')
    benefits = api._previsit_benefits(raw, policy(), DAY)
    benefits['network_status'] = 'in_network'
    benefits['network_source'] = 'clinic_library_contract'
    price = visit_estimate.price_lines([{'id': 'office', 'code': '99204', 'units': 1}],
        [{'code': '99204', 'allowed_cents': 15000}], benefits, {'cost_share': 'payer_returned'}, payload=raw, service_date=DAY)
    assert price['complete'] and not price['conditional']
    result = visit_estimate.planning_estimate(price, benefits, benefits['identity'])
    assert result['amount_cents'] == 4000 and not result['collectable']
    assert benefits['identity']['status'] == 'matched'  # Neither EHR nor payer identity is overwritten.
    assert visit_estimate.arrival_collection(price, benefits, {})['amount_cents'] == 4000


def test_surname_notice_requires_first_name_dob_and_member_corroboration():
    raw = response('Former')
    assert identity.compare(raw, policy())['status'] == 'warning'
    for target, key, value in [(raw['dependent'], 'dateOfBirth', '2002-02-03'),
                               (raw['dependent'], 'firstName', 'Other'),
                               (raw['subscriber'], 'memberId', 'different')]:
        original = target[key]
        target[key] = value
        benefits = api._previsit_benefits(raw, policy(), DAY)
        assert benefits['identity']['status'] == 'matched'
        assert not any('identity' in reason for reason in benefits['review_reasons'])
        target[key] = original
        del target[key]
        assert identity.compare(raw, policy())['status'] == 'review'
        target[key] = original


def test_optional_test_mentions_do_not_replace_the_office_visit():
    for reason in ['Neurology consultation; consider EMG', 'New patient, possible EMG/NCS',
                   'Neurology consultation and EMG if needed', 'No EMG planned']:
        inputs = {'visit_type': 'new', 'reason': reason, 'lines': []}
        assert not visit_estimate.is_emg_visit(inputs)
        assert [row['code'] for row in api._previsit_codes(inputs)] == ['99202', '99203', '99204', '99205']
    for reason in ['EMG/NCS both arms', 'EMG for possible radiculopathy', 'EMG, no separate office visit']:
        assert visit_estimate.is_emg_visit({'reason': reason})
    assert visit_estimate.is_emg_visit({'reason': 'Consider EMG', 'lines': [{'code': '95909', 'service_status': 'scheduled'}]})


def test_prior_hand_emg_records_price_as_new_patient_cash_consultation():
    for reason in ('Had hand EMG will bring records', 'Had hand EMG; will bring records',
                   'Review prior EMG results'):
        inputs = {'visit_type': 'new', 'appointment_type': 'New patient', 'reason': reason, 'lines': []}
        assert not visit_estimate.is_emg_visit(inputs)
        codes = api._previsit_codes(inputs)
        assert [row['code'] for row in codes] == ['99202', '99203', '99204', '99205']
        result = {'available_codes': codes, 'price_range': {'mode': 'alternatives', 'lines': codes},
                  'payment_mode': 'cash'}
        cash_rows = [{'code': row['code'], 'cash_cents': 25000} for row in codes]
        api.practice_prices.apply(result, {'id': 'synthetic', 'filename': 'cash.docx',
            'effective_from': '2026-09-04', 'rows': cash_rows})
        assert result['cash_quote']['complete']
        assert result['cash_quote']['min_cents'] == result['cash_quote']['max_cents'] == 25000
        assert collection_guidance.build(result)['amount_cents'] == 25000
    assert visit_estimate.is_emg_visit({'reason': 'Had hand EMG; will bring records',
        'lines': [{'code': '95908', 'service_status': 'scheduled'}]})
    assert visit_estimate.is_emg_visit({'reason': 'Had hand EMG; repeat EMG today'})
    assert visit_estimate.is_emg_visit({'reason': 'Had symptoms and now EMG is scheduled'})


def test_saved_payer_response_is_scoped_and_never_cached(monkeypatch):
    session = {'patient_id': 'patient', 'share_manifest_id': '', 'practice_id': 'clinic', 'intake_id': 'intake', 'staff': {'id': 'staff', 'display_name': 'Clinician'}}
    monkeypatch.setattr(api, '_session', AsyncMock(return_value=session))
    case = {'source_mode': 'commercial_previsit', 'previsit': {'request_state': 'complete'}, 'previsit_raw_object_key': 'protected'}
    read_case = MagicMock(return_value=case)
    read_object = MagicMock(return_value=b'{"id":"payer-reference","benefitsInformation":[]}')
    monkeypatch.setattr(api.store, 'get_case', read_case)
    monkeypatch.setattr(api.object_store, 'get_object_bytes', read_object)
    result = asyncio.run(api.saved_payer_response('case', None))
    assert result.headers['Cache-Control'] == 'no-store'
    assert json.loads(result.body)['response']['id'] == 'payer-reference'
    assert read_case.call_args.kwargs == {'practice_id': 'clinic', 'intake_id': 'intake', 'staff_actor': {'id': 'staff', 'display_name': 'Clinician'}}
    read_object.reset_mock()
    read_case.return_value = None
    with pytest.raises(HTTPException) as missing:
        asyncio.run(api.saved_payer_response('foreign-case', None))
    assert missing.value.status_code == 404
    read_object.assert_not_called()
    for state in ['pending', 'indeterminate']:
        read_case.return_value = {**case, 'previsit': {'request_state': state}}
        with pytest.raises(HTTPException): asyncio.run(api.saved_payer_response('case', None))
    read_object.assert_not_called()
    read_case.return_value = {**case, 'previsit': {
        'request_state': 'indeterminate', 'requested_service_types': ['98', '73']}}
    linked_inquiry = asyncio.run(api.saved_payer_response('case', None))
    assert linked_inquiry.headers['Cache-Control'] == 'no-store'
    assert json.loads(linked_inquiry.body)['response']['id'] == 'payer-reference'


def test_shared_accumulator_with_office_and_injection_labels_is_not_discarded():
    raw = response('Former')
    del raw['benefitsInformation']
    common = {'coverageLevel': 'INDIVIDUAL', 'network': {'indicator': 'IN_NETWORK'}}
    raw['plans'] = [{'name': 'Example PPO', 'benefits': {
        'statuses': [{'status': 'ACTIVE', 'service': {'system': 'STC', 'value': '30'}}],
        'coPayment': [
            {**common, 'service': {'system': 'STC', 'value': 'BY'}, 'amount': '40', 'timePeriod': 'DAY', 'messages': ['INJECTIONS - PROFESSIONAL']},
            {**common, 'service': {'system': 'STC', 'value': '98'}, 'amount': '40', 'timePeriod': 'DAY', 'messages': ['OFFICE VISIT - PROFESSIONAL']}],
        'outOfPocket': [{**common, 'service': {'system': 'STC', 'value': '30'}, 'amount': '0', 'timePeriod': 'REMAINING',
            'messages': ['DIAGNOSTIC MEDICAL PROCEDURE - PROFESSIONAL;INJECTIONS - PROFESSIONAL;LABORATORY- PROFESSIONAL;OFFICE VISIT - PROFESSIONAL;SURGERY- PROFESSIONAL;XRAY - PROFESSIONAL']}]
    }}]
    benefits = api._previsit_benefits(raw, policy(), DAY)
    priced = visit_estimate.price_lines([{'id': 'office', 'code': '99203', 'units': 1}], [], benefits, {}, payload=raw, service_date=DAY)
    terms = priced['lines'][0]['benefits']
    assert terms['copay_cents'] == 4000 and terms['oop_remaining_cents'] == 0
    assert terms['resolved_service_type'] == '98'
    assert visit_estimate.planning_estimate(priced, benefits, benefits['identity']) is None
    confirmed = {**benefits, 'network_status': 'in_network'}  # Synthetic provider participation.
    assert visit_estimate.planning_estimate(priced, confirmed, benefits['identity'])['amount_cents'] == 0
    # Mentioning injections within an office benefit must not remove it either.
    raw['plans'][0]['benefits']['coPayment'][1]['messages'] = ['Office visit including injections']
    assert commercial.normalize_stedi_271(raw, '98', True, procedure_code='99203', service_date=DAY)['copay_cents'] == 4000

def test_saved_pelvis_mri_with_old_office_scope_reprices_from_protected_response(monkeypatch):
    result = {'payer': 'Blue Cross Blue Shield Tx',
              'benefits': {'network_status': 'in_network', 'network_source': 'clinic_product_roster'},
              'price_range': {'lines': [{'code': '72195', 'allowed_cents': None,
                                         'benefits': {'resolved_service_type': '98',
                                                      'coinsurance_percent': '20.0'}}]}}
    case = {'previsit_context': {'payer_id': 'QDTRP', 'source': {'payer_plan_bound': None}}}
    route = {'id': 'bcbs', 'display_name': 'Blue Cross Blue Shield Tx'}
    calls = []
    monkeypatch.setattr(saved_pricing.payer_fees, 'schedule_for_result', lambda _: None)
    monkeypatch.setattr(saved_pricing.group_contract_support, 'eligibility_route', lambda *_: None)
    monkeypatch.setattr(saved_pricing, '_reprice_saved_new_network', lambda *args: calls.append(args))
    saved_pricing.refresh_saved_network_pricing(result, case, 'synthetic-clinic', route,
                                                ('in_network', 'clinic_product_roster'))
    assert calls and calls[0][-1] == route

def test_unmodified_pelvis_mri_uses_published_bcbstx_reference_with_clinic_office_rate(monkeypatch):
    from app.api.routers.commercial_flow import commercial_previsit_rate_reference as rate_reference
    payer = {'id': 'bcbs', 'display_name': 'Blue Cross and Blue Shield of Texas',
             'stedi_payer_id': 'QDTRP', 'status': 'staff_guidance_enabled'}
    network = {'id': 'network', 'payer_connection_id': 'bcbs', 'status': 'verified',
               'billing_npi': '1111111111', 'rendering_npi': '2222222222',
               'location_id': 'office', 'place_of_service': '11', 'effective_from': '2026-01-01'}
    profile = {'payer_connection_id': 'bcbs', 'provider_network_id': 'network',
               'status': 'staff_guidance_enabled'}
    monkeypatch.setattr(api.commercial_store, 'list_connections', lambda *_: [payer])
    monkeypatch.setattr(api.commercial_store, 'list_networks', lambda *_: [network])
    monkeypatch.setattr(api.commercial_store, 'list_profiles', lambda *_: [profile])
    monkeypatch.setattr(api.commercial_store, 'matching_rates', lambda *_, **__: [
        {'code': '99203', 'modifier': '', 'allowed_cents': 10117,
         'source_reference': 'library:synthetic-fee-schedule'}])
    inputs = {'service_date': '2026-12-02', 'rendering_provider': {'npi': '2222222222'},
              'place_of_service': '11'}
    source = {'billing_provider': {'npi': '1111111111'}, 'location_id': 'office'}
    result = {'payer': 'Blue Cross Blue Shield Tx', 'codes': [
        {'id': 'office', 'code': '99203', 'units': 1},
        {'id': 'mri', 'code': '72195', 'units': 1}]}
    rate_reference._attach_temporary_blue_cross_rates(result, 'primary', inputs, source, result['payer'])
    reference = result['temporary_rate_reference']
    assert reference['complete'] is True
    assert [row['unit_reference_cents'] for row in reference['lines']] == [10117, 18964]
    assert reference['lines'][1]['source_reference'] == rate_reference.BCBSTX_2026_OTHER_CODES_SOURCE
    assert 'not Blue Cross Blue Shield Tx contracted allowances' in reference['message']
    result['codes'][1]['modifiers'] = ['26']
    rate_reference._attach_temporary_blue_cross_rates(result, 'primary', inputs, source, result['payer'])
    assert [row['code'] for row in result['temporary_rate_reference']['lines']] == ['99203']
