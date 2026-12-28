import asyncio
import json
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import BackgroundTasks, HTTPException
from app.api.routers import commercial_estimator as api
from app.insurance import stedi_discovery as discovery
from app.insurance import commercial, insurance_product
from test_visit_estimate import payload


@pytest.fixture(autouse=True)
def isolated_payer_connections(monkeypatch):
    """Recovery tests use synthetic cases and must not read a live practice DB."""
    monkeypatch.setenv('STEDI_PRACTICE_API_KEYS', '{}')
    with patch.object(api.commercial_store, 'list_connections', return_value=[]), \
         patch.object(api.commercial_store, 'list_cpt_requirements', return_value=[]):
        yield


def setup():
    patient = {'patient_first_name': 'Pat', 'patient_last_name': 'Example', 'patient_birth_date': '1980-01-01',
               'address': {'address1': '100 Test St', 'city': 'Austin', 'state': 'TX', 'postalCode': '78701'}}
    inputs = {'patient': patient, 'subscriber': {'firstName': 'Pat', 'lastName': 'Example', 'birthDate': '1980-01-01'},
              'member_id': 'old-id', 'relationship': '18', 'service_date': date.today().isoformat(),
              'lines': [], 'visit_type': 'new', 'place_of_service': '11'}
    source = {'appointment_id': 'visit', 'coverage_id': 'coverage', 'active_coverages': 1,
              'payer': 'Example Payer', 'plan': 'Choice'}
    session = {'practice_id': 'clinic', 'intake_id': 'intake', 'patient_id': 'patient', 'share_manifest_id': '',
               'staff': {'id': 'staff', 'display_name': 'Staff'}, 'intake': {'patient': {'given_name': 'Pat', 'family_name': 'Example', 'birth_date': '1980-01-01'}, 'fields': {}}}
    result = {'check_id': 'case', 'appointment_id': 'visit', 'service_date': inputs['service_date'],
              'codes': api._previsit_codes(inputs), 'issues': [], 'benefits': None,
              'eligibility_error': 'eligibility_rejected', 'eligibility_failure': {'codes': ['72']}}
    token = api._visit_context_token(inputs, source)
    result.update(context_token=token, available_codes=result['codes'])
    case = {'id': 'case', 'revision': 1, 'source_mode': 'commercial_previsit', 'previsit': {'request_state': 'rejected'},
            'previsit_raw_object_key': 'original-error', 'previsit_context': {'inputs': inputs, 'source': source, 'result': result, 'payer_id': 'payer', 'context_token': token},
            'previsit_discovery': {'request_state': 'pending', 'context_token': token, 'identity_binding': api._recovery_binding(inputs, source)}}
    provider = {'rendering_npi': '1234567890', 'rendering_first': 'Ada', 'rendering_last': 'Clinician'}
    item = {**payload(), 'planDateInformation': {'planBegin': inputs['service_date'].replace('-', '')},
            'subscriber': {'firstName': 'PAT', 'lastName': 'EXAMPLE', 'dateOfBirth': '19800101', 'memberId': 'new-id', 'address': patient['address']},
            'payer': {'name': 'Example Payer', 'payorIdentification': 'example'}}
    return case, session, provider, item


def test_expired_cigna_discovery_uses_only_the_clinic_cash_price():
    from app.api.routers.commercial_flow.commercial_previsit_benefits import project_expired_cigna_discovery
    from app.insurance import arrival_zero_default, collection_guidance, encounter_summary
    case, _, _, item = setup()
    context = case['previsit_context']
    context['payer_id'] = 'HGJLR'
    context['source']['payer'] = 'Cigna'
    inputs = context['inputs']
    inputs.update(service_date='2026-11-05', visit_type='established')
    item.update(payerId='62308', payer={'name': 'CHLIC'}, planDateInformation={'eligibilityEnd': '20260831'},
                benefitsInformation=[{'code': '6', 'serviceTypeCodes': ['30', '98']}])
    item['subscriber']['groupNumber'] = 'GROUP'
    other = deepcopy(item)
    other.update(payerId='87726', payer={'name': 'UnitedHealthcare'}, planDateInformation={})
    other['subscriber']['memberId'] = 'other'
    other['benefitsInformation'] = [*other['benefitsInformation'], {
        'code': 'R', 'name': 'Other or Additional Payor', 'benefitsRelatedEntities': [{
            'entityIdentifier': 'Insured or Subscriber', 'entityType': 'Person',
            'entityIdentification': 'MI', 'entityIdentificationValue': 'subscriber-reference'}]}]
    data = {'status': 'COMPLETE', 'coveragesFound': 2, 'items': [item, other]}
    saved = case['previsit_discovery']
    saved.update(request_state='complete', exhausted=True, outcome='review_needed', active_policy_count=0,
                 raw_candidate_count=2, raw_object_key='protected', checked_at='2026-11-04T12:00:00Z',
                 identity_binding=api._recovery_binding(inputs, context['source']),
                 candidates=discovery.candidates(data, inputs, context['source']))
    original = context['result']
    original.update(service_date=inputs['service_date'], payer='Cigna', payment_mode='insurance',
                    benefits={}, insurance_details={}, plan_details={}, nmct_fixed_office_copay_advance_enabled=True,
                    recovery=discovery.public_status(saved), codes=[{'code': '99214', 'id': 'office', 'units': 1}],
                    price_range={'cash_complete': True, 'cash_min_cents': 12000, 'cash_max_cents': 12000,
                                 'mode': 'services', 'lines': [{'id': 'office', 'code': '99214', 'units': 1,
                                                                'cash_cents': 12000, 'benefits': {}}]})
    result = deepcopy(original)
    with patch.object(api.object_store, 'get_object_bytes', return_value=json.dumps(data).encode()):
        project_expired_cigna_discovery(result, case)
    assert result['coverage_status'] == 'EXPIRED'
    assert result['insurance_details']['member_id'] == 'new-id'
    assert 'eligibility_failure' not in result
    review = {'payments': {'reference': 'synthetic', 'amount_cents': 2000}}
    guidance = arrival_zero_default.apply_booked(result, collection_guidance.build(result, review), review)
    assert result['payment_mode'] == 'cash'
    assert guidance['basis'] == 'practice_cash_price'
    assert guidance['amount_cents'] == 10000
    summary = encounter_summary.build({**result, 'collection_guidance': guidance}, review)
    assert summary['collect_today_cents'] == 10000
    assert not summary.get('integrity_error')
    for change in ({'benefitsInformation': [{'code': '1', 'serviceTypeCodes': ['30']}]},
                   {'benefitsInformation': [*other['benefitsInformation'], {'code': 'R', 'relatedEntities': [{'type': 'SECONDARY_PAYER'}]}]},
                   {'benefitsInformation': []}, {'subscriber': {**other['subscriber'], 'lastName': 'Different'}}):
        changed = {**data, 'items': [item, {**other, **change}]}
        result = deepcopy(original)
        with patch.object(api.object_store, 'get_object_bytes', return_value=json.dumps(changed).encode()):
            project_expired_cigna_discovery(result, case)
        assert result == original


def test_card_followup_requires_same_route_and_subscriber_identity():
    case, _, _, response = setup()
    inputs = case['previsit_context']['inputs']
    card = {'evidence_source': 'insurance_card',
            'subscriber': {'firstName': 'Pat', 'lastName': 'Example',
                           'dateOfBirth': '1980-01-01', 'memberId': 'CARD-123',
                           'groupNumber': 'GROUP-1'}}
    response.update(tradingPartnerServiceId='RMOUC',
                    subscriber={**response['subscriber'], 'memberId': 'CARD-123',
                                'groupNumber': 'GROUP-1'})
    assert discovery.card_followup_confirms(card, response, inputs, 'RMOUC')
    current_response = deepcopy(response)
    current_response.pop('tradingPartnerServiceId')
    current_response['payerId'] = 'PREHP'
    assert discovery.card_followup_confirms(card, current_response, inputs, 'RMOUC', 'PREHP')
    current_response['subscriber']['groupNumber'] = 'GROUP-1-0001'
    assert discovery.card_followup_confirms(card, current_response, inputs, 'RMOUC', 'PREHP')
    for field, value in [('memberId', 'OTHER'), ('lastName', 'Different'),
                         ('dateOfBirth', '19800102'), ('groupNumber', 'OTHER')]:
        changed = deepcopy(response)
        changed['subscriber'][field] = value
        assert not discovery.card_followup_confirms(card, changed, inputs, 'RMOUC')
    wrong_subgroup = deepcopy(current_response)
    wrong_subgroup['subscriber']['groupNumber'] = 'OTHER-0001'
    assert not discovery.card_followup_confirms(card, wrong_subgroup, inputs, 'RMOUC', 'PREHP')
    assert not discovery.card_followup_confirms(card, response, inputs, 'OTHER-ROUTE')
    assert not discovery.card_followup_confirms(card, current_response, inputs, 'RMOUC', 'OTHER-PAYER')
    assert not discovery.card_followup_confirms(card, current_response, inputs, 'RMOUC')


def test_verified_umr_choice_plus_requires_card_payer_and_scoped_clinic_roster():
    from app.api.routers.commercial_flow.commercial_previsit_pricing import _verified_umr_choice_plus
    result = {'payer': 'UMR', 'card_check': {'status': 'payer_verified',
        'umr_choice_plus_candidate': True, 'resolved_conflicts': ['group_number']},
        'insurance_details': {'group_number': 'NEWGROUP'}}
    benefits = {'active': True, 'service_date_matches': True,
        'identity': {'status': 'matched', 'binding': 'synthetic-binding', 'match_version': 2}}
    inputs = {'service_date': '2026-12-15', 'place_of_service': '11',
              'rendering_provider': {'npi': '1234567890'}}
    source = {'payer_plan_scope': {'group_number': 'NEWGROUP'},
        'payer_network_names': ['UNITEDHEALTHCARE CHOICE PLUS'], 'payer_plan_bound': True,
        'rendering_provider': {'npi': '1234567890'}, 'billing_provider': {'npi': '1234567890'},
        'location_id': 'synthetic-office'}
    response = {'payerId': '39026', 'provider': {'npi': '1234567890'}}
    with patch.object(api.commercial_store, 'matching_network_product', return_value={'product_name': 'Choice Plus'}):
        assert _verified_umr_choice_plus(result, benefits, 'primary', inputs, source, response)
        assert not _verified_umr_choice_plus(result, benefits, 'primary', inputs,
                                              {**source, 'payer_network_names': ['OTHER NETWORK']}, response)
        assert not _verified_umr_choice_plus(result, benefits, 'primary', inputs, source,
                                              {**response, 'payerId': 'OTHER'})
        assert not _verified_umr_choice_plus({**result, 'card_check': {'status': 'multiple_cards'}},
                                              benefits, 'primary', inputs, source, response)


def test_umr_choice_plus_specialist_benefit_outranks_generic_zero_copay():
    response = {'payerId': '39026', 'provider': {'npi': '1234567890'},
        'plans': [{'name': 'Medical', 'benefits': {
            'statuses': [{'service': {'system': 'STC', 'value': '98'},
                          'network': {'indicator': 'IN_NETWORK'}, 'status': 'ACTIVE'}],
            'coPayment': [
                {'service': {'system': 'STC', 'value': '98'},
                 'network': {'indicator': 'IN_NETWORK'}, 'amount': '0',
                 'coverageLevel': 'INDIVIDUAL'},
                {'service': {'system': 'STC', 'value': '98'},
                 'network': {'indicator': 'IN_NETWORK'}, 'amount': '40',
                 'coverageLevel': 'INDIVIDUAL', 'messages': ['SPECIALIST']}]}}]}
    benefits = commercial.normalize_stedi_271(
        response, '98', True, service_date='2026-12-15', office_visit=True,
        place_of_service='11', provider_npi='1234567890',
        provider_specialties=['Neurology'],
        office_service_types=['98', 'BQ', 'BY', '1'])
    assert benefits['active'] is True
    assert benefits['network_status'] == 'in_network'
    assert benefits['copay_cents'] == 4000
    assert benefits['copay_id'].endswith('coPayment[1]')


def test_recovered_route_replaces_stale_directory_payer_identity():
    case, session, _, item = setup()
    case['previsit_context']['result']['stedi_payer'] = {'name': 'UnitedHealthcare', 'id': 'old-route'}
    case['previsit_discovery']['eligibility_object_key'] = 'synthetic-protected-key'
    recovered = {'stediId': 'new-route', 'displayName': 'Example Payer'}
    with patch.object(api, '_case_benefits', return_value={}), \
         patch.object(api, '_finish_previsit') as finish, \
         patch.object(api, '_save', side_effect=lambda value, *_: value), \
         patch.object(api, '_recovery_event'):
        asyncio.run(api._accept_recovered_coverage(case, session, item, recovered, {}))
    result = finish.call_args.args[0]
    assert result['stedi_payer'] == {'name': 'Example Payer', 'id': 'new-route'}
    assert not api.commercial.is_united_healthcare_payer(result)


def test_discovery_identity_and_address_are_verified_before_adoption():
    case, _, provider, item = setup(); inputs = case['previsit_context']['inputs']
    assert discovery.request_body(inputs, provider)['encounter']['serviceTypeCodes'] == ['30']
    assert discovery.patient_matches(item, inputs)
    for field, value in [('dateOfBirth', '19800102'), ('firstName', 'Someone'), ('memberId', '')]:
        wrong = deepcopy(item); wrong['subscriber'][field] = value
        assert not discovery.patient_matches(wrong, inputs)
    wrong = deepcopy(item); wrong['subscriber']['address']['address1'] = '200 Other St'
    assert not discovery.patient_matches(wrong, inputs)
    assert not discovery.patient_matches({**item, 'dependent': {'firstName': 'Pat'}}, inputs)
    assert discovery.request_body({**inputs, 'relationship': '19'}, provider)
    assert not discovery.patient_address({'address': [{'state': 'TX', 'postalCode': '78701'}, {'state': 'NY', 'postalCode': '10001'}]})


def test_discovery_request_names_only_missing_patient_and_provider_fields():
    case, _, provider, _ = setup()
    inputs = deepcopy(case['previsit_context']['inputs'])
    inputs['patient']['patient_first_name'] = ''
    provider['rendering_npi'] = ''
    assert discovery.request_body(inputs, provider) is None
    assert discovery.missing_request_fields(inputs, provider) == [
        'patient first name', '10-digit rendering or billing NPI']


def test_discovery_uses_valid_billing_npi_when_rendering_npi_is_unusable():
    case, _, provider, _ = setup()
    provider.update(rendering_npi='invalid', billing_npi='0987654321')
    inputs = case['previsit_context']['inputs']
    assert discovery.missing_request_fields(inputs, provider) == []
    assert discovery.request_body(inputs, provider)['provider']['npi'] == '0987654321'


