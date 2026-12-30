"""CMS HETS enrollment is scoped to Original Medicare, never issuer MA routes."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from app.api.routers import commercial_estimator  # noqa: F401
from app.api.routers.commercial_flow.commercial_previsit_submit import submit_previsit_eligibility
from app.api.routers.commercial_flow.commercial_previsit_status import _enrollment_failure
from app.insurance import commercial, insurance_product, stedi_payers


def test_cms_us_ip_rejection_is_not_member_ineligibility_or_npi_enrollment():
    payload = {'payerId': 'JDNSN',
               'message': 'Stedi requires the originating and X-Forwarded-For IP addresses to be in the U.S.',
               'errors': [{'code': '41', 'location': 'ENVELOPE',
                           'followupAction': 'Resubmission Not Allowed'}]}
    failure = commercial.eligibility_failure(payload)
    assert failure['kind'] == 'cms_us_ip_restriction'
    assert failure['codes'] == ['41']
    assert 'U.S.' in failure['action']
    assert 'not establish inactive coverage' in failure['detail']
    assert commercial.eligibility_failure({**payload, 'payerId': 'OTHER'})['kind'] != 'cms_us_ip_restriction'


def test_saved_cms_ip_rejection_reclassifies_from_verified_protected_response():
    from app.api.routers.commercial_flow.commercial_previsit_status import _previsit_result
    payload = {'payerId': 'JDNSN',
               'message': 'Stedi requires the originating and X-Forwarded-For IP addresses to be in the U.S.',
               'errors': [{'code': '41', 'location': 'ENVELOPE',
                           'followupAction': 'Resubmission Not Allowed'}]}
    raw = json.dumps(payload).encode()
    case = {'revision': 2, 'previsit': {'request_state': 'rejected'},
            'previsit_raw_object_key': 'synthetic-protected-response',
            'previsit_raw_sha256': hashlib.sha256(raw).hexdigest(),
            'previsit_context': {'payer_id': 'JDNSN', 'inputs': {'service_date': '2026-12-02'},
                'source': {'active_coverages': 2},
                'result': {'payer': 'Medicare of Texas', 'plan': 'MB',
                    'stedi_payer': {'id': 'JDNSN'}, 'payment_mode': 'insurance',
                    'service_date': '2026-12-02', 'ecw_coverage_active': True,
                    'benefits': {'active': None, 'has_secondary': True},
                    'eligibility_failure': {'kind': 'eligibility_rejected', 'codes': ['41']},
                    'codes': [{'code': '99203', 'units': 1}],
                    'selected_ids': [], 'issues': []}}}
    with patch('app.api.routers.commercial_estimator.object_store.get_object_bytes', return_value=raw):
        result = _previsit_result(case)
    assert result['eligibility_failure']['kind'] == 'cms_us_ip_restriction'
    assert result['collection_guidance']['amount_cents'] is None
    case['previsit_raw_sha256'] = '0' * 64
    with patch('app.api.routers.commercial_estimator.object_store.get_object_bytes', return_value=raw):
        assert _previsit_result(case)['eligibility_failure']['kind'] == 'eligibility_rejected'


def test_rejected_medicare_office_collects_assumed_refundable_share():
    from app.api.routers.commercial_flow.commercial_previsit_status import _previsit_result
    result = {'payer': 'Medicare of Texas', 'plan': 'MB', 'stedi_payer': {'id': 'JDNSN'},
              'payment_mode': 'insurance', 'service_date': '2026-12-02',
              'ecw_coverage_active': True, 'benefits': {'active': None},
              'eligibility_failure': {'kind': 'cms_us_ip_restriction', 'codes': ['41']},
              'price_range': {'mode': 'services', 'complete': False,
                  'lines': [{'id': 'office', 'code': '99203', 'units': 1, 'benefits': {}}]},
              'codes': [{'id': 'office', 'code': '99203', 'units': 1}],
              'selected_ids': [], 'issues': []}
    case = {'revision': 2, 'previsit': {'request_state': 'rejected'},
            'visit_review': {'payment_mode': 'insurance'},
            'previsit_context': {'payer_id': 'JDNSN', 'inputs': {'service_date': '2026-12-02',
                                           'place_of_service': '11'},
                'source': {'active_coverages': 2, 'coverage_id': 'synthetic-medicare',
                           'rendering_provider': {'npi': '1234567893'},
                           'coverage_records': [
                               {'id': 'synthetic-medicare', 'order': 1, 'status': 'active',
                                'payer': ['Medicare of Texas']},
                               {'id': 'synthetic-secondary', 'order': 2, 'status': 'active',
                                'payer': ['Blue Cross Blue Shield Tx']}]},
                'result': result}}
    result['coverage_records'] = case['previsit_context']['source']['coverage_records']
    fee = {'allowed_cents': 11960, 'basis': 'medicare_fee_schedule'}
    with patch('app.insurance.medicare_fees.estimate_rate', return_value=fee) as rate:
        projected = _previsit_result(case)
    assert rate.call_count == 1
    assert projected['planning_estimate']['amount_cents'] == 2392
    assert projected['planning_estimate']['collectable'] is False
    assert projected['collection_guidance']['amount_cents'] == 2392
    assert projected['collection_guidance']['basis'] == 'medicare_assumed_office_advance'
    assert projected['encounter_summary']['collect_today_cents'] == 2392
    assert 'refundable' in projected['payment_explanation']['sentence'].casefold()

    tampered = copy.deepcopy(projected)
    tampered['planning_estimate']['amount_cents'] = 2393
    from app.insurance import encounter_summary
    assert encounter_summary.build(tampered, case['visit_review'])['collect_today_cents'] is None

    case['visit_review']['payments'] = {'reference': 'synthetic-receipt', 'amount_cents': 1000}
    with patch('app.insurance.medicare_fees.estimate_rate', return_value=fee):
        after_payment = _previsit_result(case)
    assert after_payment['collection_guidance']['amount_cents'] == 1392
    assert after_payment['encounter_summary']['collect_today_cents'] == 1392
    case['visit_review'].pop('payments')

    case['previsit_context']['result']['billing_protection'] = {'status': 'qmb'}
    with patch('app.insurance.medicare_fees.estimate_rate', return_value=fee):
        protected = _previsit_result(case)
    assert protected.get('planning_estimate') is None
    assert protected['collection_guidance']['amount_cents'] is None

    case['previsit_context']['result'].pop('billing_protection')
    case['previsit_context']['source']['coverage_records'][0]['order'] = 2
    with patch('app.insurance.medicare_fees.estimate_rate', return_value=fee):
        wrong_order = _previsit_result(case)
    assert wrong_order.get('planning_estimate') is None


def test_verified_medicare_office_collects_primary_share_before_blue_cross():
    from app.insurance import amount_explanation, encounter_summary
    from app.insurance.collection import medicare_verified_office

    result = {
        'payer': 'Medicare of Texas', 'plan': 'MB', 'stedi_payer': {'id': 'JDNSN'},
        'payment_mode': 'insurance', 'service_date': '2026-12-02',
        'eligibility_request_state': 'complete',
        'appointment_context': {'place_of_service': '11'},
        'identity': {'status': 'matched', 'binding': 'synthetic-current', 'match_version': 2},
        'benefits': {'active': True, 'original_medicare': True, 'has_secondary': True,
                     'deductible_remaining_cents': 0, 'coinsurance_percent': '20.0',
                     'qmb_status': 'unknown'},
        'coverage_records': [
            {'id': 'blue', 'status': 'active', 'order': 2, 'payer': ['Blue Cross Blue Shield Tx']},
            {'id': 'medicare', 'status': 'active', 'order': 1, 'payer': ['Medicare of Texas']}],
        'insurance_details': {'coverage_id': 'medicare'},
        'selected_ids': ['office'],
        'price_range': {'mode': 'services', 'complete': False, 'lines': [
            {'id': 'office', 'code': '99203', 'units': 1, 'allowed_cents': 11960,
             'unit_allowed_cents': 11960, 'allowed_basis': 'medicare_fee_schedule',
             'rate_effective_from': '2026-11-13', 'rate_resolution': {'status': 'RESOLVED'},
             'benefits': {'active': True, 'deductible_remaining_cents': 0,
                          'coinsurance_percent': '20.0'}}]},
    }
    guidance = {'basis': 'claim_after_service', 'amount_cents': 0,
                'collection_rule': {'mode': 'original_medicare_office_deferral'}}
    medicare_verified_office.apply(result, guidance)
    assert guidance['basis'] == 'medicare_verified_office_advance'
    assert guidance['amount_cents'] == guidance['primary_medicare_share_cents'] == 2392
    result['collection_guidance'] = guidance
    assert encounter_summary.build(result)['collect_today_cents'] == 2392
    assert 'refundable' in amount_explanation.build(result, guidance)['sentence'].casefold()

    paid = {'payments': {'reference': 'synthetic-receipt', 'amount_cents': 1000}}
    after_payment = copy.deepcopy(guidance)
    after_payment.update(amount_cents=0, basis='claim_after_service',
                         collection_rule={'mode': 'original_medicare_office_deferral'})
    medicare_verified_office.apply(result, after_payment, paid)
    assert after_payment['amount_cents'] == 1392
    result['collection_guidance'] = after_payment
    assert encounter_summary.build(result, paid)['collect_today_cents'] == 1392

    for changed in (
        {'benefits': {**result['benefits'], 'qmb_status': 'protected'}},
        {'benefits': {**result['benefits'], 'deductible_remaining_cents': 100}},
        {'benefits': {**result['benefits'], 'medicare_part_b_secondary': {'status': 'reported'}}},
        {'coverage_records': [{**result['coverage_records'][0], 'order': 1},
                              {**result['coverage_records'][1], 'order': 2}]},
        {'card_check': {'status': 'conflict'}},
        {'billing_note': {'kind': 'no_collection'}},
    ):
        assert medicare_verified_office.quote({**result, **changed}) is None
    tampered = copy.deepcopy(result)
    tampered['collection_guidance']['amount_cents'] = 2393
    assert encounter_summary.build(tampered)['collect_today_cents'] is None
    tampered['collection_guidance']['amount_cents'] = 2392
    tampered['collection_guidance']['primary_medicare_share_cents'] = 2393
    assert encounter_summary.build(tampered)['collect_today_cents'] is None


@pytest.mark.parametrize(('override', 'amount'), [
    ('complete', 2392), ('verified_payment', 1392), ('wrong_order', None), ('extra_policy', None),
    ('different_chart', None), ('wrong_day', None), ('wrong_provider', None), ('wrong_identity', None),
    ('different_service', None), ('different_secondary', None), ('qmb', None), ('raw_msp', None),
    ('part_d', 2392), ('medical_other_payer', None), ('matching_secondary', 2392),
    ('card_conflict', None), ('deferral_policy', None), ('copay_only_policy', None),
    ('payer_order_conflict', None), ('secondary_payment', None), ('expired_fee', None),
    ('unresolved_limit', None), ('no_collection', None),
])
def test_prospective_verified_medicare_office_uses_same_bounded_advance(override, amount):
    from app.insurance.collection.medicare_verified_office import prospective_quote

    day, npi, member = '2026-12-02', '1234567893', '1AA2DD3CC45'
    details = {'given_name': 'Pat', 'family_name': 'Example', 'member_id': member,
               'birth_date': '1980-01-01', 'relationship': 'self'}
    first = {'member_id': member, 'insurer_text': 'Medicare of Texas', 'order': 1,
             'source': {'coverage_id': 'synthetic-primary', '_patient_id': 'synthetic-chart'}}
    second = {'member_id': 'EXAMPLE-SECONDARY', 'insurer_text': 'Blue Cross Blue Shield Texas', 'order': 2,
              'source': {'coverage_id': 'synthetic-secondary', '_patient_id': 'synthetic-chart'}}
    details['_prebooking_ecw_policy'] = {**first, 'multiple': True, 'service_date': day, 'active_count': 2,
                                         'other_policies': [second]}
    policy = details['_prebooking_ecw_policy']
    context = {'rendering_npi': npi, 'billing_npi': npi, 'place_of_service': '11'}
    payer = {'stediId': 'CMS', 'displayName': 'National Centers for Medicare & Medicaid Services'}
    provider = {'npi': npi}
    raw = ('ST*271*0001~HL*1**20*1~NM1*PR*2*CMS*****PI*CMS~'
           f'HL*2*1*21*1~NM1*1P*2*EXAMPLE CLINIC*****XX*{npi}~'
           f'HL*3*2*22*0~NM1*IL*1*EXAMPLE*PAT****MI*{member}~DMG*D8*19800101~'
           'EB*1*IND*30*MB~EB*C*IND*30*MB**29*0~EB*A*IND*30*MB****.2~SE*11*0001~')
    payload = {'id': 'ec_synthetic-medical', 'payerId': 'CMS', 'payer': {'identification': 'CMS'},
               'provider': provider.copy(), 'x12': raw, 'subscriber': {
                   'memberId': member, 'dateOfBirth': details['birth_date'],
                   'name': {'person': {'firstName': 'Pat', 'lastName': 'Example'}}},
               'plans': [{'benefits': {'statuses': [{'insuranceType': 'MEDICARE_PART_B',
                   'status': 'ACTIVE_COVERAGE', 'service': {'system': 'STC', 'value': '30'}}]}}]}
    comparison = {'status': 'matched', 'binding': 'synthetic-current', 'match_version': 2}
    terms = {'active': True, 'deductible_remaining_cents': 0, 'coinsurance_percent': '20.0'}
    benefits = {**terms, 'original_medicare': True, 'has_secondary': True, 'qmb_status': 'unknown'}
    line = {'id': 'office', 'code': '99203', 'units': 1}
    priced = {**line, 'allowed_cents': 11960, 'unit_allowed_cents': 11960,
              'allowed_basis': 'medicare_fee_schedule', 'rate_effective_from': '2026-11-13',
              'rate_resolution': {'status': 'RESOLVED'}, 'benefits': terms}
    price = {'mode': 'services', 'lines': [priced]}
    review, protection, clinic_policy = {}, {}, {}
    if override == 'verified_payment': review['payments'] = {'reference': 'synthetic', 'amount_cents': 1000}
    if override == 'wrong_order': second['order'] = 1
    if override == 'extra_policy': policy['active_count'] = 3
    if override == 'different_chart': second['source']['_patient_id'] = 'different-chart'
    if override == 'wrong_day': policy['service_date'] = '2026-12-01'
    if override == 'wrong_provider': payload['provider']['npi'] = '1234567894'
    if override == 'wrong_identity': payload['subscriber']['memberId'] = '1AB2DD3CC45'
    if override == 'different_service': priced['code'] = '99204'
    if override == 'different_secondary': second['insurer_text'] = 'Example Commercial'
    if override == 'qmb': protection['status'] = 'qmb'
    if override == 'raw_msp': payload['x12'] = raw.replace('SE*11*0001~', 'EB*R*IND*30*MB~SE*12*0001~')
    if override == 'part_d':
        payload['x12'] = raw.replace('SE*11*0001~', 'EB*R**88*OT~SE*12*0001~')
        payload['plans'][0]['benefits']['otherOrAdditionalPayer'] = [{
            'insuranceType': 'PRESCRIPTION_DRUG_COVERAGE', 'service': {'system': 'STC', 'value': '88'}}]
    if override in {'medical_other_payer', 'matching_secondary'}:
        role = 'PRIMARY_PAYER' if override == 'medical_other_payer' else 'SECONDARY_PAYER'
        payload['plans'][0]['benefits']['otherOrAdditionalPayer'] = [{
            'service': {'system': 'STC', 'value': '30'}, 'relatedEntities': [{
                'type': role, 'name': {'organization': second['insurer_text']}}]}]
    if override == 'card_conflict': payload['_prebooking_card_financial_conflict'] = True
    if override == 'deferral_policy': clinic_policy['mode'] = 'defer_to_claim'
    if override == 'copay_only_policy': clinic_policy['mode'] = 'collect_verified_copay'
    if override == 'payer_order_conflict': payload['_prebooking_medicare_order_reported'] = True
    if override == 'secondary_payment': payload['_verified_coordination'] = {'mode': 'verified_secondary_percentage'}
    if override == 'expired_fee': priced['rate_effective_to'] = '2026-11-30'
    if override == 'unresolved_limit': terms['unresolved_limit_ids'] = ['benefit-limit']
    if override == 'no_collection': review['billing_note'] = {'kind': 'no_collection'}
    decision = prospective_quote(details, context, payer, provider, payload, day, [line], benefits,
                                 comparison, price, review, protection, clinic_policy)
    assert (decision or {}).get('amount_cents') == amount
    if amount is not None:
        assert decision['basis'] == 'medicare_verified_office_advance'
        assert 'refund' in decision['reason'].lower()


def test_cms_271_networkless_part_b_terms_reach_saved_benefits():
    from app.api.routers import commercial_estimator as api

    payload = {'payerId': 'CMS', 'subscriber': {'memberId': 'SYNTHETIC-MBI',
        'dateOfBirth': '1950-01-01', 'name': {'person': {'firstName': 'Pat', 'lastName': 'Example'}}},
        'plans': [{'name': 'Original Medicare Part B', 'benefits': {
            'statuses': [{'status': 'ACTIVE_COVERAGE', 'service': {'system': 'STC', 'value': '98'}}],
            'deductible': [{'amount': '150', 'coverageLevel': 'INDIVIDUAL',
                'timePeriod': 'REMAINING', 'service': {'system': 'STC', 'value': '30'}}],
            'coInsurance': [{'percent': '0.2', 'coverageLevel': 'INDIVIDUAL',
                'service': {'system': 'STC', 'value': '98'}}]}}]}
    coverage = {'active_coverages': 1, 'relationship': '18', 'member_id': 'SYNTHETIC-MBI',
        'subscriber_first': 'Pat', 'subscriber_last': 'Example', 'subscriber_birth_date': '1950-01-01',
        'patient_first': 'Pat', 'patient_last': 'Example', 'patient_birth_date': '1950-01-01'}
    benefits = api._previsit_benefits(payload, coverage, '2026-11-16', ['98', '30'])
    assert benefits['active'] is True
    assert benefits['identity']['status'] == 'matched'
    assert benefits['plan_details']['names'] == ['Original Medicare Part B']
    assert benefits['deductible_remaining_cents'] == 15000
    assert benefits['coinsurance_percent'] == '20.0'
    assert benefits['network_status'] == 'unknown'
    commercial = api._previsit_benefits({**payload, 'payerId': 'EXAMPLE'}, coverage,
                                         '2026-11-16', ['98', '30'])
    assert commercial['deductible_remaining_cents'] is None
    assert commercial['coinsurance_percent'] is None


def test_texas_mac_cms_response_keeps_part_b_office_terms_separate_from_part_a():
    from app.api.routers import commercial_estimator as api

    service = lambda code: {'system': 'STC', 'value': code}
    payload = {'payerId': '04412', 'payer': {'name': {'organization': 'CMS'}},
        'subscriber': {'memberId': 'SYNTHETIC-MBI', 'dateOfBirth': '1950-01-01',
            'name': {'person': {'firstName': 'Pat', 'lastName': 'Example'}},
            'dates': {'service': {'start': '2026-11-19'}}},
        'plans': [{'benefits': {
            'statuses': [{'status': 'INACTIVE', 'service': service('88')},
                         {'status': 'ACTIVE_COVERAGE', 'insuranceType': 'MEDICARE_PART_A', 'service': service('30')},
                         {'status': 'ACTIVE_COVERAGE', 'insuranceType': 'MEDICARE_PART_B', 'service': service('30')},
                         {'status': 'ACTIVE_COVERAGE', 'insuranceType': 'MEDICARE_PART_B', 'service': service('98')}],
            'deductible': [{'amount': '1736', 'insuranceType': 'MEDICARE_PART_A',
                            'coverageLevel': 'INDIVIDUAL', 'timePeriod': 'REMAINING', 'service': service('30')},
                           {'amount': '283', 'insuranceType': 'MEDICARE_PART_B',
                            'coverageLevel': 'INDIVIDUAL', 'timePeriod': 'CALENDAR_YEAR', 'service': service('30')},
                           {'amount': '0', 'insuranceType': 'MEDICARE_PART_B',
                            'coverageLevel': 'INDIVIDUAL', 'timePeriod': 'REMAINING', 'service': service('30')}],
            'coInsurance': [{'percent': '0.2', 'insuranceType': 'MEDICARE_PART_B',
                             'coverageLevel': 'INDIVIDUAL', 'timePeriod': 'VISIT', 'service': service('30')}]}}]}
    coverage = {'active_coverages': 1, 'relationship': '18', 'member_id': 'SYNTHETIC-MBI',
        'subscriber_first': 'Pat', 'subscriber_last': 'Example', 'subscriber_birth_date': '1950-01-01',
        'patient_first': 'Pat', 'patient_last': 'Example', 'patient_birth_date': '1950-01-01'}
    benefits = api._previsit_benefits(payload, coverage, '2026-11-19', ['98', '30'],
        inputs={'reason': 'New patient evaluation', 'visit_type': 'new', 'service_date': '2026-11-19',
                'place_of_service': '11', 'lines': [{'code': '99203', 'units': 1}]}, source={})
    assert benefits['original_medicare'] is True
    assert benefits['active'] is True
    assert benefits['coverage_status_conflict'] is False
    assert benefits['deductible_annual_cents'] == 28300
    assert benefits['deductible_remaining_cents'] == 0
    assert benefits['coinsurance_percent'] == '20.0'
    assert benefits['network_status'] == 'unknown'
    assert not api.stedi_payers.original_medicare_271({**payload, 'payer': {'name': {'organization': 'Other'}}})


def _run(payer: dict, *, source: dict | None = None, enrollment: str = 'MISSING',
         direct_origin: bool = False) -> tuple[dict, SimpleNamespace]:
    result = {'issues': [], 'payer': payer.get('displayName')}
    case = {'id': 'synthetic-case'}
    async def thread(fn, *args):
        return fn(*args)
    class FakeClient:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_):
            return None
    async def pending(*_):
        raise httpx.ReadTimeout('synthetic interruption before any payer request')
    api = SimpleNamespace(stedi_payers=stedi_payers,
        run_in_threadpool=thread, _save=lambda value, *_: value,
        _finish_previsit=lambda *_: None, _previsit_benefits=lambda *_: {'active': None},
        _start_previsit_recovery=AsyncMock(return_value=result),
        _enrollment_failure=_enrollment_failure,
        collection_event=lambda *_, **__: None,
        _post_stedi_eligibility=AsyncMock(side_effect=pending),
        httpx=SimpleNamespace(AsyncClient=lambda **_: FakeClient(), Timeout=lambda *_ , **__: None,
                              HTTPError=httpx.HTTPError),
        stedi_request_body=lambda *_: {})
    enrollment_call = AsyncMock(return_value={'status': enrollment,
        'reason_code': 'enrollment_missing' if enrollment == 'MISSING' else 'enrollment_live'})
    api.stedi_payers = SimpleNamespace(**{name: getattr(stedi_payers, name) for name in
        ('original_medicare_route', 'original_medicare_routing_conflict', 'enrollment_required')},
        eligibility_enrollment=enrollment_call)
    provider = {'rendering_npi': '1111111111', 'rendering_first': 'Example',
                'rendering_last': 'Doctor', 'billing_npi': '2222222222'}
    asyncio.run(submit_previsit_eligibility(api, payer=payer, provider=provider,
        api_key='synthetic-key', session={'practice_id': 'synthetic-practice',
            'intake': {'id': 'synthetic-intake'}, 'direct_stedi_origin': direct_origin}, case=case, result=result,
        coverage={}, inputs={'service_date': '2026-10-14'},
        source={'_request_ip_chain': '192.0.2.1', **(source or {})},
        background_tasks=None, requested_stc=['98'], body={}, basic_body={}))
    return result, api


def _payer(route: str, support: str = 'SUPPORTED') -> dict:
    return {'stediId': route, 'displayName': route,
            'transactionSupport': {'eligibilityCheck': support}}


def test_original_medicare_hets_uses_billing_npi_and_blocks_incomplete_attestation():
    result, api = _run(_payer('CMS'))
    api.stedi_payers.eligibility_enrollment.assert_awaited_once_with('CMS', '2222222222', 'synthetic-key')
    api._post_stedi_eligibility.assert_not_awaited()
    assert result['enrollment']['route'] == 'original_medicare_hets'
    assert 'CMS HETS' in result['eligibility_failure']['detail']
    assert 'attestation' in result['eligibility_failure']['action']


def test_enrolled_original_medicare_enters_normal_eligibility_submission():
    _, api = _run(_payer('CMS'), enrollment='LIVE')
    api.stedi_payers.eligibility_enrollment.assert_awaited_once_with('CMS', '2222222222', 'synthetic-key')
    api._post_stedi_eligibility.assert_awaited_once()


def test_current_stedi_cms_route_uses_billing_enrollment():
    payer = {**_payer('JDNSN', 'ENROLLMENT_REQUIRED'), 'primaryPayerId': 'CMS'}
    result, api = _run(payer, enrollment='LIVE')
    api.stedi_payers.eligibility_enrollment.assert_awaited_once_with('JDNSN', '2222222222', 'synthetic-key')
    api._post_stedi_eligibility.assert_awaited_once()
    assert api._post_stedi_eligibility.await_args.args[1]['X-Forwarded-For'] == '192.0.2.1'
    assert result['enrollment']['route'] == 'original_medicare_hets'
    assert insurance_product.classify([], payer_id='JDNSN') == 'original_medicare'


def test_cms_skips_paid_request_when_origin_trace_is_missing():
    result, api = _run(_payer('JDNSN', 'ENROLLMENT_REQUIRED'),
                       source={'_request_ip_chain': None}, enrollment='LIVE')
    assert result['eligibility_failure']['kind'] == 'request_trace_unavailable'
    api._post_stedi_eligibility.assert_not_awaited()


def test_direct_scheduled_cms_request_uses_stedi_caller_ip_without_forged_header():
    _, api = _run(_payer('JDNSN', 'ENROLLMENT_REQUIRED'),
                  source={'_request_ip_chain': None}, enrollment='LIVE', direct_origin=True)
    api._post_stedi_eligibility.assert_awaited_once()
    assert 'X-Forwarded-For' not in api._post_stedi_eligibility.await_args.args[1]


def test_live_texas_part_b_enrollment_unblocks_cms_for_same_billing_npi():
    requests = []
    def handler(request):
        requests.append(request)
        assert set(request.url.params.get_list('payerIds')) == {'JDNSN', 'TPTWE'}
        return httpx.Response(200, json={'items': [
            {'status': 'LIVE', 'payer': {'stediPayerId': 'TPTWE'},
             'provider': {'npi': '0000000000'},
             'transactions': {'eligibilityCheck': {'enroll': True}}},
            {'status': 'LIVE', 'payer': {'stediPayerId': 'TPTWE'},
             'provider': {'npi': '2222222222'},
             'transactions': {'eligibilityCheck': {'enroll': True}}}]})
    enrollment = asyncio.run(stedi_payers.eligibility_enrollment('JDNSN', '2222222222',
        'synthetic-key', transport=httpx.MockTransport(handler)))
    assert enrollment == {'status': 'LIVE', 'reason_code': 'enrollment_live'}
    assert len(requests) == 1


def test_recorded_texas_part_b_id_routes_to_cms_but_advantage_does_not():
    def handler(request):
        return httpx.Response(200, json={'items': [{'payer': {'stediId': 'JDNSN',
            'primaryPayerId': 'CMS', 'displayName': 'National Centers for Medicare & Medicaid Services',
            'coverageTypes': ['medical'],
            'transactionSupport': {'eligibilityCheck': 'ENROLLMENT_REQUIRED'}}}]})
    route = asyncio.run(stedi_payers.search_payer('Medicare Texas Part B', ['04412'],
        'synthetic-key', plan='MB', transport=httpx.MockTransport(handler)))
    assert route['stediId'] == 'JDNSN'
    assert stedi_payers.original_medicare_route({'stediId': 'TPTWE'})
    assert insurance_product.classify([], payer_id='TPTWE') == 'original_medicare'


@pytest.mark.parametrize('route,plan', [
    ('KMQTZ', 'RPPO-UHC Complete Care Support TX-1A'),
    ('87726', 'UnitedHealthcare Group Medicare Advantage PPO'),
    ('87726', 'UnitedHealthcare Medicare Advantage HMO'),
    ('87726', 'UnitedHealthcare Medicare Advantage D-SNP'),
    ('QDTRP', 'BCBS Texas PPO'),
    ('OTHERMA', 'Other Medicare Advantage HMO'),
    ('OTHERCOMM', 'Other commercial PPO'),
])
def test_other_payer_routes_do_not_inherit_cms_hets_enrollment(route: str, plan: str):
    result, api = _run(_payer(route), source={'plan': plan, 'payer': route})
    api.stedi_payers.eligibility_enrollment.assert_not_awaited()
    api._post_stedi_eligibility.assert_awaited_once()
    assert not result.get('eligibility_failure')


def test_other_payer_enrollment_uses_its_own_route_and_provider():
    result, api = _run(_payer('OTHERMA', 'ENROLLMENT_REQUIRED'),
                       source={'plan': 'Other Medicare Advantage HMO'})
    api.stedi_payers.eligibility_enrollment.assert_awaited_once_with(
        'OTHERMA', '1111111111', 'synthetic-key')
    assert result['enrollment']['route'] == 'payer_specific_eligibility'


def test_stale_part_b_code_cannot_send_known_ma_issuer_to_hets():
    assert stedi_payers.original_medicare_routing_conflict(_payer('CMS'),
        product='RPPO-UHC Complete Care Support TX-1A', issuer='UnitedHealthcare')
    result, api = _run(_payer('CMS'), source={'plan': 'RPPO-UHC Complete Care Support TX-1A',
                                            'payer': 'UnitedHealthcare'})
    assert result['eligibility_failure']['kind'] == 'payer_routing_unresolved'
    api.stedi_payers.eligibility_enrollment.assert_not_awaited()
    api._post_stedi_eligibility.assert_not_awaited()


def test_group_hmo_dsnp_and_original_medicare_product_classification():
    assert insurance_product.classify(['RPPO-UHC Complete Care Support TX-1A']) == 'medicare_advantage_regional_ppo'
    assert insurance_product.classify(['UnitedHealthcare Group Medicare Advantage PPO']) == 'medicare_advantage_group_ppo'
    assert insurance_product.classify(['LPPO-UNITEDHEALTHCARE GROUP MEDICARE ADVANTAGE (PP']) == 'medicare_advantage_group_ppo'
    assert insurance_product.classify(['UnitedHealthcare Medicare Advantage HMO']) == 'medicare_advantage_hmo'
    assert insurance_product.classify(['UnitedHealthcare Medicare Advantage D-SNP']) == 'medicare_advantage_dsnp'
    assert insurance_product.classify([], payer_id='CMS') == 'original_medicare'