def test_discovery_returns_safe_dependent_candidate_for_staff_selection():
    case, _, _, item = setup(); inputs = case['previsit_context']['inputs']
    dependent = deepcopy(item)
    dependent['subscriber'] = {'firstName': 'Parent', 'lastName': 'Example', 'dateOfBirth': '19500101', 'memberId': 'family-id'}
    dependent['dependent'] = {'firstName': 'Pat', 'lastName': 'Example', 'dateOfBirth': '19800101', 'address': inputs['patient']['address']}
    rows = discovery.candidates({'items': [dependent]}, inputs)
    assert len(rows) == 1
    assert rows[0]['relationship'] == 'dependent'
    assert rows[0]['address_matches'] is True
    assert rows[0]['member_id'] == 'family-id'  # Authorized case response, never an audit event.


def test_dependent_uses_the_only_active_policy_and_collapses_identical_route_copies():
    case, _, _, item = setup()
    inputs = case['previsit_context']['inputs']
    source = case['previsit_context']['source']
    dependent = deepcopy(item)
    dependent['subscriber'] = {'firstName': 'Parent', 'lastName': 'Example', 'dateOfBirth': '19500101',
                               'memberId': 'family-id'}
    dependent['dependent'] = {'firstName': 'Pat', 'lastName': 'Example', 'dateOfBirth': '19800101',
                              'address': inputs['patient']['address'], 'relationToSubscriberCode': '19'}
    source['active_coverages'] = 0
    inputs['relationship'] = 'unknown'
    expired = deepcopy(dependent)
    expired['benefitsInformation'] = [{'code': '6', 'serviceTypeCodes': ['30']}]
    expired.pop('plans', None)
    items = [expired, dependent]
    rows = discovery.candidates({'items': items}, inputs, source)
    assert discovery.one_active_policy(rows, items)['index'] == 1
    duplicate = deepcopy(dependent)
    duplicate['payerId'] = 'alternate-route'
    duplicate['payer']['payorIdentification'] = 'alternate-route'
    items = [dependent, duplicate]
    rows = discovery.candidates({'items': items}, inputs, source)
    assert discovery.one_active_policy(rows, items) is not None
    assert rows[0]['policy_group_id'] == rows[1]['policy_group_id']
    assert [row['policy_response_count'] for row in rows] == [2, 2]
    duplicate['benefitsInformation'].append({'code': 'B', 'serviceTypeCodes': ['98'], 'benefitAmount': '50'})
    items = [dependent, duplicate]
    rows = discovery.candidates({'items': items}, inputs, source)
    assert discovery.one_active_policy(rows, items) is None
    duplicate = deepcopy(dependent)
    duplicate['payerId'] = 'alternate-route'
    duplicate['benefitsInformation'].append({'code': 'F', 'serviceTypeCodes': ['33'], 'benefitAmount': '25'})
    items = [dependent, duplicate]
    rows = discovery.candidates({'items': items}, inputs, source)
    assert discovery.one_active_policy(rows, items, ['98', '30']) is not None
    duplicate['benefitsInformation'].append({'code': 'B', 'serviceTypeCodes': ['98'], 'benefitAmount': '50'})
    rows = discovery.candidates({'items': items}, inputs, source)
    assert discovery.one_active_policy(rows, items, ['98', '30']) is None


def test_identical_inactive_routes_are_one_display_policy_without_hiding_different_evidence():
    case, _, _, item = setup()
    inputs = case['previsit_context']['inputs']
    source = case['previsit_context']['source']
    inactive = deepcopy(item)
    inactive['benefitsInformation'] = [{'code': '6', 'serviceTypeCodes': ['30']}]
    inactive.pop('plans', None)
    copy = deepcopy(inactive)
    copy['payerId'] = 'alternate-route'
    copy['payer']['payorIdentification'] = 'alternate-route'
    rows = discovery.candidates({'items': [inactive, copy]}, inputs, source)
    assert rows[0]['active_medical'] is False
    assert rows[0]['policy_group_id'] == rows[1]['policy_group_id']
    assert [row['policy_response_count'] for row in rows] == [2, 2]
    copy['benefitsInformation'].append({'code': 'B', 'serviceTypeCodes': ['98'], 'benefitAmount': '50'})
    changed = discovery.candidates({'items': [inactive, copy]}, inputs, source)
    assert changed[0]['policy_group_id'] != changed[1]['policy_group_id']


def test_distinct_active_policy_count_ignores_duplicate_routes_and_inactive_hits():
    case, _, _, item = setup()
    inputs = case['previsit_context']['inputs']
    duplicate = deepcopy(item)
    duplicate['payerId'] = 'alternate-route'
    duplicate['payer']['payorIdentification'] = 'alternate-route'
    other = deepcopy(item)
    other['subscriber']['memberId'] = 'another-policy'
    inactive = deepcopy(item)
    inactive['subscriber']['memberId'] = 'expired-policy'
    inactive['benefitsInformation'] = [{'code': '6', 'serviceTypeCodes': ['30']}]
    inactive.pop('plans', None)
    items = [item, duplicate, other, inactive]
    rows = discovery.candidates({'items': items}, inputs)
    assert discovery.active_policy_count(rows, items, ['98', '30']) == 2
    assert discovery.one_active_policy(rows, items, ['98', '30']) is None


def test_one_policy_with_conflicting_office_terms_needs_benefit_review_not_payer_order():
    case, _, _, item = setup()
    inputs = case['previsit_context']['inputs']
    duplicate = deepcopy(item)
    duplicate['payerId'] = 'alternate-route'
    duplicate['payer']['payorIdentification'] = 'alternate-route'
    duplicate['benefitsInformation'].append({'code': 'B', 'serviceTypeCodes': ['98'],
                                             'benefitAmount': '45'})
    items = [item, duplicate]
    rows = discovery.candidates({'items': items}, inputs)
    assert discovery.active_policy_count(rows, items, ['30', '98']) == 1
    assert discovery.active_policy_evidence_conflict(rows, items, ['30', '98'])
    assert discovery.one_active_policy(rows, items, ['30', '98']) is None
    assert not discovery.active_policy_evidence_conflict(rows, items, ['30'])
    assert discovery.one_active_policy(rows, items, ['30'])['source_indices'] == [0, 1]


def test_verified_copy_can_supply_one_policy_when_other_route_is_incomplete():
    case, _, _, item = setup()
    inputs = case['previsit_context']['inputs']
    complete = deepcopy(item)
    complete['subscriber']['memberId'] = inputs['member_id']
    incomplete = deepcopy(complete)
    incomplete['payer'].pop('payorIdentification')
    incomplete['benefitsInformation'] = [incomplete['benefitsInformation'][0],
                                         incomplete['benefitsInformation'][2]]
    items = [incomplete, complete]
    rows = discovery.candidates({'items': items}, inputs, case['previsit_context']['source'])
    assert rows[0]['verification_status'] != 'VERIFIED'
    assert rows[1]['verification_status'] == 'VERIFIED'
    assert discovery.active_policy_count(rows, items, ['30', '98']) == 1
    assert not discovery.active_policy_evidence_conflict(rows, items, ['30', '98'])
    chosen = discovery.one_active_policy(rows, items, ['30', '98'])
    assert chosen['index'] == 1
    assert chosen['source_indices'] == [0, 1]
    incomplete['subscriber'].pop('dateOfBirth')
    incomplete.pop('planDateInformation')
    rows = discovery.candidates({'items': items}, inputs, case['previsit_context']['source'])
    assert discovery.one_active_policy(rows, items, ['30', '98'])['index'] == 1
    incomplete['subscriber']['address'] = {'address1': '200 Other St', 'city': 'Austin',
                                            'state': 'TX', 'postalCode': '78701'}
    rows = discovery.candidates({'items': items}, inputs, case['previsit_context']['source'])
    assert discovery.one_active_policy(rows, items, ['30', '98']) is None


def test_active_bound_271_survives_inconclusive_saved_discovery_without_new_search():
    case, session, provider, item = setup()
    case['previsit']['request_state'] = 'complete'
    result = case['previsit_context']['result']
    result.pop('eligibility_error')
    result.pop('eligibility_failure')
    result.update(payment_mode='insurance', benefit_source='Stedi', checked_at=api._now(),
                  identity={'status': 'matched', 'binding': 'synthetic-binding', 'match_version': 2},
                  benefits={'active': True, 'service_date_matches': True, 'network_status': 'unknown',
                            'identity': {'status': 'matched', 'binding': 'synthetic-binding', 'match_version': 2}},
                  price_range={'complete': False, 'cash_complete': True,
                               'cash_min_cents': 25000, 'cash_max_cents': 25000, 'lines': []})
    case['previsit_discovery'].update(request_state='complete', outcome='review_needed',
                                      raw_object_key='saved', candidate_version=4,
                                      recovery_requested=True)
    tasks = BackgroundTasks()
    asyncio.run(api._start_previsit_recovery(case, session, provider, tasks))
    assert not tasks.tasks
    with patch.object(api.object_store, 'get_object_bytes', return_value=json.dumps(
            {'status': 'COMPLETE', 'coveragesFound': 0, 'items': []}).encode()), \
         patch.object(api, '_save', side_effect=lambda value, *_: value), \
         patch.object(api, '_recover_discovery', new=AsyncMock(side_effect=AssertionError('paid search'))):
        asyncio.run(api._reconcile_saved_discovery(case, session))
        asyncio.run(api._recover_previsit(case, session, provider))
    assert 'eligibility_failure' not in result
    public = api._previsit_result(case)
    assert public['benefits']['active'] is True
    assert public['coverage_status'] == 'VERIFIED'
    assert public['insurance_diagnosis']['eligibilityStatus'] == 'BENEFITS_VERIFIED'
    assert public['payment_mode'] == 'insurance'
    assert public['collection_guidance']['amount_cents'] is None
    assert public['payment_explanation']['sentence'] == (
        'No insured amount is ready because the exact plan and provider have no current clinic network link for this visit, '
        'so link the exact plan and rendering provider to the current clinic network agreement, then rerun the insured estimate.')


def test_unrelated_benefit_metadata_does_not_create_another_medical_policy():
    case, _, _, item = setup()
    inputs = case['previsit_context']['inputs']
    duplicate = deepcopy(item)
    duplicate['payerId'] = 'alternate-route'
    duplicate['benefitsInformation'].append({'code': 'F', 'serviceTypeCodes': ['33'],
                                             'benefitAmount': '25'})
    duplicate['meta'] = {'traceId': 'different-transport-trace'}
    items = [item, duplicate]
    rows = discovery.candidates({'items': items}, inputs)
    assert discovery.active_policy_count(rows, items, ['30', '98']) == 1
    selected = discovery.one_active_policy(rows, items, ['30', '98'])
    assert selected is not None
    assert selected['source_indices'] == [0, 1]


def test_same_member_with_conflicting_subscriber_identity_needs_review_not_cob():
    case, _, _, item = setup()
    duplicate = deepcopy(item)
    duplicate['payerId'] = 'alternate-route'
    duplicate['subscriber']['firstName'] = 'Different'
    items = [item, duplicate]
    rows = discovery.candidates({'items': items}, case['previsit_context']['inputs'])
    assert discovery.active_policy_count(rows, items, ['30', '98']) == 1
    assert discovery.active_policy_evidence_conflict(rows, items, ['30', '98'])
    assert discovery.one_active_policy(rows, items, ['30', '98']) is None


def test_automatic_payer_recovery_requires_same_active_ecw_policy():
    case, _, _, item = setup()
    inputs, source = case['previsit_context']['inputs'], case['previsit_context']['source']
    inputs['member_id'] = 'new-id'
    assert discovery.matches_ecw_policy(item, inputs, source)
    no_address = deepcopy(item)
    no_address['subscriber'].pop('address')
    assert discovery.matches_ecw_policy(no_address, inputs, source)
    assert not discovery.matches_ecw_policy(item, {**inputs, 'member_id': 'different'}, source)
    assert not discovery.matches_ecw_policy(item, inputs, {**source, 'active_coverages': 2})
    assert discovery.matches_ecw_policy(item, inputs, {**source, 'payer': 'UHC Medicare'})
    assert not discovery.matches_ecw_policy(item, inputs, {**source, 'payer_identifiers': ['different-payer']})
    assert discovery.matches_ecw_policy(item, inputs, {**source, 'payer_identifiers': ['example']})
    inactive = deepcopy(item)
    inactive['benefitsInformation'] = [{'code': '6', 'serviceTypeCodes': ['30']}]
    inactive.pop('plans', None)
    assert not discovery.matches_ecw_policy(inactive, inputs, source)
    expired = deepcopy(item)
    expired['planDateInformation'] = {'planEnd': '20200101'}
    assert not discovery.matches_ecw_policy(expired, inputs, source)


def test_discovery_recovers_missing_member_and_dependent_with_prior_address():
    case, _, provider, item = setup()
    inputs = case['previsit_context']['inputs']
    inputs.update(member_id=None, relationship='01')
    source = {'active_coverages': 0}
    inputs['patient']['previous_addresses'] = [inputs['patient']['address']]
    inputs['patient']['address'] = {'state': 'NY'}
    item['dependent'] = {**item['subscriber'], 'relationToSubscriberCode': '01'}
    item['subscriber'] = {'firstName': 'Spouse', 'lastName': 'Different', 'memberId': 'FAMILY-123'}
    inputs['subscriber'] = {'firstName': 'Spouse', 'lastName': 'Different', 'birthDate': '1982-02-02'}
    request = discovery.request_body(inputs, provider)
    assert request['subscriber']['firstName'] == 'Spouse'
    assert request['dependent']['firstName'] == 'Pat'
    assert discovery.automatic_match(item, inputs, source)
    coverage = api._discovered_coverage(inputs, source, item)
    assert coverage['relationship'] == '01'
    assert coverage['subscriber_birth_date'] is None
    coverage.pop('subscriber_birth_date')
    body = api.stedi_request_body({'stedi_payer_id': 'EXAMPLE'}, provider, coverage, inputs['service_date'], '98')
    assert 'dateOfBirth' not in body['subscriber']
    assert body['dependent']['dateOfBirth'] == '1980-01-01'
    item['dependent']['dateOfBirth'] = '19800102'
    assert not discovery.automatic_match(item, inputs, source)


def test_confirmed_third_ecw_prior_address_can_verify_discovery_candidate():
    case, _, _, original = setup()
    inputs = deepcopy(case['previsit_context']['inputs'])
    item = deepcopy(original)
    item['subscriber']['address']['address1'] = '300 Prior St'
    inputs['patient']['previous_addresses'] = discovery.previous_addresses({'address': [
        {'use': 'old', 'line': [f'{number} Prior St'], 'city': 'Austin', 'state': 'TX',
         'postalCode': '78701'} for number in (100, 200, 300)]})

    candidate = discovery.candidates({'items': [item]}, inputs, case['previsit_context']['source'])[0]
    assert len(inputs['patient']['previous_addresses']) == 3
    assert candidate['verification_status'] == 'VERIFIED'
    assert candidate['address_matches'] is True


def test_partial_address_and_medical_coverage_are_not_discarded_or_invented():
    assert discovery.patient_address({'address': [{'state': 'TX'}]}) == {'state': 'TX'}
    case, _, _, item = setup()
    inputs = case['previsit_context']['inputs']
    for row in item['benefitsInformation']:
        row['serviceTypeCodes'] = ['35']
    assert not discovery.active_medical(item, inputs)


@pytest.mark.parametrize('layout', ['plans', 'benefitsInformation'])
def test_active_part_d_plan_does_not_become_office_medical_coverage(layout):
    item = {'payer': {'name': 'Wellcare'}, 'subscriber': {
        'dates': {'plan': {'start': '2026-01-01', 'end': '2026-12-31'}}}}
    if layout == 'plans':
        item['plans'] = [{'name': 'Value Script (PDP) (S4802155000)', 'benefits': {'statuses': [
            {'service': {'system': 'STC', 'value': code}, 'status': 'ACTIVE',
             'planCoverageDescription': 'Health Benefit Plan Coverage'} for code in ('30', '98')]}}]
    else:
        item['benefitsInformation'] = [{'code': '1', 'serviceTypeCodes': [code],
            'planCoverageDescription': 'Value Script (PDP) (S4802155000)'} for code in ('30', '98')]
    inputs = {'service_date': '2026-11-16'}
    details = commercial.plan_details(item)
    assert details['names'] == []
    assert details['supplementary_names'] == ['Value Script (PDP) (S4802155000)']
    assert insurance_product.classify(details['supplementary_names']) == 'supplementary'
    assert commercial.normalize_stedi_271(item, '98', False,
                                           service_date=inputs['service_date'])['active'] is not True
    assert not discovery.active_medical(item, inputs)


def test_medicare_advantage_with_drug_benefit_remains_medical():
    name = 'Medicare Advantage PPO with Part D'
    item = {'plans': [{'name': name, 'benefits': {'statuses': [
        {'service': {'system': 'STC', 'value': '30'}, 'status': 'ACTIVE'}]}}]}
    assert commercial.plan_details(item)['names'] == [name]
    assert insurance_product.classify([name]) == 'medicare_advantage_other'


def test_card_identity_hints_require_named_patient_or_known_subscriber():
    case, _, _, _ = setup()
    inputs = case['previsit_context']['inputs']
    fields = {'member_name': 'Pat Example', 'member_id': 'CARD-123', 'payer': 'Example Payer', 'group_number': 'GROUP'}
    item = discovery.card_candidate(fields, inputs)
    assert item['subscriber']['memberId'] == 'CARD-123'
    assert item['subscriber']['groupNumber'] == 'GROUP'
    assert not discovery.active_medical(item, inputs)
    assert not discovery.card_candidate({**fields, 'member_name': 'Another Person'}, inputs)
    assert not discovery.card_candidate({**fields, 'birth_date': '1981-01-01'}, inputs)


def test_card_middle_initial_is_kept_as_evidence_but_matches_patient_name():
    case, _, _, _ = setup()
    inputs = case['previsit_context']['inputs']
    fields = {'member_name': 'PAT Q EXAMPLE', 'member_id': 'CARD-123', 'payer': 'Humana'}
    assert discovery.card_candidate(fields, inputs)
    assert not discovery.card_candidate({**fields, 'member_name': 'PAT Q OTHER'}, inputs)
    assert not discovery.card_candidate({**fields, 'member_name': 'PAT OTHER EXAMPLE'}, inputs)


def test_known_route_demographic_request_never_fabricates_member_id():
    case, _, provider, _ = setup()
    inputs, source = case['previsit_context']['inputs'], case['previsit_context']['source']
    inputs['member_id'] = None
    coverage = api._coverage_snapshot(inputs, source)
    body = api.stedi_request_body({'stedi_payer_id': 'EXAMPLE'}, provider, coverage, inputs['service_date'], '98', allow_demographic=True)
    assert 'memberId' not in body['subscriber']
    assert body['subscriber']['dateOfBirth'] == '1980-01-01'


def test_completed_recovery_falls_back_to_cash_without_inventing_price_or_coverage():
    case, _, _, _ = setup()
    case['previsit_context']['result'].update(eligibility_error='payer_routing_unresolved',
        payment_mode='insurance', cash_quote={'complete': True})
    case['previsit_discovery'].update(request_state='complete', outcome='no_match')
    result = api._previsit_result(case)
    assert result['payment_mode'] == 'cash'
    assert result['coverage_status'] == 'NOT_FOUND'
    assert result['collection_guidance']['amount_cents'] is None
    assert result['collection_guidance']['status'] == 'cash_price_missing'
    case['previsit_context']['result']['price_range'] = {'cash_complete': True, 'cash_min_cents': 16000, 'cash_max_cents': 16000}
    assert api._previsit_result(case)['collection_guidance']['amount_cents'] == 16000
    case['visit_review'] = {'payment_mode': 'insurance'}
    assert api._previsit_result(case)['payment_mode'] == 'insurance'
    case['visit_review'] = {'payment_mode': 'cash'}
    chosen_cash = api._previsit_result(case)
    assert chosen_cash['payment_mode'] == 'cash'
    assert 'cash_fallback' not in chosen_cash
    case.pop('visit_review')
    case['previsit_discovery']['request_state'] = 'pending'
    assert api._previsit_result(case)['payment_mode'] == 'insurance'
    case['previsit_discovery']['request_state'] = 'complete'
    case['previsit_context']['result']['cash_quote']['complete'] = False
    assert api._previsit_result(case)['payment_mode'] == 'cash'


def test_united_healthcare_missing_insured_price_does_not_switch_to_cash():
    case, _, _, _ = setup()
    case['previsit_context']['result'].update(payer='United Healthcare', payment_mode='insurance',
        benefits={'active': True, 'service_date_matches': True, 'network_status': 'unknown',
                  'identity': {'status': 'matched', 'binding': 'synthetic-current-binding', 'match_version': 2}},
        price_range={'lines': [{'code': '99203', 'calculation': None}]},
        issues=['Clinic pricing: no single approved plan and provider contract is linked to this Stedi payer.'])
    case['previsit_discovery'].update(request_state='complete', outcome='no_match',
        reason_code='no_coverage_found', exhausted=True)
    result = api._previsit_result(case)
    assert result['payment_mode'] == 'insurance'
    assert 'cash_fallback' not in result
    assert result['collection_guidance']['amount_cents'] is None
    assert result['payment_explanation']['reason_code'] == 'clinic_contract_missing'
    assert 'clinic pricing is not linked to this plan and provider' in result['payment_explanation']['sentence']
    assert not any('Contact your insurer to confirm the member ID' in action
                   for action in result['collection_guidance']['patient_actions'])


class RecoveryTest(IsolatedAsyncioTestCase):
    async def test_presbyterian_card_recovers_when_ecw_lists_aetna_network(self):
        from app.api.routers import staff
        from app.insurance import v1_sources
        case, session, provider, response = setup()
        inputs, source = case['previsit_context']['inputs'], case['previsit_context']['source']
        inputs.update(member_id='CARD-123', group_number='GROUP-1', service_date='2026-11-24',
                      visit_type='follow_up')
        source.update(_patient_id='synthetic-patient', payer='Aetna')
        case['previsit_discovery']['identity_binding'] = api._recovery_binding(inputs, source)
        fields = {'member_name': 'Pat Example', 'member_id': 'CARD-123',
                  'group_number': 'GROUP-1', 'payer': 'Presbyterian Health Plan'}
        case['previsit_context']['result']['card_check'] = api._compare_card_hints(
            {'status': 'read', 'count': 1, 'fields': fields}, inputs.copy(), source)
        assert case['previsit_context']['result']['card_check']['alternative_supported'] is True
        response.update(payerId='PREHP',
                        payer={'name': 'Presbyterian Health Plan'},
                        subscriber={**response['subscriber'], 'memberId': 'CARD-123',
                                    'groupNumber': 'GROUP-1-0001'},
                        planDateInformation={'planBegin': '20260101', 'planEnd': '20261231'})
        response.pop('tradingPartnerServiceId', None)
        client = MagicMock(); client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)
        client.post = AsyncMock(return_value=httpx.Response(200, json=response))
        with patch.object(api.staff_store, 'patient_card_intakes', return_value=[]), \
             patch.object(api.ecw_backend, 'insurance_cards', AsyncMock(return_value=[{'id': 'card:0', '_content': b'synthetic'}])), \
             patch.object(staff, 'inspect_file', return_value=('image/png', 1)), \
             patch.object(v1_sources, 'read_card_fields', return_value=(fields, {}, [1])), \
             patch.object(api.httpx, 'AsyncClient', return_value=client), \
             patch.object(api.stedi_payers, 'search_payer', AsyncMock(return_value={'stediId': 'RMOUC', 'primaryPayerId': 'PREHP', 'displayName': 'Presbyterian Health Plan (Commercial)'})) as payer_lookup, \
             patch.object(api.object_store, 'put_staff_document', return_value='protected'), \
             patch.object(api, '_save', side_effect=lambda value, *_: value):
            await api._recover_previsit(case, session, provider)
        assert client.post.await_count == 1
        assert payer_lookup.await_args.args[0] == 'Presbyterian Health Plan'
        assert client.post.call_args.kwargs['json']['subscriber']['memberId'] == 'CARD-123'
        assert case['previsit_discovery']['outcome'] == 'recovered'
        result = api._previsit_result(case)
        assert result['coverage_status'] == 'VERIFIED'
        assert result['payment_mode'] == 'insurance'
        assert result['card_check']['status'] == 'payer_verified'
        assert result['card_check']['conflicts'] == []
        assert result['card_check']['payer_comparison'] == {
            'ecw': 'Aetna', 'card': 'Presbyterian Health Plan'}
        assert result.get('eligibility_failure') is None
        assert result['stedi_payer']['id'] == 'RMOUC'

    async def test_cigna_card_recovers_active_policy_when_ecw_selected_another(self):
        from app.api.routers import staff
        from app.insurance import v1_sources
        case, session, provider, response = setup()
        inputs, source = case['previsit_context']['inputs'], case['previsit_context']['source']
        inputs.update(group_number='OLD-GROUP', service_date='2026-11-09', reason='Migraine')
        source.update(_patient_id='synthetic-patient', payer='Cigna', active_coverages=2)
        case['previsit_discovery']['identity_binding'] = api._recovery_binding(inputs, source)
        fields = {'member_name': 'Pat Example', 'member_id': 'NEW-ID',
                  'group_number': 'NEW-GROUP', 'payer': 'Cigna'}
        case['previsit_context']['result']['card_check'] = api._compare_card_hints(
            {'status': 'read', 'count': 1, 'fields': fields}, inputs.copy(), source)
        response.update(tradingPartnerServiceId='HGJLR', payer={'name': 'CHLIC'},
                        subscriber={**response['subscriber'], 'memberId': 'NEW-ID',
                                    'groupNumber': 'NEW-GROUP'},
                        planDateInformation={'planBegin': '20260101', 'planEnd': '20261231'})
        client = MagicMock(); client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)
        client.post = AsyncMock(return_value=httpx.Response(200, json=response))
        with patch.object(api.staff_store, 'patient_card_intakes', return_value=[]), \
             patch.object(api.ecw_backend, 'insurance_cards', AsyncMock(return_value=[{'id': 'card:0', '_content': b'synthetic'}])), \
             patch.object(staff, 'inspect_file', return_value=('image/png', 1)), \
             patch.object(v1_sources, 'read_card_fields', return_value=(fields, {}, [1])), \
             patch.object(api.httpx, 'AsyncClient', return_value=client), \
             patch.object(api.stedi_payers, 'search_payer', AsyncMock(return_value={'stediId': 'HGJLR', 'displayName': 'Cigna'})), \
             patch.object(api.object_store, 'put_staff_document', return_value='protected'), \
             patch.object(api, '_save', side_effect=lambda value, *_: value):
            await api._recover_previsit(case, session, provider)
        assert client.post.await_count == 1
        request = client.post.call_args.kwargs['json']
        assert request['subscriber']['memberId'] == 'NEW-ID'
        assert [service['value'] for service in request['encounter']['services']] == ['98', '30']
        assert case['previsit_discovery']['outcome'] == 'recovered'
        result = api._previsit_result(case)
        assert result['coverage_status'] == 'VERIFIED'
        assert result['payment_mode'] == 'insurance'
        assert result['insurance_details']['member_id'] == 'NEW-ID'
        assert result['insurance_details']['group_number'] == 'NEW-GROUP'
        assert result['benefits']['active'] is True

    async def test_card_ocr_recovers_missing_policy_but_missing_rates_never_invent_price(self):
        from app.api.routers import staff
        from app.insurance import v1_sources
        case, session, provider, item = setup()
        inputs, source = case['previsit_context']['inputs'], case['previsit_context']['source']
        inputs.update(member_id=None, relationship=None, subscriber={})
        source.update(_patient_id='synthetic', active_coverages=0, coverage_id='', payer=None)
        case['previsit_context']['payer_id'] = None
        case['previsit_discovery']['identity_binding'] = api._recovery_binding(inputs, source)
        item['subscriber']['memberId'] = 'CARD-123'
        client = MagicMock(); client.__aenter__ = AsyncMock(return_value=client); client.__aexit__ = AsyncMock(return_value=None)
        client.post = AsyncMock(return_value=httpx.Response(200, json=item))
        with patch.object(api.staff_store, 'patient_card_intakes', return_value=[]), \
             patch.object(api.ecw_backend, 'insurance_cards', AsyncMock(return_value=[{'id': 'card:0', '_content': b'synthetic'}])) as card_reader, \
             patch.object(staff, 'inspect_file', return_value=('image/png', 1)), \
             patch.object(v1_sources, 'read_card_fields', return_value=({'member_name': 'Pat Example', 'member_id': 'CARD-123', 'payer': 'Example Payer'}, {}, [1])), \
             patch.object(api.httpx, 'AsyncClient', return_value=client), \
             patch.object(api.stedi_payers, 'search_payer', AsyncMock(return_value={'stediId': 'EXAMPLE'})), \
             patch.object(api.commercial_store, 'list_connections', return_value=[]), \
             patch.object(api.object_store, 'put_staff_document', return_value='protected'), \
             patch.object(api, '_save', side_effect=lambda value, *_: value), \
             patch.object(api, '_recovery_event') as audit:
            await api._recover_previsit(case, session, provider)
        card_reader.assert_awaited_once_with('synthetic', include_bytes=True)
        assert client.post.await_count == 1  # Eligibility from card; no discovery submission.
        assert client.post.call_args.args[0] != discovery.URL
        result = api._previsit_result(case)
        assert result['coverage_status'] == 'VERIFIED'
        assert result['insurance_details']['member_id'] == 'CARD-123'
        assert result['collection_guidance']['amount_cents'] is None
        assert any(call.args[2:4] == ('card_download', 'complete') for call in audit.call_args_list)
        assert any(call.args[2:4] == ('card_ocr', 'complete') for call in audit.call_args_list)

    async def test_saved_empty_upstream_result_is_terminal_without_repeating_requests(self):
        case, session, provider, _ = setup()
        inputs, source = case['previsit_context']['inputs'], case['previsit_context']['source']
        inputs.update(member_id=None, subscriber={}, relationship=None)
        source.update(active_coverages=0, coverage_id='', payer=None)
        case['previsit_context']['payer_id'] = None
        case['previsit_discovery'].update(raw_object_key='saved', identity_binding=api._recovery_binding(inputs, source))
        client = MagicMock(); client.__aenter__ = AsyncMock(return_value=client); client.__aexit__ = AsyncMock(return_value=None)
        client.post = AsyncMock(); client.get = AsyncMock()
        with patch.object(api.httpx, 'AsyncClient', return_value=client), \
             patch.object(api.object_store, 'get_object_bytes', return_value=json.dumps(
                 {'status': 'COMPLETE', 'coveragesFound': 0, 'items': []}).encode()), \
             patch.object(api.object_store, 'put_staff_document', return_value='protected'), \
             patch.object(api, '_save', side_effect=lambda value, *_: value), \
             patch.object(api, '_recovery_event') as audit:
            await api._recover_previsit(case, session, provider)
            result = api._previsit_result(case)
            tasks = BackgroundTasks()
            await api._start_previsit_recovery(case, session, provider, tasks)
        client.post.assert_not_called(); client.get.assert_not_called()
        assert not tasks.tasks
        assert result['recovery']['state'] == 'complete'
        assert result['coverage_status'] == 'NOT_FOUND'
        assert result['benefits'] is None and result['collection_guidance']['amount_cents'] is None
        reasons = [call.kwargs.get('reason') for call in audit.call_args_list]
        assert 'saved_response' in reasons and 'upstream_no_policies' in reasons
        assert 'no_upstream_candidates' in reasons

    async def test_filtered_candidates_are_review_required_and_audited_separately(self):
        _, _, _, item = setup()
        item['subscriber']['dateOfBirth'] = '19990101'
        with patch.object(api, '_recovery_event') as audit:
            case, client, _ = await self.exercise({'status': 'COMPLETE', 'coveragesFound': 1, 'items': [item]})
        assert case['previsit_discovery']['outcome'] == 'review_needed'
        assert discovery.public_status(case['previsit_discovery'])['coverage_status'] == 'REVIEW_REQUIRED'
        assert client.post.await_count == 1
        counts = {call.args[2]: call.kwargs.get('count') for call in audit.call_args_list}
        assert counts['discovery_result'] == 1 and counts['candidate_filter'] == 1
        assert case['previsit_discovery']['candidates'][0]['verification_status'] == 'REVIEW_REQUIRED'
        assert 'PATIENT_DOB_MISMATCH' in case['previsit_discovery']['candidates'][0]['reason_codes']

    def test_terminal_and_legacy_statuses_never_claim_a_search_is_running(self):
        for record in [
            {'request_state': 'complete', 'outcome': 'not_available'},
            {'request_state': 'complete'},
            {'request_state': 'not_requested'},
            {'request_state': 'rejected', 'outcome': 'rejected'},
            {'request_state': 'complete', 'outcome': 'no_match', 'coverage_count': 2},
        ]:
            result = discovery.public_status(record)
            assert 'Searching Stedi' not in result['message']
            assert 'unverified' not in result['message'].lower()
            assert result['coverage_status'] == 'REVIEW_REQUIRED'
        assert discovery.public_status({'request_state': 'pending', 'outcome': 'no_match'})['coverage_status'] == 'REVIEW_REQUIRED'

    async def test_selected_ecw_route_can_recover_member_id_without_discovery_policy(self):
        case, session, provider, item = setup()
        case['previsit_context']['inputs']['member_id'] = None
        recovery = case['previsit_discovery']
        route = {'stediId': 'route-two', 'displayName': 'Example Payer'}
        recovery.update(route_source='ecw', payer_routes=[route])
        with patch.object(api, '_post_stedi_eligibility', AsyncMock(return_value=(httpx.Response(200), item, None))) as submit, \
             patch.object(api, '_save', side_effect=lambda value, *_: value), \
             patch.object(api.object_store, 'put_staff_document', return_value='protected'), \
             patch.object(api.commercial_store, 'list_connections', return_value=[]):
            await api._recheck_discovery_candidate(case, session, provider, selected_route=route)
        sent = submit.call_args.args[2]
        assert sent['payerId'] == 'route-two' and 'memberId' not in sent['subscriber']
        assert recovery['outcome'] == 'recovered'
        assert recovery['verified_coverage']['member_id'] == 'new-id'
        result = api._previsit_result(case)
        assert result['insurance_details']['member_id'] == 'new-id'
        assert result['insurance_details']['ecw_member_id'] is None

    async def test_payer_route_requires_saved_candidate_and_revision(self):
        case, session, provider, _ = setup()
        recovery = case['previsit_discovery']
        recovery.update(request_state='complete', outcome='no_match', route_source='ecw',
                        payer_routes=[{'stediId': 'route-one', 'displayName': 'Example Payer'}])
        case['previsit_context']['source']['rendering_provider'] = {'npi': provider['rendering_npi'], 'first_name': 'Ada', 'last_name': 'Clinician'}
        value = {'route_id': 'route-one', 'revision': case['revision'], 'context_token': case['previsit_context']['context_token']}
        with patch.object(api, '_session', AsyncMock(return_value=session)), \
             patch.object(api.store, 'get_case', return_value=case), \
             patch.object(api, '_save', side_effect=lambda value, *_: value):
            for changed, status in [({'route_id': 'arbitrary'}, 422), ({'revision': 0}, 409)]:
                with self.assertRaises(HTTPException) as caught:
                    await api.select_payer_route('case', api.PayerRouteInput(**{**value, **changed}), None, BackgroundTasks())
                assert caught.exception.status_code == status
            tasks = BackgroundTasks()
            result = await api.select_payer_route('case', api.PayerRouteInput(**value), None, tasks)
            assert len(tasks.tasks) == 1 and result['recovery']['state'] == 'pending'
            with self.assertRaises(HTTPException) as caught:
                await api.select_payer_route('case', api.PayerRouteInput(**value), None, BackgroundTasks())
            assert caught.exception.status_code == 409

    @patch('app.insurance.cpt_suggester.boto3.client', side_effect=RuntimeError('offline synthetic test'))
    async def test_missing_policy_recovers_to_contracted_price(self, _offline_planner):
        case, session, provider, item = setup()
        inputs, source = case['previsit_context']['inputs'], case['previsit_context']['source']
        inputs['member_id'] = None
        source.update(active_coverages=0, coverage_id='', payer=None, plan=None)
        case['previsit_context']['payer_id'] = None
        case['previsit_discovery']['identity_binding'] = api._recovery_binding(inputs, source)
        client = MagicMock(); client.__aenter__ = AsyncMock(return_value=client); client.__aexit__ = AsyncMock(return_value=None)
        client.post = AsyncMock(side_effect=[httpx.Response(200, json={'status': 'COMPLETE', 'coveragesFound': 1, 'items': [item]}),
                                              httpx.Response(200, json=item)])
        connection = {'id': 'connection', 'stedi_payer_id': 'EXAMPLE', 'status': 'staff_guidance_enabled'}
        network = {'plan_matcher': 'Choice', 'network_name': 'Synthetic contracted network',
                   'evidence_reference': 'library:synthetic-contract'}
        profile = {'rules': {'cost_share': 'coinsurance'}}
        def rates(*args):
            return [{'code': '99203', 'allowed_cents': 10000, 'source_reference': 'Synthetic contract'}]
        with patch.object(api.httpx, 'AsyncClient', return_value=client), \
             patch.object(api, '_save', side_effect=lambda value, *_: value), \
             patch.object(api.object_store, 'put_staff_document', return_value='protected'), \
             patch.object(api.stedi_payers, 'search_payer', AsyncMock(return_value={'stediId': 'EXAMPLE', 'displayName': 'Example Payer'})), \
             patch.object(api.commercial_store, 'list_connections', return_value=[connection]), \
             patch.object(api, '_previsit_practice_path', return_value=(connection, network, profile)), \
             patch.object(api, '_network_contract_evidence', return_value={'document_id': 'synthetic-contract'}), \
             patch.object(api.commercial_store, 'matching_rates', side_effect=rates):
            await api._recover_previsit(case, session, provider)
        result = api._previsit_result(case)
        assert result['coverage_status'] == 'VERIFIED'
        assert next(row for row in result['price_range']['lines'] if row['code'] == '99203')['allowed_cents'] == 10000
        assert result['collection_guidance']['amount_cents'] is None  # E/M level is not selected yet.
        assert client.post.await_count == 2

    async def test_completed_no_match_retries_only_a_distinct_recorded_address(self):
        case, session, provider, _ = setup()
        patient = case['previsit_context']['inputs']['patient']
        patient['previous_addresses'] = [patient['address'],
            {'address1': '200 Prior St', 'city': 'Dallas', 'state': 'TX', 'postalCode': '75001'},
            {'address1': '300 Later St', 'city': 'Houston', 'state': 'TX', 'postalCode': '77001'}]
        client = MagicMock(); client.__aenter__ = AsyncMock(return_value=client); client.__aexit__ = AsyncMock(return_value=None)
        client.post = AsyncMock(return_value=httpx.Response(200, json={'status': 'COMPLETE', 'coveragesFound': 0, 'items': []}))
        revision = case['revision']
        def save(value, *_):
            nonlocal revision
            assert value['revision'] == revision
            revision += 1
            return {**value, 'revision': revision}
        with patch.object(api.httpx, 'AsyncClient', return_value=client), \
             patch.object(api, '_save', side_effect=save), \
             patch.object(api.object_store, 'put_staff_document', return_value='protected'):
            await api._recover_previsit(case, session, provider)
        assert client.post.await_count == 2
        assert client.post.call_args.kwargs['json']['subscriber']['address']['address1'] == '200 Prior St'
        assert len(case['previsit_discovery']['attempts']) == 2
        assert case['previsit_discovery']['outcome'] == 'no_match'

    async def test_card_ocr_runs_before_discovery_and_rejection_continues_recovery(self):
        from app.api.routers import staff
        from app.insurance import v1_sources
        case, session, provider, _ = setup()
        case['previsit_context']['source']['_patient_id'] = 'synthetic-patient'
        client = MagicMock(); client.__aenter__ = AsyncMock(return_value=client); client.__aexit__ = AsyncMock(return_value=None)
        client.post = AsyncMock(side_effect=[httpx.Response(200, json={'errors': [{'code': '75'}]}),
            httpx.Response(200, json={'status': 'COMPLETE', 'items': [], 'coveragesFound': 0})])
        fields = {'member_name': 'Pat Example', 'member_id': 'CARD-123', 'payer': 'Example Payer'}
        revision = case['revision']
        def save(value, *_):
            nonlocal revision
            assert value['revision'] == revision
            revision += 1
            return {**value, 'revision': revision}
        with patch.object(api.staff_store, 'patient_card_intakes', return_value=[]), \
             patch.object(api.ecw_backend, 'insurance_cards', AsyncMock(return_value=[{'id': 'card:0', '_content': b'synthetic'}])), \
             patch.object(staff, 'inspect_file', return_value=('image/png', 1)), \
             patch.object(v1_sources, 'read_card_fields', return_value=(fields, {}, [1])), \
             patch.object(api.httpx, 'AsyncClient', return_value=client), \
             patch.object(api.stedi_payers, 'search_payer', AsyncMock(return_value={'stediId': 'EXAMPLE'})), \
             patch.object(api.object_store, 'put_staff_document', return_value='protected'), \
             patch.object(api, '_save', side_effect=save):
            await api._recover_previsit(case, session, provider)
        assert client.post.await_count == 2
        assert client.post.call_args_list[0].kwargs['json']['subscriber']['memberId'] == 'CARD-123'
        assert 'memberId' not in client.post.call_args_list[1].kwargs['json']['subscriber']
        assert case['previsit_discovery']['card_status'] == 'read_no_verified_policy'
        assert case['previsit_discovery']['outcome'] == 'no_match'

    async def test_duplicate_final_address_does_not_leave_recovery_pending(self):
        case, session, provider, _ = setup()
        patient = case['previsit_context']['inputs']['patient']
        patient['previous_addresses'] = [patient['address']]
        client = MagicMock(); client.__aenter__ = AsyncMock(return_value=client); client.__aexit__ = AsyncMock(return_value=None)
        client.post = AsyncMock(return_value=httpx.Response(200, json={'status': 'COMPLETE', 'items': []}))
        with patch.object(api.httpx, 'AsyncClient', return_value=client), \
             patch.object(api, '_save', side_effect=lambda value, *_: value), \
             patch.object(api.object_store, 'put_staff_document', return_value='protected'):
            await api._recover_previsit(case, session, provider)
        assert client.post.await_count == 1
        assert case['previsit_discovery']['request_state'] == 'complete'
        assert case['previsit_discovery']['outcome'] == 'no_match'

    async def test_cards_from_separate_intakes_are_not_combined(self):
        from app.insurance import v1_sources
        case, session, provider, _ = setup()
        case['previsit_context']['source']['_patient_id'] = 'synthetic-patient'
        intakes = [{'documents': [{'object_key': key}]} for key in ('card-one', 'card-two')]
        with patch.object(api.staff_store, 'patient_card_intakes', return_value=intakes), \
             patch.object(api.ecw_backend, 'insurance_cards', AsyncMock(return_value=[])), \
             patch.object(api.object_store, 'get_object_bytes', side_effect=[b'one', b'two']) as download, \
             patch.object(v1_sources, 'read_card_fields') as ocr, \
             patch.object(api, '_save', side_effect=lambda value, *_: value):
            assert not await api._recover_card(case, session, provider)
        assert download.call_count == 2
        ocr.assert_not_called()
        assert case['previsit_discovery']['card_status'] == 'multiple_cards'

    async def test_visit_selects_newest_matching_card_without_combining_uploads(self):
        from app.api.routers import staff
        from app.api.routers.commercial_flow.commercial_previsit_card_hints import select_visit_card
        from app.insurance import v1_sources
        case, session, _, _ = setup()
        context = case['previsit_context']
        inputs, source = context['inputs'], context['source']
        source.update(_patient_id='synthetic-patient', active_coverages=2, payer='United Healthcare',
                      coverage_records=[
                          {'id': 'coverage', 'status': 'active', 'order': 1,
                           'member_id': 'old-id', 'payer': ['United Healthcare']},
                          {'id': 'other', 'status': 'active', 'order': 2,
                           'member_id': 'other-id', 'payer': ['Other Insurer']}])
        uploads = [{'created_at': f'2026-01-0{index}', 'documents': [{'object_key': key}],
                    'fields': {'member_id': 'old-id00'}}
                   for index, key in enumerate(('older', 'selected', 'other'), 1)]
        primary = {'payer': 'UnitedHealthcare', 'member_name': 'Pat Example', 'member_id': 'old-id'}
        parsed = {'older': {**primary, 'group_number': 'old-group'},
                  'selected': {**primary, 'group_number': 'current-group'},
                  'other': {'payer': 'Other Insurer', 'member_id': 'other-id'}}
        with patch.object(api.staff_store, 'patient_card_intakes', return_value=uploads), \
             patch.object(api.object_store, 'get_object_bytes', side_effect=lambda key: key.encode()), \
             patch.object(staff, 'inspect_file'), \
             patch.object(v1_sources, 'read_pages', side_effect=lambda data, *a, **kw: [(1, data.decode())]), \
             patch.object(v1_sources, 'card_fields', side_effect=lambda pages: (parsed[pages[0][1]], {})):
            pending = await api._read_card_hints(session, 'synthetic-patient', allow_pending_reference=True)
            card = await select_visit_card(deepcopy(pending), inputs, source)
            assert card['fields'] == parsed['selected']
            check = api._compare_card_hints(card, inputs, source)
            assert check['status'] == 'filled_missing'
            assert check['patient_name_matches'] is True
            assert inputs['group_number'] == 'current-group'
            source['coverage_records'][0]['period'] = {'end': '2000-01-01'}
            assert (await select_visit_card(pending, inputs, source))['status'] == 'multiple_cards'

    async def test_identical_uploaded_card_intakes_use_one_card_for_precheck(self):
        from app.insurance import v1_sources
        from app.api.routers import staff
        _, session, _, _ = setup()
        intakes = [{'documents': [{'object_key': key, 'size_bytes': 4}],
                    'fields': {'member_id': 'SYNTHETIC-123'}}
                   for key in ('upload-one', 'upload-two')]
        with patch.object(api.staff_store, 'patient_card_intakes', return_value=intakes), \
             patch.object(api.object_store, 'get_object_bytes', return_value=b'card') as download, \
             patch.object(staff, 'inspect_file', return_value=('application/pdf', 1)), \
             patch.object(v1_sources, 'read_card_fields', return_value=({'payer': 'Aetna'}, [], [1])) as ocr:
            card = await api._read_card_hints(session, 'synthetic-patient')
        assert card['status'] == 'read'
        assert card['count'] == 1
        assert card['fields']['member_id'] == 'SYNTHETIC-123'
        assert download.call_count == 2
        ocr.assert_called_once_with([b'card'])

    async def test_umr_card_pdf_is_selected_from_three_consistent_ecw_items(self):
        from app.insurance import v1_sources
        from app.api.routers import staff
        case, session, _, _ = setup()
        inputs = case['previsit_context']['inputs']
        source = case['previsit_context']['source']
        inputs.update(member_id='SYNTHETIC123', group_number='OLDGROUP')
        source.update(payer='UnitedHealthcare', _patient_id='synthetic-patient')
        front = b'Card image without readable fields'
        back = b'UnitedHealthcare\nMember ID: SYNTHETIC123 Group Number: NEWGROUP'
        pdf = (b'UMR ASPEN PLAN\nA UnitedHealthcare Company\n'
               b'Member ID: SYNTHETIC123 Group Number: NEWGROUP\n'
               b'Member: --\nPAT EXAMPLE 00 MED\n'
               b'Copay: OFFICE/SPEC/ER/Urg\n$0/$40/30%/$40')
        cards = [{'_content': value} for value in (front, back, pdf)]
        with patch.object(api.staff_store, 'patient_card_intakes', return_value=[]), \
             patch.object(api.ecw_backend, 'insurance_cards', AsyncMock(return_value=cards)), \
             patch.object(staff, 'inspect_file'), \
             patch.object(v1_sources, 'read_pages', side_effect=lambda data, _limit: [(1, data.decode())]):
            card = await api._read_card_hints(session, 'synthetic-patient')
        assert card['status'] == 'read'
        assert card['source_document_count'] == 3
        assert card['fields']['payer'] == 'UMR'
        assert card['fields']['specialist_copay'] == '$40'
        comparison = api._compare_card_hints(card, inputs, source)
        assert comparison['status'] == 'conflict'
        assert comparison['conflicts'] == ['group_number']
        assert comparison['differences'] == ['payer_name']
        assert comparison['alternative_supported'] is True
        assert comparison['umr_choice_plus_candidate'] is True
        assert comparison['card_specialist_copay_cents'] == 4000

    async def test_three_ecw_items_with_different_members_stay_blocked(self):
        from app.insurance import v1_sources
        from app.api.routers import staff
        _, session, _, _ = setup()
        cards = [{'_content': data} for data in (
            b'Unclear front',
            b'UnitedHealthcare\nMember ID: OTHER123 Group Number: NEWGROUP',
            b'UMR\nA UnitedHealthcare Company\nMember ID: SYNTHETIC123 Group Number: NEWGROUP\nMember: --\nPAT EXAMPLE 00 MED')]
        with patch.object(api.staff_store, 'patient_card_intakes', return_value=[]), \
             patch.object(api.ecw_backend, 'insurance_cards', AsyncMock(return_value=cards)), \
             patch.object(staff, 'inspect_file'), \
             patch.object(v1_sources, 'read_pages', side_effect=lambda data, _limit: [(1, data.decode())]):
            card = await api._read_card_hints(session, 'synthetic-patient')
        assert card['status'] == 'multiple_cards'

    async def test_latest_ecw_card_pdf_ignores_older_card_images(self):
        from app.insurance import v1_sources
        _, session, _, _ = setup()
        newest = b'latest PDF'
        cards = [
            {'id': 'old-front:0', '_document_date': '2026-09-07T13:53:00-05:00', '_content': b'old front'},
            {'id': 'new-pdf:0', '_document_date': '2026-09-08T00:00:00-05:00', '_content': newest},
            {'id': 'old-back:0', '_document_date': '2026-09-07T13:53:00-05:00', '_content': b'old back'},
        ]
        fields = {'payer': 'Blue Cross Blue Shield', 'member_name': 'PAT EXAMPLE'}
        with patch.object(api.staff_store, 'patient_card_intakes', return_value=[]), \
             patch.object(api.ecw_backend, 'insurance_cards', AsyncMock(return_value=cards)), \
             patch('app.api.routers.staff.inspect_file'), \
             patch.object(v1_sources, 'read_pages', return_value=[]), \
             patch.object(v1_sources, 'read_card_fields', return_value=(fields, [], [1])) as ocr:
            card = await api._read_card_hints(session, 'synthetic-patient')
        assert card['status'] == 'read'
        assert card['source'] == 'ecw_card'
        assert card['count'] == 1
        assert card['fields'] == fields
        ocr.assert_called_once_with([newest])

    async def test_identical_card_bytes_with_different_members_still_block(self):
        _, session, _, _ = setup()
        intakes = [{'documents': [{'object_key': key, 'size_bytes': 4}],
                    'fields': {'member_id': member}}
                   for key, member in (('upload-one', 'SYNTHETIC-123'), ('upload-two', 'SYNTHETIC-456'))]
        with patch.object(api.staff_store, 'patient_card_intakes', return_value=intakes), \
             patch.object(api.object_store, 'get_object_bytes', return_value=b'card'):
            card = await api._read_card_hints(session, 'synthetic-patient')
        assert card['status'] == 'multiple_cards'

    async def test_empty_ecw_card_search_names_the_missing_document(self):
        _, session, _, _ = setup()
        with patch.object(api.staff_store, 'patient_card_intakes', return_value=[]), \
             patch.object(api.ecw_backend, 'insurance_cards', AsyncMock(return_value=[])) as cards:
            result = await api._read_card_hints(session, 'synthetic-patient')
            cards.assert_awaited_once_with('synthetic-patient', include_bytes=True)
        assert result['status'] == 'not_found'
        assert result['failure_reason'] == 'ecw_no_matching_card_document'
        assert api._compare_card_hints(result, {}, {})['failure_reason'] == result['failure_reason']

    async def test_confirmed_card_uses_staff_member_id_when_ocr_cannot_read_it(self):
        from app.insurance import v1_sources
        _, session, _, _ = setup()
        confirmed = [{'documents': [{'object_key': 'synthetic-card', 'size_bytes': 4}],
                      'fields': {'member_id': 'ABC12345601'}}]
        with patch.object(api.staff_store, 'patient_card_intakes', return_value=confirmed), \
             patch.object(api.object_store, 'get_object_bytes', return_value=b'card'), \
             patch('app.api.routers.staff.inspect_file'), \
             patch.object(v1_sources, 'read_card_fields', return_value=({'payer': 'Cigna'}, [], None)):
            card = await api._read_card_hints(session, 'synthetic-patient')
        assert card['source'] == 'clinicforce_card'
        assert card['fields']['member_id'] == 'ABC12345601'
        assert card['reference_only'] is False

    async def test_pharmacy_heading_is_not_a_submitted_member_id_fallback(self):
        from app.insurance import v1_sources
        _, session, _, _ = setup()
        confirmed = [{'documents': [{'object_key': 'synthetic-card', 'size_bytes': 4}],
                      'fields': {'member_id': 'RxIIN'}}]
        with patch.object(api.staff_store, 'patient_card_intakes', return_value=confirmed), \
             patch.object(api.object_store, 'get_object_bytes', return_value=b'card'), \
             patch('app.api.routers.staff.inspect_file'), \
             patch.object(v1_sources, 'read_card_fields', return_value=({'payer': 'BCBS TX'}, {}, [1])):
            card = await api._read_card_hints(session, 'synthetic-patient')
        assert 'member_id' not in card['fields']

    async def test_followup_timeout_remains_indeterminate_without_another_post(self):
        case, session, provider, item = setup()
        recovery = case['previsit_discovery']
        recovery.update(candidates=discovery.candidates({'items': [item]}, case['previsit_context']['inputs']))
        recovery['selected_candidate_id'] = recovery['candidates'][0]['id']
        with patch.object(api.stedi_payers, 'search_payer', AsyncMock(return_value={'stediId': 'EXAMPLE'})), \
             patch.object(api, '_post_stedi_eligibility', AsyncMock(side_effect=httpx.ReadTimeout('private'))), \
             patch.object(api.object_store, 'put_staff_document', return_value='protected-request'), \
             patch.object(api, '_save', side_effect=lambda value, *_: value):
            await api._recheck_discovery_candidate(case, session, provider, discovery_payload={'items': [item]})
        assert recovery['request_state'] == 'indeterminate'
        assert 'Check Stedi activity before another payer request' in recovery['selection_error']
        tasks = BackgroundTasks()
        await api._start_previsit_recovery(case, session, provider, tasks)
        assert not tasks.tasks

    async def test_recovered_payer_wrong_dob_cannot_become_verified(self):
        case, session, provider, item = setup()
        recovery = case['previsit_discovery']
        recovery.update(candidates=discovery.candidates({'items': [item]}, case['previsit_context']['inputs']))
        recovery['selected_candidate_id'] = recovery['candidates'][0]['id']
        wrong = deepcopy(item); wrong['subscriber']['dateOfBirth'] = '19800102'
        with patch.object(api.stedi_payers, 'search_payer', AsyncMock(return_value={'stediId': 'EXAMPLE'})), \
             patch.object(api, '_post_stedi_eligibility', AsyncMock(return_value=(httpx.Response(200), wrong, False))), \
             patch.object(api.object_store, 'put_staff_document', return_value='protected'), \
             patch.object(api, '_save', side_effect=lambda value, *_: value):
            await api._recheck_discovery_candidate(case, session, provider, discovery_payload={'items': [item]})
        assert recovery['outcome'] == 'review_needed'
        assert discovery.public_status(recovery)['coverage_status'] == 'REVIEW_REQUIRED'
        assert case['previsit']['request_state'] == 'rejected'
        assert recovery['reason_code'] == 'returned_identity_or_coverage_mismatch'
        assert 'subscriber date of birth' in recovery['selection_error'].lower()
        assert 'payer rejected' not in recovery['selection_error'].lower()
        assert recovery['eligibility_object_key'] == 'protected'
        recovery['exhausted'] = True
        assert 'subscriber date of birth' in discovery.public_status(recovery)['message'].lower()

    async def test_followup_response_without_active_service_is_not_called_a_payer_rejection(self):
        case, session, provider, item = setup()
        recovery = case['previsit_discovery']
        recovery.update(candidates=discovery.candidates({'items': [item]}, case['previsit_context']['inputs']))
        recovery['selected_candidate_id'] = recovery['candidates'][0]['id']
        with patch.object(api.stedi_payers, 'search_payer', AsyncMock(return_value={'stediId': 'EXAMPLE'})), \
             patch.object(api, '_post_stedi_eligibility', AsyncMock(return_value=(httpx.Response(200), item, False))), \
             patch.object(api.stedi_discovery, 'active_medical', return_value=False), \
             patch.object(api.object_store, 'put_staff_document', return_value='protected'), \
             patch.object(api, '_save', side_effect=lambda value, *_: value):
            await api._recheck_discovery_candidate(case, session, provider, discovery_payload={'items': [item]})
        assert recovery['reason_code'] == 'returned_coverage_not_established'
        assert 'requested service' in recovery['selection_error']
        assert recovery['eligibility_object_key'] == 'protected'

    async def test_followup_payer_error_has_its_own_rejection_reason(self):
        case, session, provider, item = setup()
        recovery = case['previsit_discovery']
        recovery.update(candidates=discovery.candidates({'items': [item]}, case['previsit_context']['inputs']))
        recovery['selected_candidate_id'] = recovery['candidates'][0]['id']
        rejected = {**item, 'status': 'REJECTED'}
        with patch.object(api.stedi_payers, 'search_payer', AsyncMock(return_value={'stediId': 'EXAMPLE'})), \
             patch.object(api, '_post_stedi_eligibility', AsyncMock(return_value=(httpx.Response(200), rejected, False))), \
             patch.object(api.object_store, 'put_staff_document', return_value='protected'), \
             patch.object(api, '_save', side_effect=lambda value, *_: value):
            await api._recheck_discovery_candidate(case, session, provider, discovery_payload={'items': [item]})
        assert recovery['reason_code'] == 'eligibility_rejected'
        assert 'returned an error' in recovery['selection_error']
        assert recovery['eligibility_object_key'] == 'protected'

    async def test_unroutable_ecw_payer_starts_discovery_automatically(self):
        case, session, provider, _ = setup()
        case.pop('previsit_discovery')
        session['intake']['updated_at'] = 'version'
        inputs, source = case['previsit_context']['inputs'], case['previsit_context']['source']
        source['payer'] = 'Humana Health Plan'
        inputs['patient']['address'] = {'address1': '100 Test St', 'city': 'Austin', 'state': 'TX', 'postalCode': '78701'}
        tasks = BackgroundTasks()
        with patch.object(api.store, 'create_case', return_value=case), \
             patch.object(api, '_finish_previsit', side_effect=lambda result, saved, *_, **kwargs: saved['previsit_context'].update(result=result)), \
             patch.object(api, '_save', side_effect=lambda value, *_: value):
            result = await api._begin_coverage_discovery({'service_date': inputs['service_date'], 'issues': [], 'codes': []}, session, inputs, source, provider, tasks,
                'The eCW payer name and ID did not identify one Stedi route.')
        assert result['eligibility_error'] == 'payer_routing_unresolved'
        assert result['recovery']['state'] == 'pending'
        assert len(tasks.tasks) == 1

    async def test_saved_discovery_reopen_retains_benefit_terms_when_raw_response_is_unavailable(self):
        case, session, provider, _ = setup()
        session['intake']['updated_at'] = 'version'
        inputs, source = case['previsit_context']['inputs'], case['previsit_context']['source']
        saved_terms = {'active': True, 'service_date_matches': True, 'copay_cents': 2500,
                       'identity': {'status': 'matched', 'binding': 'synthetic-current-binding', 'match_version': 2}}
        case['previsit_context']['result']['benefits'] = saved_terms
        case['previsit'].update(request_state='complete', checked_at=datetime.now(timezone.utc).isoformat())
        case['previsit_raw_object_key'] = 'protected-unavailable'
        case.pop('previsit_discovery')
        with patch.object(api.store, 'create_case', return_value=case), \
             patch.object(api.object_store, 'get_object_bytes', side_effect=RuntimeError('protected source unavailable')), \
             patch.object(api, '_finish_previsit', side_effect=lambda result, saved, *_, **kwargs: saved['previsit_context'].update(result=result)), \
             patch.object(api, '_save', side_effect=lambda value, *_: value), \
             patch.object(api, '_previsit_result', side_effect=lambda saved, *_: saved['previsit_context']['result']):
            reopened = await api._begin_coverage_discovery({'service_date': inputs['service_date'], 'issues': [], 'codes': []},
                session, inputs, source, provider, BackgroundTasks(),
                'The eCW payer name and ID did not identify one Stedi route.')
        assert reopened['benefits']['active'] is True
        assert reopened['benefits']['copay_cents'] == 2500
        assert reopened['benefits']['source_errors'][0]['kind'] == 'saved_raw_unavailable'
        assert saved_terms.get('source_errors') is None

    async def test_saved_discovery_does_not_show_old_terms_for_changed_policy_context(self):
        case, session, provider, _ = setup()
        session['intake']['updated_at'] = 'version'
        inputs, source = case['previsit_context']['inputs'], case['previsit_context']['source']
        case['previsit_context']['result']['benefits'] = {'active': True, 'copay_cents': 2500}
        case['previsit'].update(request_state='complete', checked_at=datetime.now(timezone.utc).isoformat())
        case['previsit_raw_object_key'] = 'protected-unavailable'
        case.pop('previsit_discovery')
        inputs['member_id'] = 'changed-policy-member'
        with patch.object(api.store, 'create_case', return_value=case), \
             patch.object(api.object_store, 'get_object_bytes', side_effect=RuntimeError('protected source unavailable')), \
             patch.object(api, '_finish_previsit', side_effect=lambda result, saved, *_, **kwargs: saved['previsit_context'].update(result=result)), \
             patch.object(api, '_save', side_effect=lambda value, *_: value), \
             patch.object(api, '_previsit_result', side_effect=lambda saved, *_: saved['previsit_context']['result']):
            reopened = await api._begin_coverage_discovery({'service_date': inputs['service_date'], 'issues': [], 'codes': []},
                session, inputs, source, provider, BackgroundTasks(),
                'The eCW payer name and ID did not identify one Stedi route.')
        assert reopened['benefits']['active'] is None
        assert reopened['benefits'].get('copay_cents') is None

    async def test_discovery_start_names_missing_ecw_request_fields(self):
        case, session, provider, _ = setup()
        case.pop('previsit_discovery')
        session['intake']['updated_at'] = 'version'
        inputs, source = case['previsit_context']['inputs'], case['previsit_context']['source']
        inputs['patient']['patient_first_name'] = ''
        provider['rendering_npi'] = ''
        tasks = BackgroundTasks()
        with patch.object(api.store, 'create_case', return_value=case), \
             patch.object(api, '_finish_previsit', side_effect=lambda result, saved, *_: saved['previsit_context'].update(result=result)), \
             patch.object(api, '_save', side_effect=lambda value, *_: value):
            result = await api._begin_coverage_discovery({'service_date': inputs['service_date'], 'issues': [], 'codes': []},
                session, inputs, source, provider, tasks, 'The eCW payer name and ID did not identify one Stedi route.')
        detail = result['eligibility_failure']['detail']
        assert 'patient first name' in detail
        assert '10-digit rendering or billing NPI' in detail
        assert 'unverified' not in detail

    async def test_unroutable_ecw_payer_is_recovered_without_staff_selection(self):
        case, session, provider, item = setup()
        case['previsit_context']['payer_id'] = None
        case['previsit_context']['result']['eligibility_error'] = 'payer_routing_unresolved'
        case['previsit_context']['inputs']['member_id'] = 'new-id'
        case['previsit_context']['result']['eligibility_failure']['detail'] = 'Payer route unresolved'
        response = {'status': 'COMPLETE', 'discoveryId': 'discovery-1', 'coveragesFound': 1, 'items': [item]}
        client = MagicMock(); client.__aenter__ = AsyncMock(return_value=client); client.__aexit__ = AsyncMock(return_value=None)
        client.post = AsyncMock(side_effect=[httpx.Response(200, json=response),
                                              httpx.Response(200, json=item)])
        with patch.object(api.httpx, 'AsyncClient', return_value=client), \
             patch.object(api, '_save', side_effect=lambda value, *_: value), \
             patch.object(api.object_store, 'put_staff_document', return_value='protected'), \
             patch.object(api.stedi_payers, 'search_payer', AsyncMock(return_value={'stediId': 'HUMAN'})), \
             patch.object(api.commercial_store, 'list_connections', return_value=[]):
            await api._recover_previsit(case, session, provider)
        assert case['previsit_discovery']['outcome'] == 'recovered'
        assert case['previsit']['request_state'] == 'complete'
        assert client.post.await_count == 2

    async def test_recent_no_match_and_ambiguous_results_are_reused_without_paid_search(self):
        for outcome, refresh, expired, changed in [
                ('no_match', False, False, False), ('review_needed', False, False, False),
                ('no_match', True, False, False), ('no_match', False, True, False),
                ('no_match', False, False, True)]:
            case, session, provider, _ = setup()
            session['intake']['updated_at'] = 'version'
            context = case['previsit_context']
            recovery = case['previsit_discovery']
            recovery.update(request_state='complete', outcome=outcome, discovery_id='saved-search',
                            checked_at=(datetime.now(timezone.utc) - timedelta(hours=25 if expired else 1)).isoformat())
            if changed:
                recovery['identity_binding'] = 'different-patient-details'
            tasks = BackgroundTasks()
            with patch.object(api.store, 'create_case', return_value=case), \
                 patch.object(api, '_finish_previsit'), \
                 patch.object(api, '_save', side_effect=lambda value, *_: value):
                await api._begin_coverage_discovery({}, session, context['inputs'], context['source'],
                    provider, tasks, 'Missing policy', refresh_benefits=refresh)
            if refresh or expired or changed:
                assert len(tasks.tasks) == 1
                assert case['previsit_discovery']['request_state'] == 'pending'
            else:
                assert not tasks.tasks
                assert case['previsit_discovery']['discovery_id'] == 'saved-search'
                assert case['previsit_discovery']['outcome'] == outcome

    async def test_reused_legacy_result_schedules_local_reconciliation_only(self):
        case, session, provider, item = setup()
        session['intake']['updated_at'] = 'version'
        context = case['previsit_context']
        context['payer_id'] = None
        context['inputs']['member_id'] = 'new-id'
        case['previsit_discovery'].update(request_state='complete', outcome='review_needed', raw_object_key='saved',
                                          candidates=discovery.candidates({'items': [item]}, context['inputs']),
                                          checked_at=datetime.now(timezone.utc).isoformat(),
                                          identity_binding=api._recovery_binding(context['inputs'], context['source']))
        tasks = BackgroundTasks()
        with patch.object(api.store, 'create_case', return_value=case), \
             patch.object(api, '_finish_previsit'), \
             patch.object(api, '_save', side_effect=lambda value, *_: value):
            await api._begin_coverage_discovery({}, session, context['inputs'], context['source'], provider,
                                                tasks, 'Missing policy')
        assert case['previsit_discovery']['request_state'] == 'pending'
        assert case['previsit_discovery']['stage'] == 'reconciling_saved_discovery'
        assert len(tasks.tasks) == 1

    async def test_explicit_refresh_restarts_completed_discovery_but_not_pending_work(self):
        case, session, provider, _ = setup()
        session['intake']['updated_at'] = 'version'
        context = case['previsit_context']
        case['previsit']['request_state'] = 'complete'
        case['previsit_discovery'].update(request_state='complete', outcome='recovered')
        tasks = BackgroundTasks()
        with patch.object(api.store, 'create_case', return_value=case), \
             patch.object(api, '_finish_previsit'), \
             patch.object(api, '_save', side_effect=lambda value, *_: value):
            await api._begin_coverage_discovery({}, session, context['inputs'], context['source'], provider, tasks, 'Missing policy')
            assert not tasks.tasks
            await api._begin_coverage_discovery({}, session, context['inputs'], context['source'], provider, tasks, 'Missing policy', refresh_benefits=True)
            assert case['previsit_discovery']['request_state'] == 'pending'
            assert len(tasks.tasks) == 1
            await api._begin_coverage_discovery({}, session, context['inputs'], context['source'], provider, tasks, 'Missing policy', refresh_benefits=True)
            assert len(tasks.tasks) == 1

    def setUp(self):
        for target, name, value in ((api.store, 'patient_checks', []),
                                    (api.staff_store, 'patient_card_intakes', [])):
            patcher = patch.object(target, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.cash_patch = patch.object(api.practice_prices, 'current', return_value=None)
        self.cash_patch.start()
        self.addCleanup(self.cash_patch.stop)

    async def exercise(self, response, *, directory='payer', timeout=False, saved=False, unroutable=False,
                       matching_ecw=False, missing_ecw_policy=False, followup=None):
        case, session, provider, _ = setup()
        if missing_ecw_policy:
            case['previsit_context']['inputs'].update(member_id=None, subscriber={})
            case['previsit_context']['source'].update(active_coverages=0, coverage_id='', payer=None, plan=None)
            case['previsit_context']['payer_id'] = None
            case['previsit_discovery']['identity_binding'] = api._recovery_binding(
                case['previsit_context']['inputs'], case['previsit_context']['source'])
        if unroutable:
            case['previsit_context']['payer_id'] = None
            case['previsit_context']['result'].update(eligibility_error='payer_routing_unresolved',
                eligibility_failure={'kind': 'payer_routing_unresolved', 'detail': 'Payer route unresolved', 'codes': []})
        if matching_ecw:
            case['previsit_context']['inputs']['member_id'] = 'new-id'
            case['previsit_context']['source']['payer'] = 'UHC Medicare'
        client = MagicMock(); client.__aenter__ = AsyncMock(return_value=client); client.__aexit__ = AsyncMock(return_value=None)
        final = followup if followup is not None else {**setup()[3], 'id': 'verified'}
        client.post = AsyncMock(side_effect=httpx.ReadTimeout('timeout') if timeout else
                               [httpx.Response(200, json=response), httpx.Response(200, json=final)])
        client.get = AsyncMock(return_value=httpx.Response(200, json=response))
        if saved:
            case['previsit_discovery'].update(raw_object_key='saved', discovery_id='discovery-1')
        events = []
        def save(value, _, event):
            events.append(event)
            return value
        with patch.object(api.httpx, 'AsyncClient', return_value=client), patch.object(api, '_save', side_effect=save), \
             patch.object(api.object_store, 'put_staff_document', return_value='protected'), \
             patch.object(api.object_store, 'get_object_bytes', return_value=json.dumps({'status': 'PENDING'}).encode()), \
             patch.object(api.stedi_payers, 'search_payer', AsyncMock(return_value={'stediId': directory})), \
             patch.object(api.commercial_store, 'list_connections', return_value=[]):
            await api._recover_previsit(case, session, provider)
        return case, client, events

    async def test_unique_address_conflict_queries_payer_and_uses_matching_271(self):
        _, _, _, discovered = setup()
        discovered['subscriber']['address'] = {
            'address1': '200 Prior St', 'city': 'Austin', 'state': 'TX', 'postalCode': '78702'}
        case, client, events = await self.exercise(
            {'status': 'COMPLETE', 'coveragesFound': 1, 'items': [discovered]},
            missing_ecw_policy=True)
        assert client.post.await_count == 2
        assert case['previsit_discovery']['outcome'] == 'recovered'
        assert case['previsit_context']['result']['benefits']['active'] is True
        assert case['previsit_context']['result']['benefits']['deductible_remaining_cents'] is not None
        assert case['previsit_context']['result']['benefits']['oop_remaining_cents'] is not None
        assert case['previsit_context']['result']['insurance_details']['member_id'] == discovered['subscriber']['memberId']
        assert 'stedi-candidate-inquiry-pending' in events
        inquiry = client.post.await_args_list[1].kwargs['json']
        assert inquiry['subscriber']['memberId'] == discovered['subscriber']['memberId']
        assert 'address' not in inquiry['subscriber']

    async def test_saved_address_conflict_resumes_one_inquiry_without_new_discovery(self):
        case, session, provider, discovered = setup()
        case['previsit_context']['inputs'].update(member_id=None, subscriber={})
        case['previsit_context']['source'].update(active_coverages=0, coverage_id='', payer=None, plan=None)
        case['previsit_discovery']['identity_binding'] = api._recovery_binding(
            case['previsit_context']['inputs'], case['previsit_context']['source'])
        discovered['subscriber']['address'] = {
            'address1': '200 Prior St', 'city': 'Austin', 'state': 'TX', 'postalCode': '78702'}
        payload = {'status': 'COMPLETE', 'coveragesFound': 1, 'items': [discovered]}
        case['previsit_discovery'].update(request_state='complete', outcome='review_needed',
            reason_code='identity_or_coverage_review', raw_object_key='protected', candidate_version=5,
            checked_at=datetime.now(timezone.utc).isoformat(),
            candidates=discovery.candidates(payload, case['previsit_context']['inputs']))
        tasks = BackgroundTasks()
        with patch.object(api.object_store, 'get_object_bytes', return_value=json.dumps(payload).encode()), \
             patch.object(api, '_save', side_effect=lambda value, *_: value):
            await api._start_previsit_recovery(case, session, provider, tasks)
        assert len(tasks.tasks) == 1
        assert tasks.tasks[0].func is api._recheck_discovery_candidate
        assert case['previsit_discovery']['selected_candidate_id']
        await api._start_previsit_recovery(case, session, provider, tasks)
        assert len(tasks.tasks) == 1

    async def test_saved_cigna_member_change_ignores_inactive_discovery_entries(self):
        case, session, provider, discovered = setup()
        inputs, source = case['previsit_context']['inputs'], case['previsit_context']['source']
        inputs.update(member_id='OLD-ID', group_number='OLD-GROUP', reason='Migraine')
        source.update(payer='Cigna', active_coverages=1)
        case['previsit_context']['result']['payer'] = 'Cigna'
        case['previsit_context']['payer_id'] = 'HGJLR'
        discovered.update(payer={'name': 'CHLIC', 'payorIdentification': 'HGJLR'},
                          tradingPartnerServiceId='HGJLR')
        discovered['subscriber'].update(memberId='NEW-ID', groupNumber='NEW-GROUP',
            address={'address1': '200 Prior St', 'city': 'Austin', 'state': 'TX', 'postalCode': '78702'})
        discovered['benefitsInformation'].append({
            'code': 'B', 'serviceTypeCodes': ['98'], 'benefitAmount': '50',
            'timeQualifierCode': '27', 'coverageLevelCode': 'IND',
            'inPlanNetworkIndicatorCode': 'Y',
            'eligibilityAdditionalInformation': {'industryCode': '11', 'industry': 'Office'},
            'additionalInformation': [{'description': 'Specialist'}]})
        discovered['benefitsInformation'][0]['additionalInformation'] = [
            {'description': 'Provider is in network based on NPI ID provided in request'}]
        inactive = deepcopy(discovered)
        inactive['payer'] = {'name': 'UnitedHealthcare'}
        inactive['subscriber']['memberId'] = 'INACTIVE-ID'
        inactive['benefitsInformation'] = [{'code': '6', 'serviceTypeCodes': ['30', '98'],
                                            'name': 'Inactive Coverage'}]
        other_inactive = deepcopy(inactive)
        other_inactive['subscriber']['memberId'] = 'SECOND-INACTIVE-ID'
        payload = {'status': 'COMPLETE', 'coveragesFound': 3,
                   'items': [inactive, other_inactive, discovered]}
        candidates = discovery.candidates(payload, inputs, source)
        assert len(candidates) == 3
        assert [row['active_medical'] for row in candidates] == [False, False, True]
        assert discovery.cigna_member_change_inquiry(discovered, inputs, source)
        for field, value in [('memberId', 'WRONG-ID'), ('groupNumber', 'WRONG-GROUP'),
                             ('dateOfBirth', '19700101')]:
            wrong = deepcopy(discovered)
            wrong['subscriber'][field] = value
            assert not discovery.payer_followup_confirms(discovered, wrong, inputs, source)
        missing_group = deepcopy(discovered)
        missing_group['subscriber'].pop('groupNumber')
        assert not discovery.payer_followup_confirms(discovered, missing_group, inputs, source)
        modern = deepcopy(discovered)
        modern['subscriber']['name'] = {'person': {'firstName': 'PAT', 'lastName': 'EXAMPLE'}}
        modern['subscriber']['additionalInformation'] = {'group': {'number': 'NEW-GROUP'}}
        for field in ('firstName', 'lastName', 'groupNumber'):
            modern['subscriber'].pop(field)
        modern['payer'] = {'name': {'organization': 'CHLIC'}}
        modern['payerId'] = '62308'
        modern.pop('tradingPartnerServiceId')
        assert discovery.candidate_identity(modern, inputs)['group_number'] == 'NEW-GROUP'
        assert discovery.payer_followup_confirms(discovered, modern, inputs, source)
        recovery = case['previsit_discovery']
        recovery.update(request_state='complete', outcome='review_needed',
            reason_code='identity_or_coverage_review', raw_object_key='protected',
            candidate_version=5, checked_at=datetime.now(timezone.utc).isoformat(),
            identity_binding=api._recovery_binding(inputs, source), candidates=candidates)
        tasks = BackgroundTasks()
        with patch.object(api.object_store, 'get_object_bytes', return_value=json.dumps(payload).encode()), \
             patch.object(api, '_save', side_effect=lambda value, *_: value):
            await api._start_previsit_recovery(case, session, provider, tasks)
        assert len(tasks.tasks) == 1
        assert recovery['identity_pathway'] == 'cigna_member_followup'
        assert recovery['selected_candidate_id'] == candidates[2]['id']
        with patch.object(api.stedi_payers, 'search_payer', AsyncMock(return_value={
                 'stediId': 'HGJLR', 'displayName': 'Cigna'})) as route_lookup, \
             patch.object(api, '_post_stedi_eligibility', AsyncMock(return_value=(
                 httpx.Response(200), modern, False))) as inquiry, \
             patch.object(api.object_store, 'put_staff_document', return_value='protected'), \
             patch.object(api, '_save', side_effect=lambda value, *_: value):
            await api._recheck_discovery_candidate(case, session, provider,
                discovery_payload=payload, inquiry_only=True)
        request = inquiry.await_args.args[2]
        assert route_lookup.await_args.args[1] == ['HGJLR']
        assert request['subscriber']['memberId'] == 'NEW-ID'
        assert [row['value'] for row in request['encounter']['services']] == ['98', '30']
        assert recovery['outcome'] == 'recovered'
        result = api._previsit_result(case)
        assert result['coverage_status'] == 'VERIFIED'
        assert result['payment_mode'] == 'insurance'
        assert result['insurance_details']['member_id'] == 'NEW-ID'
        assert result['benefits']['active'] is True
        assert result['benefits']['copay_cents'] == 5000

    async def test_saved_cigna_member_change_requires_one_active_policy(self):
        case, session, provider, discovered = setup()
        inputs, source = case['previsit_context']['inputs'], case['previsit_context']['source']
        inputs['member_id'] = 'OLD-ID'
        source['payer'] = 'Cigna'
        discovered['payer'] = {'name': 'CHLIC'}
        discovered['subscriber'].update(memberId='NEW-ID', groupNumber='NEW-GROUP',
            address={'address1': '200 Prior St', 'city': 'Austin', 'state': 'TX', 'postalCode': '78702'})
        other = deepcopy(discovered)
        other['subscriber']['memberId'] = 'ANOTHER-ID'
        payload = {'status': 'COMPLETE', 'coveragesFound': 2, 'items': [discovered, other]}
        recovery = case['previsit_discovery']
        recovery.update(request_state='complete', outcome='review_needed',
            reason_code='identity_or_coverage_review', raw_object_key='protected',
            candidate_version=5, checked_at=datetime.now(timezone.utc).isoformat(),
            identity_binding=api._recovery_binding(inputs, source))
        tasks = BackgroundTasks()
        with patch.object(api.object_store, 'get_object_bytes', return_value=json.dumps(payload).encode()), \
             patch.object(api, '_save', side_effect=lambda value, *_: value):
            await api._start_previsit_recovery(case, session, provider, tasks)
        assert not tasks.tasks

    async def test_rejected_cigna_followup_reuses_verified_saved_response(self):
        case, session, provider, discovered = setup()
        session['practice_id'] = 'primary'
        inputs, source = case['previsit_context']['inputs'], case['previsit_context']['source']
        inputs.update(member_id='OLD-ID', reason='Migraine')
        source.update(payer='Cigna', active_coverages=1)
        source['rendering_provider'] = {'npi': provider['rendering_npi'], 'roles': ['Neurology']}
        case['previsit_context']['payer_id'] = 'HGJLR'
        token = api._visit_context_token(inputs, source)
        case['previsit_context']['context_token'] = token
        case['previsit_context']['result']['context_token'] = token
        case['previsit_context']['result']['codes'] = api._previsit_codes(inputs)
        case['visit_review'] = {'context_token': token, 'selected_ids': ['99203:1']}
        discovered.update(payer={'name': 'CHLIC', 'payorIdentification': 'HGJLR'})
        discovered['provider'] = {'npi': provider['rendering_npi']}
        discovered['benefitsInformation'][0]['planCoverageDescription'] = 'Open Access Plus'
        discovered['subscriber'].update(memberId='NEW-ID', groupNumber='NEW-GROUP',
            address={'address1': '200 Prior St', 'city': 'Austin', 'state': 'TX', 'postalCode': '78702'})
        discovered['benefitsInformation'].append({
            'code': 'B', 'serviceTypeCodes': ['98'], 'benefitAmount': '50',
            'timeQualifierCode': '27', 'coverageLevelCode': 'IND',
            'inPlanNetworkIndicatorCode': 'Y',
            'eligibilityAdditionalInformationList': [{'industryCode': '11', 'industry': 'Office'}],
            'placesOfService': [{'code': '11'}],
            'additionalInformation': [{'description': 'Specialist'}]})
        discovered['benefitsInformation'].extend([
            {'code': 'C', 'serviceTypeCodes': ['98'], 'benefitAmount': '0',
             'inPlanNetworkIndicatorCode': 'Y', 'timeQualifierCode': '23',
             'eligibilityAdditionalInformation': {'industryCode': '11', 'industry': 'Office'}},
            {'code': 'A', 'serviceTypeCodes': ['98'], 'benefitPercent': '0',
             'coverageLevelCode': 'IND', 'inPlanNetworkIndicatorCode': 'Y',
             'eligibilityAdditionalInformation': {'industryCode': '11', 'industry': 'Office'}}])
        discovered['benefitsInformation'][0]['additionalInformation'] = [
            {'description': 'Provider is in network based on NPI ID provided in request'}]
        inactive = deepcopy(discovered)
        inactive['payer'] = {'name': 'UnitedHealthcare'}
        inactive['benefitsInformation'] = [{'code': '6', 'serviceTypeCodes': ['30', '98']}]
        envelope = {'status': 'COMPLETE', 'items': [inactive, discovered]}
        verified = deepcopy(discovered)
        verified['subscriber']['name'] = {'person': {'firstName': 'PAT', 'lastName': 'EXAMPLE'}}
        verified['subscriber']['additionalInformation'] = {'group': {'number': 'NEW-GROUP'}}
        for field in ('firstName', 'lastName', 'groupNumber'):
            verified['subscriber'].pop(field)
        verified['payer'] = {'name': {'organization': 'CHLIC'}}
        verified['payerId'] = '62308'
        coverage = api._discovered_coverage(inputs, source, discovered)
        request = api.stedi_request_body({'stedi_payer_id': 'HGJLR'}, provider, coverage,
            inputs['service_date'], api._previsit_service_types(inputs), inquiry_only=True)
        recovery = case['previsit_discovery']
        recovery.update(request_state='complete', outcome='review_needed',
            reason_code='returned_identity_or_coverage_mismatch', identity_pathway='cigna_member_followup',
            identity_binding=api._recovery_binding(inputs, source), raw_object_key='discovery',
            candidate_version=5,
            eligibility_object_key='response', eligibility_sha256=api.hashlib.sha256(
                json.dumps(verified).encode()).hexdigest(),
            selected_candidate_id=discovery.candidates(envelope, inputs, source)[1]['id'],
            eligibility_attempts=[{'request_object_key': 'request',
                'fingerprint': api.hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()}])
        objects = {'discovery': json.dumps(envelope).encode(), 'response': json.dumps(verified).encode(),
                   'request': json.dumps(request).encode()}
        rejected_case = deepcopy(case)
        with patch.object(api.object_store, 'get_object_bytes', side_effect=objects.__getitem__), \
             patch.object(api, '_save', side_effect=lambda value, *_: value), \
             patch.object(api.staff_store, 'list_library', return_value=[]), \
             patch.object(api, '_post_stedi_eligibility', AsyncMock()) as payer_request:
            tasks = BackgroundTasks()
            await api._start_previsit_recovery(case, session, provider, tasks)
            assert recovery['request_state'] == 'pending'
            assert len(tasks.tasks) == 1
            await tasks()
            result = api._previsit_result(case, session['practice_id'])
        payer_request.assert_not_awaited()
        assert recovery['outcome'] == 'recovered'
        assert result['benefits']['copay_cents'] == 5000
        assert result['collection_guidance']['amount_cents'] == 5000
        assert result['collection_guidance']['basis'] == 'visit_copay_advance'
        assert result['collection_guidance']['copay_type'] == 'Specialist office visit'

        from app.api.routers.commercial_flow.commercial_recovery_saved import saved_cigna_followup
        objects['response'] = json.dumps({**verified, 'payerId': 'WRONG'}).encode()
        with patch.object(api.object_store, 'get_object_bytes', side_effect=objects.__getitem__):
            assert await saved_cigna_followup(api, rejected_case, provider) is None
            rejected_case['previsit_discovery']['eligibility_sha256'] = api.hashlib.sha256(objects['response']).hexdigest()
            assert await saved_cigna_followup(api, rejected_case, provider) is None
            wrong_group = deepcopy(verified)
            wrong_group['subscriber']['additionalInformation']['group']['number'] = 'OTHER-GROUP'
            objects['response'] = json.dumps(wrong_group).encode()
            rejected_case['previsit_discovery']['eligibility_sha256'] = api.hashlib.sha256(objects['response']).hexdigest()
            assert await saved_cigna_followup(api, rejected_case, provider) is None
            objects['response'] = json.dumps(verified).encode()
            rejected_case['previsit_discovery']['eligibility_sha256'] = api.hashlib.sha256(objects['response']).hexdigest()
            second_active = deepcopy(discovered)
            second_active['subscriber']['memberId'] = 'OTHER-MEMBER'
            objects['discovery'] = json.dumps({'status': 'COMPLETE', 'items': [second_active, discovered]}).encode()
            assert await saved_cigna_followup(api, rejected_case, provider) is None

    async def test_address_conflict_followup_with_wrong_member_stays_in_review(self):
        _, _, _, discovered = setup()
        discovered['subscriber']['address'] = {
            'address1': '200 Prior St', 'city': 'Austin', 'state': 'TX', 'postalCode': '78702'}
        wrong = deepcopy(discovered)
        wrong['subscriber']['memberId'] = 'another-member'
        case, client, _ = await self.exercise(
            {'status': 'COMPLETE', 'coveragesFound': 1, 'items': [discovered]},
            missing_ecw_policy=True, followup=wrong)
        assert client.post.await_count == 2
        assert case['previsit_discovery']['outcome'] == 'review_needed'
        assert case['previsit_context']['result']['benefits'] is None

    async def test_address_conflict_followup_requires_returned_subscriber_dob(self):
        _, _, _, discovered = setup()
        discovered['subscriber']['address'] = {
            'address1': '200 Prior St', 'city': 'Austin', 'state': 'TX', 'postalCode': '78702'}
        uncorroborated = deepcopy(discovered)
        uncorroborated['subscriber'].pop('dateOfBirth')
        case, client, _ = await self.exercise(
            {'status': 'COMPLETE', 'coveragesFound': 1, 'items': [discovered]},
            missing_ecw_policy=True, followup=uncorroborated)
        assert client.post.await_count == 2
        assert case['previsit_discovery']['outcome'] == 'review_needed'
        assert case['previsit_context']['result']['benefits'] is None

    async def test_recovery_rechecks_matching_policy_and_preserves_original_error(self):
        _, _, _, item = setup()
        case, client, events = await self.exercise({'status': 'COMPLETE', 'discoveryId': 'discovery-1', 'coveragesFound': 1, 'items': [item]})
        assert case['previsit_discovery']['outcome'] == 'recovered'
        assert case['previsit']['request_state'] == 'complete'
        assert case['previsit_original_error_object_key'] == 'original-error'
        assert client.post.await_count == 2
        assert client.post.call_args.kwargs['json']['subscriber']['memberId'] == 'new-id'
        assert client.post.call_args.kwargs['json']['encounter']['dates'] == {
            'service': {'start': case['previsit_context']['inputs']['service_date']}}
        assert 'stedi-recovered-member-pending' in events
        result = api._previsit_result(case)
        assert 'eligibility_error' not in result and result['benefits']['active'] is True
        assert result['insurance_details']['payer_subscriber']['memberId'] == 'new-id'
        assert 'eligibility_object_key' not in json.dumps(result)
        context = case['previsit_context']
        raw = {'subscriber': {'memberId': 'new-id'}}
        assert api._case_benefits(raw, context['inputs'], context['source'], case)['identity']['status'] == 'review'
        planned = {**context['inputs'], 'reason': 'Updated visit reason', 'lines': [{'code': '95907', 'units': 1}]}
        assert api._case_benefits(raw, planned, context['source'], case)['identity']['status'] == 'review'
        changed = {**context['inputs'], 'service_date': '2099-01-01'}
        assert api._case_benefits(raw, changed, context['source'], case)['identity']['status'] == 'review'

    async def test_multiple_active_policies_require_primacy_even_with_one_ecw_member_match(self):
        _, _, _, item = setup()
        item['payer']['name'] = 'UnitedHealthcare Group Medicare Advantage PPO'
        other = deepcopy(item)
        other['subscriber']['memberId'] = 'another-member'
        with patch.object(api, '_check_previsit_cob', new=AsyncMock()) as cob:
            case, client, _ = await self.exercise(
                {'status': 'COMPLETE', 'coveragesFound': 2, 'items': [other, item]},
                unroutable=True, matching_ecw=True)
            cob.assert_awaited_once()
        assert case['previsit_discovery']['outcome'] == 'review_needed'
        assert case['previsit_discovery']['reason_code'] == 'multiple_active_policies'
        assert case['previsit_discovery']['active_policy_count'] == 2
        assert 'establish payer order' in discovery.public_status(case['previsit_discovery'])['message']
        assert client.post.await_count == 1
        assert case['previsit_context']['result']['benefits'] is None

    async def test_same_policy_conflicting_visit_benefits_do_not_trigger_cob(self):
        _, _, _, item = setup()
        duplicate = deepcopy(item)
        duplicate['payerId'] = 'alternate-route'
        duplicate['payer']['payorIdentification'] = 'alternate-route'
        duplicate['benefitsInformation'].append({'code': 'B', 'serviceTypeCodes': ['98'],
                                                 'benefitAmount': '45'})
        with patch.object(api, '_check_previsit_cob', new=AsyncMock()) as cob:
            case, client, _ = await self.exercise(
                {'status': 'COMPLETE', 'coveragesFound': 2, 'items': [item, duplicate]},
                unroutable=True)
            cob.assert_not_awaited()
        recovery = case['previsit_discovery']
        assert recovery['active_policy_count'] == 1
        assert recovery['reason_code'] == 'same_policy_evidence_conflict'
        assert 'conflicting' in discovery.public_status(recovery)['message']
        assert client.post.await_count == 1

    async def test_unresolved_route_only_offers_matching_ecw_policy_for_selection(self):
        _, _, _, item = setup()
        other = deepcopy(item)
        other['subscriber']['memberId'] = 'different-member'
        case, client, _ = await self.exercise(
            {'status': 'COMPLETE', 'coveragesFound': 3, 'items': [other, item, item]},
            unroutable=True, matching_ecw=True)
        case['previsit_context']['payer_id'] = ''
        assert case['previsit_discovery']['outcome'] == 'review_needed'
        assert [row['matches_ecw_policy'] for row in case['previsit_discovery']['candidates']] == [False, True]
        assert client.post.await_count == 1

        session = setup()[1]
        candidate = case['previsit_discovery']['candidates'][0]
        tasks = BackgroundTasks()
        with patch.object(api, '_session', AsyncMock(return_value=session)), \
             patch.object(api.store, 'get_case', return_value=case), \
             patch.object(api, '_save', side_effect=lambda value, *_: value):
            await api.select_coverage_candidate('case', api.CoverageCandidateInput(
                context_token=case['previsit_context']['context_token'],
                revision=case['revision'], candidate_id=candidate['id']), MagicMock(), tasks)
        assert len(tasks.tasks) == 1  # Explicit selection still runs payer identity validation.

    async def test_legacy_discovery_is_reconciled_without_a_new_stedi_request(self):
        case, session, _, item = setup()
        case['previsit_context']['payer_id'] = None
        case['previsit_context']['inputs']['member_id'] = 'new-id'
        other = deepcopy(item)
        other['subscriber']['memberId'] = 'different-member'
        case['previsit_discovery'].update(request_state='complete', outcome='review_needed', raw_object_key='saved',
                                          candidates=discovery.candidates({'items': [other, item]}, case['previsit_context']['inputs']))
        events = []
        with patch.object(api.object_store, 'get_object_bytes', return_value=json.dumps(
                {'status': 'COMPLETE', 'coveragesFound': 2, 'items': [other, item]}).encode()), \
             patch.object(api, '_save', side_effect=lambda value, _, event: events.append(event) or value):
            await api._reconcile_saved_discovery(case, session)
        recovery = case['previsit_discovery']
        assert recovery['request_state'] == 'complete'
        assert recovery['reason_code'] == 'multiple_active_policies'
        assert [row['matches_ecw_policy'] for row in recovery['candidates']] == [False, True]
        assert events == ['stedi-discovery-reconciled']
        assert 'retained for review' in case['previsit_context']['result']['eligibility_failure']['detail']

    async def test_no_match_ambiguous_patient_or_other_payer_never_becomes_inactive_or_quoted(self):
        _, _, _, item = setup()
        other = deepcopy(item); other['subscriber']['memberId'] = 'another-policy'
        for items, directory, outcome in [([], 'payer', 'no_match'), ([item, other], 'payer', 'review_needed')]:
            case, client, _ = await self.exercise({'status': 'COMPLETE', 'coveragesFound': len(items), 'items': items}, directory=directory)
            assert case['previsit_discovery']['outcome'] == outcome
            assert client.post.await_count == 1
            assert case['previsit']['request_state'] == 'rejected'
            assert case['previsit_context']['result']['benefits'] is None

    async def test_missing_ecw_member_can_recover_and_zero_results_are_not_uninsured(self):
        _, _, _, item = setup()
        case, client, _ = await self.exercise({'status': 'COMPLETE', 'coveragesFound': 0, 'items': []}, unroutable=True)
        assert case['previsit_discovery']['reason_code'] == 'no_coverage_found'
        assert discovery.public_status(case['previsit_discovery'])['coverage_status'] == 'NOT_FOUND'
        assert 'does not establish' in case['previsit_context']['result']['eligibility_failure']['detail']
        case, client, _ = await self.exercise({'status': 'COMPLETE', 'coveragesFound': 1, 'items': [item]}, unroutable=True)
        assert case['previsit_discovery']['outcome'] == 'recovered'
        assert client.post.await_count == 2

    async def test_missing_address_runs_one_targeted_inquiry_without_staff_selection(self):
        _, _, _, item = setup()
        item['subscriber'].pop('address')
        case, client, _ = await self.exercise({'status': 'COMPLETE', 'coveragesFound': 1, 'items': [item]})
        assert client.post.await_count == 2  # One discovery, one targeted eligibility.
        assert case['previsit_discovery']['outcome'] == 'recovered'
        assert case['previsit_discovery']['selected_candidate_id']

    async def test_expired_policy_does_not_trigger_a_redundant_targeted_check(self):
        _, _, _, item = setup()
        item['subscriber'].pop('address')
        item['planDateInformation'] = {'planBegin': '20000101', 'planEnd': '20001231'}
        case, client, _ = await self.exercise({'status': 'COMPLETE', 'coveragesFound': 1, 'items': [item]})
        assert client.post.await_count == 1
        assert case['previsit_discovery']['exhausted'] is True
        assert api._previsit_result(case)['payment_mode'] == 'cash'
        assert case['previsit_discovery']['candidates'][0]['coverage_evidence']['status'] == 'EXPIRED'

    def test_public_recovery_status_includes_safe_stop_reason_and_reference(self):
        status = discovery.public_status({'request_state': 'complete', 'outcome': 'review_needed',
                                          'stage': 'candidate_match_review',
                                          'reason_code': 'multiple_matching_ecw_policies',
                                          'discovery_id': 'discovery-1'})
        assert status['stage'] == 'candidate_match_review'
        assert status['reason_code'] == 'multiple_matching_ecw_policies'
        assert status['reference'] == 'discovery-1'

    async def test_unique_active_returned_payer_recovers_without_using_original_route(self):
        _, _, _, item = setup()
        case, client, _ = await self.exercise({'status': 'COMPLETE', 'coveragesFound': 1, 'items': [item]}, directory='other')
        public = api._previsit_result(case)['recovery']
        assert public['outcome'] == 'recovered'
        assert public['coverage_status'] == 'VERIFIED'
        assert client.post.call_args.kwargs['json']['payerId'] == 'other'
        assert public['candidates'][0]['member_id'] == 'new-id'
        assert 'raw_object_key' not in json.dumps(public)

    async def test_staff_selection_is_bound_to_saved_case_and_candidate(self):
        case, session, _, item = setup()
        candidate = discovery.candidates({'items': [item]}, case['previsit_context']['inputs'])[0]
        case['previsit_discovery'].update(request_state='complete', outcome='review_needed', candidates=[candidate], raw_object_key='protected')
        tasks = BackgroundTasks()
        with patch.object(api, '_session', AsyncMock(return_value=session)), \
             patch.object(api.store, 'get_case', return_value=case), \
             patch.object(api, '_save', side_effect=lambda value, *_: value):
            result = await api.select_coverage_candidate('case', api.CoverageCandidateInput(
                context_token=case['previsit_context']['context_token'], revision=1, candidate_id=candidate['id']), MagicMock(), tasks)
        assert result['recovery']['state'] == 'pending'
        assert case['previsit_discovery']['selected_candidate_id'] == candidate['id']
        assert len(tasks.tasks) == 1

    async def test_pending_result_is_polled_without_a_second_discovery_post(self):
        case, client, _ = await self.exercise({'status': 'COMPLETE', 'coveragesFound': 0, 'items': []}, saved=True)
        assert client.post.await_count == 0 and client.get.await_count == 1
        assert case['previsit_discovery']['outcome'] == 'no_match'

    async def test_timeout_is_not_retried_and_pending_cannot_be_deleted(self):
        from app.core.staff_deletions import _pending
        case, client, _ = await self.exercise({}, timeout=True)
        assert client.post.await_count == 1 and _pending(case)
        assert case['previsit_discovery']['request_state'] == 'indeterminate'
        _, session, provider, _ = setup()
        tasks = BackgroundTasks()
        result = await api._start_previsit_recovery(case, session, provider, tasks)
        assert not tasks.tasks and result['recovery']['state'] == 'indeterminate'
        stalled = {'request_state': 'pending', 'started_at': (datetime.now(timezone.utc) - timedelta(minutes=11)).isoformat()}
        assert discovery.public_status(stalled)['state'] == 'indeterminate'
        assert _pending(stalled)

    async def test_failed_check_can_plan_services_but_cannot_verify_benefits_or_payments(self):
        case, session, _, _ = setup(); case.pop('previsit_discovery')
        context = case['previsit_context']; inputs, source = context['inputs'], context['source']
        with patch.object(api, '_session', AsyncMock(return_value=session)), patch.object(api.store, 'get_case', return_value=case), \
             patch.object(api.library_pricing, 'prepare', return_value=[]), \
             patch.object(api.staff_store, 'list_library', return_value=[]), \
             patch.object(api.ecw_backend, 'fetch_inputs', AsyncMock(return_value=(inputs, [], source))), \
             patch.object(api, '_ecw_practice_config', return_value={}), \
             patch.object(api.object_store, 'get_object_bytes', return_value=b'{"errors":[{"code":"72"}]}'), \
             patch.object(api.commercial_store, 'list_connections', return_value=[]), \
             patch.object(api, '_save', side_effect=lambda value, *_: value):
            updated = await api.update_visit_review('case', api.VisitReviewInput(context_token=context['context_token'], revision=1, selected_ids=['99203:1'], confirmed_units={'99203:1': 1}), MagicMock())
            assert len(updated['codes']) == 1 and updated['codes'][0]['code'] == '99203'
            assert updated['benefits']['active'] is None and 'patient_max_cents' not in updated['price_range']
            with self.assertRaises(HTTPException):
                await api.update_visit_review('case', api.VisitReviewInput(context_token=context['context_token'], revision=1, payments_received_cents=0, payment_reference='Ledger'), MagicMock())
