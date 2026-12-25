"""Synthetic regressions for scoped evidence and money calculations; no payer calls."""
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch
import json

import httpx
import pytest
from fastapi import HTTPException
from app.insurance import collection_guidance, commercial, ecw_backend, visit_estimate
from app.api.routers import commercial_estimator as api
from testing.synthetic_policy import ADVANCE_POLICY

DAY = date.today().isoformat()


def test_non_office_procedures_keep_their_configured_or_diagnostic_service_type():
    assert visit_estimate.service_type('11104', {}) == '2'
    assert visit_estimate.service_type('62270', {}) == '2'
    assert visit_estimate.service_type('95886', {}) == '73'
    assert visit_estimate.service_type('72195', {}) == '62'
    assert visit_estimate.service_type('11104', {'service_type_by_code': {'11104': '98'}}) == '98'


def test_pelvis_mri_does_not_inherit_office_coinsurance():
    raw = payload()
    raw['benefitsInformation'][-1]['serviceTypeCodes'] = ['98']
    benefits = commercial.normalize_stedi_271(raw, '98', True)
    codes = [{'id': 'office', 'code': '99203', 'units': 1},
             {'id': 'mri', 'code': '72195', 'units': 1}]
    rates = [{'code': row['code'], 'allowed_cents': 10000,
              'source_reference': 'library:synthetic-rate'} for row in codes]
    result = visit_estimate.price_lines(codes, rates, benefits,
        {'cost_share': 'payer_returned'}, payload=raw, service_date=DAY)
    office, mri = result['lines']
    assert office['benefits']['coinsurance_percent'] == '20.00'
    assert mri['benefits']['resolved_service_type'] == '62'
    assert mri['benefits']['coinsurance_percent'] is None
    assert result['complete'] is False


def test_booked_pelvis_mri_requests_its_own_service_category():
    assert api._previsit_service_types({'lines': [
        {'code': '99203', 'service_status': 'scheduled'},
        {'code': '72195', 'service_status': 'scheduled'}]}) == ['98', '62', '30']


def test_selected_pelvis_mri_carries_mri_category_into_fresh_inquiry():
    from app.api.routers.commercial_flow.commercial_previsit_service_scope import reviewed_service_types
    case = {'previsit_context': {'source': {'appointment_id': 'synthetic-visit'},
            'inputs': {'service_date': DAY}, 'result': {'codes': [
                {'id': 'office', 'code': '99203'}, {'id': 'mri', 'code': '72195'}]}},
            'visit_review': {'context_token': 'synthetic-context',
                             'selected_ids': ['office', 'mri']}}
    assert reviewed_service_types([case], 'synthetic-visit', DAY, 'synthetic-context') == ['98', '62']


def test_booked_ncs_alternatives_price_independently_from_diagnostic_terms():
    raw = payload()
    raw['benefitsInformation'][-1]['serviceTypeCodes'] = ['73']
    raw['benefitsInformation'].append({'code': 'B', 'serviceTypeCodes': ['98'],
        'coverageLevelCode': 'IND', 'inPlanNetworkIndicatorCode': 'Y',
        'timeQualifierCode': '7', 'benefitAmount': '90'})
    identity = {'status': 'matched', 'binding': 'synthetic-member', 'match_version': 2}
    benefits = {**commercial.normalize_stedi_271(raw, '73', True), 'identity': identity,
                'network_status': 'in_network', 'network_source': 'clinic_library_contract'}
    choices = api._previsit_codes({'reason': 'EMG/NCS booked', 'lines': []})
    rates = [{'code': row['code'], 'allowed_cents': 10000 + index * 2000}
             for index, row in enumerate(choices)]
    priced = visit_estimate.price_lines(choices, rates, benefits, {'cost_share': 'payer_returned'},
        payload=raw, service_date=DAY, alternatives=True)
    assert priced['mode'] == 'alternatives'
    assert len(priced['lines']) == 7
    assert all(line['benefits']['copay_cents'] is None for line in priced['lines'])
    assert all(line['benefit_basis'] == 'Service category 73' for line in priced['lines'])
    assert priced['allowed_min_cents'] == 10000 and priced['allowed_max_cents'] == 22000
    planning = visit_estimate.planning_estimate(priced, benefits, identity)
    assert priced['complete'] and planning['min_cents'] == 6000 and planning['max_cents'] == 8000
    assert planning['amount_cents'] is None and planning['collectable'] is False


def payload():
    base = {'coverageLevelCode': 'IND', 'inPlanNetworkIndicatorCode': 'Y', 'serviceTypeCodes': ['30']}
    return {'subscriber': {'memberId': 'M123', 'firstName': 'Pat', 'lastName': 'Example',
                           'dateOfBirth': '1980-01-01'}, 'benefitsInformation': [
        {**base, 'code': '1', 'planCoverageDescription': 'Choice Medical'},
        {**base, 'code': 'C', 'timeQualifierCode': '29', 'benefitAmount': '50'},
        {**base, 'code': 'G', 'timeQualifierCode': '29', 'benefitAmount': '80'},
        {**base, 'code': 'A', 'benefitPercent': '.20', 'authOrCertIndicator': 'N',
         'additionalInformation': [{'description': 'No referral required'}]},
    ]}


def test_out_of_pocket_maximum_is_reported_only_from_a_unique_plan_wide_limit():
    raw = payload()
    annual = {'coverageLevelCode': 'IND', 'inPlanNetworkIndicatorCode': 'Y',
              'serviceTypeCodes': ['30'], 'code': 'G', 'timeQualifierCode': '23',
              'benefitAmount': '1000'}
    raw['benefitsInformation'].append(annual)
    terms = commercial.normalize_stedi_271(raw, '98', True)
    assert terms['oop_annual_cents'] == 100000
    assert terms['oop_annual_id'] == 'benefitsInformation[4]'
    raw['benefitsInformation'].append({**annual, 'benefitAmount': '2000'})
    assert commercial.normalize_stedi_271(raw, '98', True)['oop_annual_cents'] is None


def test_family_remaining_balances_fill_missing_individual_calculation_without_relabeling_source():
    raw = payload()
    for row in raw['benefitsInformation']:
        if row.get('code') in {'C', 'G'}:
            row['coverageLevelCode'] = 'FAM'
            row['benefitAmount'] = '0' if row['code'] == 'C' else '1805.50'
        elif row.get('code') == 'A':
            row['benefitPercent'] = '0'
    benefits = commercial.normalize_stedi_271(raw, '98', True, service_date=DAY)
    assert benefits['deductible_remaining_cents'] is None
    assert benefits['oop_remaining_cents'] is None
    priced_visit = visit_estimate.price_lines([{'id': 'visit', 'code': '99203', 'units': 1}],
        [{'code': '99203', 'allowed_cents': 10036, 'source_reference': 'synthetic-contract'}],
        benefits, {'cost_share': 'payer_returned'}, payload=raw, service_date=DAY)
    terms = priced_visit['lines'][0]['benefits']
    assert priced_visit['complete'] and priced_visit['patient_min_cents'] == 0
    assert terms['deductible_remaining_cents'] == 0
    assert terms['oop_remaining_cents'] == 180550
    assert terms['deductible_balance_scope'] == terms['oop_balance_scope'] == 'family_fallback'
    identity = {'status': 'matched', 'binding': 'synthetic-member', 'match_version': 2}
    benefits.update(identity=identity, network_status='in_network',
                    network_source='clinic_library_contract')
    guidance = collection_guidance.build({'payer': 'UnitedHealthcare', 'service_date': DAY,
        'checked_at': DAY + 'T12:00:00Z', 'appointment_context': {'place_of_service': '11'},
        'benefits': benefits, 'identity': identity, 'price_range': priced_visit,
        'payment_mode': 'insurance', 'collection_policy': ADVANCE_POLICY,
        'codes': [{'id': 'visit', 'code': '99203', 'units': 1}],
        'service_selection_status': 'approved'})
    assert guidance['amount_cents'] == 0
    raw['benefitsInformation'].append({'code': 'G', 'coverageLevelCode': 'IND',
        'inPlanNetworkIndicatorCode': 'Y', 'serviceTypeCodes': ['30'],
        'timeQualifierCode': '29', 'benefitAmount': '10'})
    individual = visit_estimate.price_lines([{'id': 'visit', 'code': '99203', 'units': 1}],
        [{'code': '99203', 'allowed_cents': 10036, 'source_reference': 'synthetic-contract'}],
        commercial.normalize_stedi_271(raw, '98', True, service_date=DAY),
        {'cost_share': 'payer_returned'}, payload=raw, service_date=DAY)['lines'][0]['benefits']
    assert individual['oop_remaining_cents'] == 1000
    assert individual.get('oop_balance_scope') != 'family_fallback'


def test_met_family_deductible_prevents_charging_positive_individual_balance():
    raw = payload()
    raw['benefitsInformation'].append({**raw['benefitsInformation'][1],
        'coverageLevelCode': 'FAM', 'benefitAmount': '0'})
    benefits = commercial.normalize_stedi_271(raw, '98', True, service_date=DAY)
    priced = visit_estimate.price_lines([{'id': 'visit', 'code': '99204', 'units': 1}],
        [{'code': '99204', 'allowed_cents': 10000,
          'source_reference': 'synthetic-contract'}], benefits,
        {'cost_share': 'payer_returned'}, payload=raw, service_date=DAY)
    assert benefits['deductible_remaining_cents'] == 5000
    assert benefits['family_deductible_remaining_cents'] == 0
    assert priced['complete']
    assert priced['patient_max_cents'] == 2000
    assert priced['lines'][0]['benefits']['deductible_balance_scope'] == 'family_met'


def test_conflicting_family_remaining_rows_do_not_fill_member_balance():
    raw = payload()
    rows = raw['benefitsInformation']
    for row in rows:
        if row.get('code') in {'C', 'G'}:
            row['coverageLevelCode'] = 'FAM'
    rows.append({**rows[2], 'benefitAmount': '40'})
    benefits = commercial.normalize_stedi_271(raw, '98', True, service_date=DAY)
    priced_visit = visit_estimate.price_lines([{'id': 'visit', 'code': '99203', 'units': 1}],
        [{'code': '99203', 'allowed_cents': 10000, 'source_reference': 'synthetic-contract'}],
        benefits, {'cost_share': 'payer_returned'}, payload=raw, service_date=DAY)
    assert priced_visit['complete'] is False
    assert priced_visit['lines'][0]['benefits'].get('oop_balance_scope') != 'family_fallback'


def test_full_individual_deductible_prices_office_despite_conflicting_post_deductible_rates():
    identity = {'status': 'matched', 'binding': 'synthetic-member', 'match_version': 2}
    terms = {'active': True, 'service_date_matches': True, 'coverage_level': 'individual',
             'network_status': 'in_network', 'network_source': 'clinic_library_contract',
             'identity': identity, 'deductible_applies': True,
             'deductible_default_source': 'clinic_in_network_policy',
             'deductible_remaining_cents': 100000, 'deductible_id': 'synthetic-deductible',
             'oop_remaining_cents': 78417, 'oop_id': 'synthetic-oop',
             'copay_cents': None, 'coinsurance_percent': None,
             'review_reasons': [
                 'The insurer returned different coinsurance rows for this service. Their percentages or visit conditions differ, and the reply did not identify which one applies to this visit.',
                 'Confirm which copay or coinsurance term applies, including any visit-count conditions.'],
             'requires_review': True}
    codes = [{'id': 'office', 'code': '99203', 'units': 1}]
    rate = [{'code': '99203', 'allowed_cents': 10117,
             'basis': 'clinic_contract', 'source_reference': 'library:synthetic-rate'}]
    priced = visit_estimate.price_lines(codes, rate, terms, {'cost_share': 'payer_returned'},
                                        service_date=DAY)
    assert priced['complete'] is True
    assert priced['patient_min_cents'] == priced['patient_max_cents'] == 10117
    assert priced['lines'][0]['calculation']['coinsurance_base_cents'] == 0
    assert priced['lines'][0]['calculation']['coinsurance_percent'] is None
    assert priced['lines'][0]['benefits']['coinsurance_percent'] is None
    result = {
        'payer': 'Synthetic insurer', 'service_date': DAY, 'checked_at': DAY + 'T12:00:00Z',
        'appointment_context': {'place_of_service': '11'}, 'payment_mode': 'insurance',
        'benefits': terms, 'identity': identity, 'price_range': priced, 'codes': codes,
        'collection_policy': ADVANCE_POLICY, 'service_selection_status': 'approved'}
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 10117
    assert 'Refundable advance' in guidance['reason']

    for change in ({'deductible_remaining_cents': 10000}, {'oop_remaining_cents': 10000},
                   {'deductible_applies': False},
                   {'review_reasons': [*terms['review_reasons'], 'Confirm a benefit limit.']}):
        unsafe = visit_estimate.price_lines(codes, rate, {**terms, **change},
            {'cost_share': 'payer_returned'}, service_date=DAY)
        assert unsafe['complete'] is False


def test_bcbstx_epo_specialist_uses_deductible_then_coinsurance_only_without_copay():
    raw = payload()
    raw['payerId'] = 'QDTRP'
    base = {'coverageLevelCode': 'IND', 'inPlanNetworkIndicatorCode': 'Y',
            'serviceTypeCodes': ['98']}
    raw['benefitsInformation'][1]['benefitAmount'] = '1000'
    raw['benefitsInformation'][2]['benefitAmount'] = '784.17'
    raw['plans'] = [{'name': 'BC PPO INCENTIVE', 'benefits': {'coInsurance': [
        {'coverageLevel': 'INDIVIDUAL', 'network': {'indicator': 'Y'},
         'service': {'system': 'STC', 'value': '98'}, 'benefitPercent': percent,
         'messages': notes}
        for percent, notes in [('.15', ['SPECIALIST', 'EPO NETWORK']),
                               ('.25', ['SPECIALIST', 'PAR NETWORK']),
                               ('0', ['EPO NETWORK', 'PAR NETWORK'])]]}}]
    raw['benefitsInformation'][3:] = [
        {**base, 'code': 'B', 'benefitAmount': '20', 'messages': ['PRIMARY CARE']},
        {**base, 'code': 'C', 'benefitAmount': '0', 'messages': ['PRIMARY CARE']},
    ]
    terms = commercial.normalize_stedi_271(raw, '98', True, service_date=DAY,
        office_service_types=['98', 'BQ', 'BY', '1'], place_of_service='11',
        provider_specialties=['Neurology'])
    rates = [{'code': '99203', 'allowed_cents': 10117, 'basis': 'clinic_contract',
              'source_reference': 'synthetic-contract'}]
    rules = {'cost_share': 'payer_returned', 'bcbstx_epo_office': True,
             'office_service_types': ['98', 'BQ', 'BY', '1'], 'place_of_service': '11',
             'provider_specialties': ['Neurology']}

    def estimate(remaining: str, *, copay: bool = False, epo: bool = True, verified: bool = True):
        case = deepcopy(raw)
        case['benefitsInformation'][1]['benefitAmount'] = remaining
        if copay:
            case['benefitsInformation'].append({**base, 'code': 'B', 'benefitAmount': '40',
                                                'messages': ['SPECIALIST']})
        if not epo:
            case['plans'][0]['benefits']['coInsurance'] = [row for row in case['plans'][0]['benefits']['coInsurance']
                if row.get('messages') != ['SPECIALIST', 'EPO NETWORK']]
        return visit_estimate.price_lines([{'id': 'office', 'code': '99203', 'units': 1}], rates,
            {**terms, 'network_status': 'in_network' if verified else 'unknown'},
            {**rules, 'bcbstx_epo_office': verified}, payload=case, service_date=DAY)

    full = estimate('1000')
    assert full['complete'] and full['patient_min_cents'] == 10117
    assert full['lines'][0]['calculation']['coinsurance_percent'] == '15.00'
    assert full['lines'][0]['calculation']['coinsurance_base_cents'] == 0
    identity = {'status': 'matched', 'binding': 'synthetic-member', 'match_version': 2}
    guidance = collection_guidance.build({
        'payer': 'Blue Cross Blue Shield Tx', 'service_date': DAY,
        'checked_at': DAY + 'T12:00:00Z', 'appointment_context': {'place_of_service': '11'},
        'payment_mode': 'insurance', 'benefits': {**terms, 'identity': identity,
            'network_source': 'clinic_library_contract'}, 'identity': identity,
        'price_range': full, 'codes': [{'id': 'office', 'code': '99203', 'units': 1}],
        'collection_policy': ADVANCE_POLICY, 'service_selection_status': 'approved'})
    assert guidance['amount_cents'] == 10117
    partial = estimate('50')
    assert partial['complete'] and partial['patient_min_cents'] == 5768
    assert partial['lines'][0]['calculation']['coinsurance_base_cents'] == 5117
    family = deepcopy(raw)
    family['benefitsInformation'] = [row for row in family['benefitsInformation']
        if row.get('code') not in {'C', 'G'} or row.get('serviceTypeCodes') != ['30']]
    family['benefitsInformation'].extend([
        {'code': kind, 'coverageLevelCode': 'FAM', 'inPlanNetworkIndicatorCode': 'Y',
         'serviceTypeCodes': ['30'], 'timeQualifierCode': '29', 'benefitAmount': amount}
        for kind, amount in [('C', '2000'), ('G', '2154.74')]])
    family_quote = visit_estimate.price_lines([{'id': 'office', 'code': '99203', 'units': 1}],
        rates, terms, rules, payload=family, service_date=DAY)
    assert family_quote['complete'] and family_quote['patient_min_cents'] == 10117
    assert family_quote['lines'][0]['benefits']['deductible_balance_scope'] == 'family_fallback'
    family_terms = commercial.normalize_stedi_271(family, '98', True, service_date=DAY,
        office_service_types=['98', 'BQ', 'BY', '1'], place_of_service='11',
        provider_specialties=['Neurology'])
    family_guidance = collection_guidance.build({
        'payer': 'Blue Cross Blue Shield Tx', 'service_date': DAY,
        'checked_at': DAY + 'T12:00:00Z', 'appointment_context': {'place_of_service': '11'},
        'payment_mode': 'insurance', 'benefits': {**family_terms, 'identity': identity,
            'network_source': 'clinic_library_contract'}, 'identity': identity,
        'price_range': family_quote, 'codes': [{'id': 'office', 'code': '99203', 'units': 1}],
        'collection_policy': ADVANCE_POLICY, 'service_selection_status': 'approved'})
    assert family_guidance['amount_cents'] == 10117
    assert 'family remaining balance' in family_guidance['reason']
    assert not estimate('50', copay=True)['lines'][0]['benefits'].get('deductible_default_source') == 'bcbstx_epo_no_copay_rule'
    assert estimate('50', epo=False)['lines'][0]['benefits'].get('deductible_default_source') != 'bcbstx_epo_no_copay_rule'
    assert not estimate('50', verified=False)['complete']
    conditional = deepcopy(raw)
    conditional['plans'][0]['benefits']['coInsurance'].append({
        'coverageLevel': 'INDIVIDUAL', 'network': {'indicator': 'Y'},
        'service': {'system': 'STC', 'value': '98'}, 'benefitPercent': '.10',
        'messages': ['SPECIALIST', 'AFTER FIRST VISIT']})
    conditional_quote = visit_estimate.price_lines([{'id': 'office', 'code': '99203', 'units': 1}],
        rates, terms, rules, payload=conditional, service_date=DAY)
    assert conditional_quote['lines'][0]['benefits'].get('deductible_default_source') != 'bcbstx_epo_no_copay_rule'
    primary_care = visit_estimate.price_lines([{'id': 'office', 'code': '99203', 'units': 1}], rates,
        terms, {**rules, 'provider_specialties': ['Family Medicine']}, payload=raw, service_date=DAY)
    assert primary_care['lines'][0]['benefits'].get('deductible_default_source') != 'bcbstx_epo_no_copay_rule'


def test_equal_epo_and_par_accumulators_share_one_remaining_balance():
    raw = payload()
    raw['benefitsInformation'] = [row for row in raw['benefitsInformation']
        if row.get('code') not in {'C', 'G'}]
    def paired(amount: str, period: str) -> list[dict]:
        return [{'coverageLevel': 'INDIVIDUAL', 'network': {'indicator': 'Y'},
                 'service': {'system': 'STC', 'value': '30'},
                 'timePeriod': period, 'amount': amount, 'messages': [network]}
                for network in ('EPO NETWORK', 'PAR NETWORK')]
    raw['plans'] = [{'name': 'BC PPO INCENTIVE', 'benefits': {
        'deductible': paired('1000', 'REMAINING') + paired('1000', 'CALENDAR_YEAR'),
        'outOfPocket': paired('784.17', 'REMAINING') + paired('2000', 'CALENDAR_YEAR')}}]
    resolved = commercial.normalize_stedi_271(raw, '98', True, service_date=DAY,
        office_service_types=['98', 'BQ', 'BY', '1'], provider_specialties=['Neurology'])
    assert resolved['deductible_remaining_cents'] == 100000
    assert resolved['oop_remaining_cents'] == 78417
    assert resolved['oop_annual_cents'] == 200000
    assert not resolved['oop_remaining_conflict_ids']
    raw['plans'][0]['benefits']['outOfPocket'][1]['amount'] = '700'
    conflicting = commercial.normalize_stedi_271(raw, '98', True, service_date=DAY,
        office_service_types=['98', 'BQ', 'BY', '1'], provider_specialties=['Neurology'])
    assert conflicting['oop_remaining_cents'] is None
    assert conflicting['oop_remaining_conflict_ids']


def test_network_specific_oop_zero_is_not_a_zero_price_without_participation():
    benefit = {'active': True, 'network_status': 'unknown', 'oop_remaining_cents': 0,
               'identity': {'status': 'matched', 'binding': 'synthetic-current-binding', 'match_version': 2}}
    price = {'lines': [{'code': '99203', 'units': 1, 'benefits': benefit}], 'complete': False}
    assert visit_estimate.planning_estimate(price, benefit, {}) is None
    benefit['network_status'] = 'in_network'
    assert visit_estimate.planning_estimate(price, benefit, benefit['identity'])['basis'] == 'out_of_pocket_limit'


def test_family_remaining_balances_fill_missing_individual_calculation_without_relabeling_source():
    raw = payload()
    for row in raw['benefitsInformation']:
        if row.get('code') in {'C', 'G'}:
            row['coverageLevelCode'] = 'FAM'
            row['benefitAmount'] = '0' if row['code'] == 'C' else '1805.50'
        elif row.get('code') == 'A':
            row['benefitPercent'] = '0'
    benefits = commercial.normalize_stedi_271(raw, '98', True, service_date=DAY)
    assert benefits['deductible_remaining_cents'] is None
    assert benefits['oop_remaining_cents'] is None
    priced_visit = visit_estimate.price_lines([{'id': 'visit', 'code': '99203', 'units': 1}],
        [{'code': '99203', 'allowed_cents': 10036, 'source_reference': 'synthetic-contract'}],
        benefits, {'cost_share': 'payer_returned'}, payload=raw, service_date=DAY)
    terms = priced_visit['lines'][0]['benefits']
    assert priced_visit['complete'] and priced_visit['patient_min_cents'] == 0
    assert terms['deductible_remaining_cents'] == 0
    assert terms['oop_remaining_cents'] == 180550
    assert terms['deductible_balance_scope'] == terms['oop_balance_scope'] == 'family_fallback'
    identity = {'status': 'matched', 'binding': 'synthetic-member', 'match_version': 2}
    benefits.update(identity=identity, network_status='in_network',
                    network_source='clinic_library_contract')
    guidance = collection_guidance.build({'payer': 'UnitedHealthcare', 'service_date': DAY,
        'checked_at': DAY + 'T12:00:00Z', 'appointment_context': {'place_of_service': '11'},
        'benefits': benefits, 'identity': identity, 'price_range': priced_visit,
        'payment_mode': 'insurance', 'collection_policy': ADVANCE_POLICY,
        'codes': [{'id': 'visit', 'code': '99203', 'units': 1}],
        'service_selection_status': 'approved'})
    assert guidance['amount_cents'] == 0
    raw['benefitsInformation'].append({'code': 'G', 'coverageLevelCode': 'IND',
        'inPlanNetworkIndicatorCode': 'Y', 'serviceTypeCodes': ['30'],
        'timeQualifierCode': '29', 'benefitAmount': '10'})
    individual = visit_estimate.price_lines([{'id': 'visit', 'code': '99203', 'units': 1}],
        [{'code': '99203', 'allowed_cents': 10036, 'source_reference': 'synthetic-contract'}],
        commercial.normalize_stedi_271(raw, '98', True, service_date=DAY),
        {'cost_share': 'payer_returned'}, payload=raw, service_date=DAY)['lines'][0]['benefits']
    assert individual['oop_remaining_cents'] == 1000
    assert individual.get('oop_balance_scope') != 'family_fallback'


def test_conflicting_family_remaining_rows_do_not_fill_member_balance():
    raw = payload()
    rows = raw['benefitsInformation']
    for row in rows:
        if row.get('code') in {'C', 'G'}:
            row['coverageLevelCode'] = 'FAM'
    rows.append({**rows[2], 'benefitAmount': '40'})
    benefits = commercial.normalize_stedi_271(raw, '98', True, service_date=DAY)
    priced_visit = visit_estimate.price_lines([{'id': 'visit', 'code': '99203', 'units': 1}],
        [{'code': '99203', 'allowed_cents': 10000, 'source_reference': 'synthetic-contract'}],
        benefits, {'cost_share': 'payer_returned'}, payload=raw, service_date=DAY)
    assert priced_visit['complete'] is False
    assert priced_visit['lines'][0]['benefits'].get('oop_balance_scope') != 'family_fallback'


def test_exact_in_network_family_balance_precedes_combined_network_balance():
    raw = payload()
    for row in list(raw['benefitsInformation']):
        if row.get('code') in {'C', 'G'}:
            row['coverageLevelCode'] = 'FAM'
            row['benefitAmount'] = '0' if row['code'] == 'C' else '1805.50'
            raw['benefitsInformation'].append({**row,
                'inPlanNetworkIndicatorCode': 'W', 'benefitAmount': '1000'})
    benefits = commercial.normalize_stedi_271(raw, '98', True, service_date=DAY)
    assert benefits['family_deductible_remaining_cents'] == 0
    assert benefits['family_oop_remaining_cents'] == 180550
    assert benefits['family_deductible_id'] == 'benefitsInformation[1]'
    assert benefits['family_oop_id'] == 'benefitsInformation[2]'


def test_nested_stedi_plan_out_of_pocket_maximum_uses_contract_period():
    row = {'amount': '3000', 'timePeriod': 'CONTRACT', 'coverageLevel': 'INDIVIDUAL',
           'network': {'indicator': 'IN_NETWORK'}, 'service': {'system': 'STC', 'value': '30'}}
    raw = {'plans': [{'benefits': {'outOfPocket': [row]}}]}
    terms = commercial.normalize_stedi_271(raw, '98', True)
    assert terms['oop_annual_cents'] == 300000
    assert terms['oop_annual_id'] == 'plans[0].benefits.outOfPocket[0]'


def lines():
    return [{'id': 'a', 'code': '99203', 'units': 1}, {'id': 'b', 'code': '93000', 'units': 1}]


def rates():
    return [{'code': row['code'], 'allowed_cents': 10000, 'source_reference': 'Contract 2026'} for row in lines()]


def priced(raw=None, **kwargs):
    raw = raw or payload()
    return visit_estimate.price_lines(lines(), rates(), commercial.normalize_stedi_271(raw, '98', True),
        {'cost_share': 'payer_returned', 'service_type_by_code': {'93000': '30'}},
        payload=raw, service_date=DAY, **kwargs)


def evidence(**changes):
    return {'reference': 'Payer reference 123', 'verified_at': datetime.now(timezone.utc).isoformat(),
            'verified_by': 'Billing reviewer', 'valid_from': DAY, 'valid_to': DAY, 'units': 2, 'status': 'valid', **changes}


def test_shared_balances_are_allocated_once_and_totals_reconcile():
    result = priced()
    assert result['complete']
    assert [row['calculation']['patient_cents'] for row in result['lines']] == [6000, 2000]
    assert result['patient_max_cents'] == 8000
    assert sum(row['calculation']['deductible_cents'] for row in result['lines']) == 5000
    assert result['collection']['action'] == 'confirm_payments'
    alternative = priced(alternatives=True)
    assert alternative['patient_max_cents'] == 6000
    assert alternative['allowed_max_cents'] == 10000


def test_emg_addons_keep_line_prices_but_require_companion_for_visit_total():
    raw = payload()
    codes = [{'id': code, 'code': code, 'units': 1} for code in ('95885', '95886', '95907')]
    rates = [{'code': row['code'], 'allowed_cents': 10000} for row in codes]
    def calculate(selected, **kwargs):
        return visit_estimate.price_lines(selected, rates, commercial.normalize_stedi_271(raw, '98', True),
            {'cost_share': 'payer_returned'}, payload=raw, service_date=DAY, **kwargs)
    partial = calculate(codes[:2])
    assert not partial['complete'] and 'patient_max_cents' not in partial
    assert all(line['calculation'] for line in partial['lines'])
    assert partial['allowed_max_cents'] == 20000
    assert '95907–95913' in partial['service_issues'][0]
    assert partial['collection']['amount_cents'] is None
    full = calculate(codes)
    assert full['complete'] and not full['service_issues']
    assert full['patient_max_cents'] + full['plan_max_cents'] == 30000
    assert not calculate([codes[-1], {'id': 'ncs2', 'code': '95908', 'units': 1}])['complete']
    examples = calculate(codes[:2], alternatives=True)
    assert examples['complete'] and not examples['service_issues']  # independent examples


def test_nested_payer_errors_never_establish_active_coverage():
    raw = payload()
    raw['subscriber']['aaaErrors'] = [{'code': '72'}]
    assert commercial.normalize_stedi_271(raw, '98', True)['active'] is None
    assert not priced(raw)['complete']


def test_per_visit_copay_is_charged_once_and_unknown_units_block_total():
    raw = payload()
    raw['benefitsInformation'][1]['benefitAmount'] = '0'
    raw['benefitsInformation'][3].update(code='B', benefitAmount='30', timeQualifierCode='27')
    result = priced(raw)
    assert result['complete'] and result['patient_max_cents'] == 3000
    assert [row['calculation']['copay_cents'] for row in result['lines']] == [3000, 0]
    codes = lines(); codes[0]['units'] = None
    result = visit_estimate.price_lines(codes, rates(), commercial.normalize_stedi_271(raw, '98', True), {'cost_share': 'copay'}, payload=raw, service_date=DAY)
    assert not result['complete'] and 'patient_max_cents' not in result
    assert result['lines'][1]['calculation'] is None


def test_procedure_scope_missing_level_family_and_unrelated_dental_are_preserved():
    raw = payload()
    raw['benefitsInformation'] += [
        {'code': '6', 'serviceTypeCodes': ['35']},
        {'code': 'B', 'benefitAmount': '15', 'inPlanNetworkIndicatorCode': 'Y',
         'compositeMedicalProcedureIdentifier': {'procedureCode': '93000'}},
        {'code': 'C', 'benefitAmount': '600', 'coverageLevelCode': 'FAM', 'serviceTypeCodes': ['30']},
    ]
    office = commercial.normalize_stedi_271(raw, '98', True, procedure_code='99203')
    assert office['active'] is True and office['copay_cents'] is None
    procedure = commercial.normalize_stedi_271(raw, '98', True, procedure_code='93000')
    assert procedure['copay_cents'] == 1500
    assert any(row['coverage_level'] == 'FAM' for row in office['reported_options'])
    assert commercial.normalize_stedi_271({'benefitsInformation': [{'code': '1', 'serviceTypeCodes': ['35']}]}, '98', True)['active'] is None
    assert commercial.normalize_stedi_271({**raw, 'status': 'ERROR'}, '98', True)['active'] is None
    assert ecw_backend._plan({'class': [{'type': {'coding': [{'code': kind}]}, 'value': value} for kind, value in [('plan', 'Exact Plan'), ('subplan', 'Gold'), ('network', 'PPO')]]}) == 'Exact Plan'


def test_unselected_office_cpt_alternatives_do_not_adopt_99202_only_benefits():
    raw = payload()
    base = {'coverageLevelCode': 'IND', 'inPlanNetworkIndicatorCode': 'Y', 'serviceTypeCodes': ['98']}
    raw['benefitsInformation'] += [
        {**base, 'code': 'B', 'benefitAmount': '30'},
        {**base, 'code': 'B', 'benefitAmount': '10',
         'compositeMedicalProcedureIdentifier': {'procedureCode': '99202'}},
        {**base, 'code': 'B', 'benefitAmount': '20',
         'compositeMedicalProcedureIdentifier': {'procedureCode': '99203'}},
    ]
    inputs = {'visit_type': 'new', 'reason': 'New patient office visit', 'lines': [],
              'place_of_service': '11', 'service_date': DAY}
    source = {'rendering_provider': {'roles': ['neurology']}}
    coverage = {'active_coverages': 1, 'member_id': 'M123'}
    alternatives = api._previsit_benefits(raw, coverage, DAY, inputs=inputs, source=source)
    assert alternatives['copay_cents'] == 3000  # The shared office term, not the 99202-only term.
    assert commercial.normalize_stedi_271(raw, '98', True, procedure_code='99203')['copay_cents'] == 2000
    inputs['lines'] = [{'code': '99203', 'service_status': 'scheduled', 'units': 1}]
    scheduled = api._previsit_benefits(raw, coverage, DAY, inputs=inputs, source=source)
    assert scheduled['copay_cents'] == 2000


def test_approval_status_is_reported_without_making_the_cpt_price_conditional():
    raw = payload(); raw['benefitsInformation'][3]['authOrCertIndicator'] = 'Y'
    pending = priced(raw)
    assert pending['complete'] and not pending['conditional']
    reviews = {row['id']: {'authorization': evidence()} for row in lines()}
    result = priced(raw, reviews=reviews)
    assert result['complete']
    assert result['lines'][0]['benefits']['requirements']['authorization']['required'] == 'required'
    for change in ({'status': 'pending'}, {'status': 'denied'}, {'status': 'not_required'}, {'valid_to': '2000-01-01'}, {'units': 0}):
        reviews['a']['authorization'] = evidence(**change)
        pending = priced(raw, reviews=reviews)
        assert pending['complete'] and not pending['conditional']
        assert pending['collection']['action'] == 'confirm_payments'


def test_conditional_benefits_need_evidence_and_waiver_is_explicit():
    raw = payload(); raw['benefitsInformation'][3].update(code='B', benefitAmount='20', timeQualifierCode='27', additionalInformation=[{'description': 'FIRST ten visits. No referral required.'}])
    result = priced(raw)
    assert not result['complete']
    selected = evidence(cost_share='copay', deductible_applies=False, selected_ids=['benefitsInformation[3]'])
    result = priced(raw, reviews={row['id']: {'benefits': selected} for row in lines()})
    assert result['complete'] and result['patient_max_cents'] == 2000
    assert all(row['calculation']['deductible_cents'] == 0 for row in result['lines'])
    raw['benefitsInformation'][3]['authOrCertIndicator'] = 'U'
    assert not priced(raw)['complete']


def test_eligibility_period_excludes_expired_rows_without_hiding_returned_facts():
    raw = payload(); raw['planDateInformation'] = {'planBegin': '20200101', 'planEnd': '20211231'}
    result = commercial.normalize_stedi_271(raw, '98', True, service_date=DAY)
    assert result['active'] is False and result['copay_cents'] is None
    assert result['coverage_evidence']['status'] == 'EXPIRED'
    assert result['reported_options']
    raw['planDateInformation'] = {'planBegin': '20200101', 'planEnd': '20991231'}
    raw['benefitsInformation'][3]['benefitsDateInformation'] = {'eligibilityEnd': '20210101'}
    result = commercial.normalize_stedi_271(raw, '98', True, service_date=DAY)
    assert result['active'] is True and result['coinsurance_percent'] is None
    raw['benefitsInformation'][3]['benefitsDateInformation'] = {'eligibilityEnd': 'not-a-date'}
    assert any('dates' in reason for reason in commercial.normalize_stedi_271(raw, '98', True, service_date=DAY)['review_reasons'])


class VisitReviewTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.library_patch = patch.object(api.library_pricing, 'prepare', return_value=[])
        self.library_patch.start()
        self.addCleanup(self.library_patch.stop)
        self.cash_patch = patch.object(api.practice_prices, 'current', return_value=None)
        self.cash_patch.start()
        self.addCleanup(self.cash_patch.stop)

    async def test_scoped_review_recalculates_without_stedi_and_rejects_stale_changes(self):
        # Use the same calendar date for the fixture and both freshness checks across midnight.
        today = date.today()
        session = {'practice_id': 'clinic-b', 'intake_id': 'intake-b', 'patient_id': 'patient-b', 'share_manifest_id': '',
                   'staff': {'id': 'staff-b', 'display_name': 'Staff B'}, 'intake': {'updated_at': 'v', 'patient': {'given_name': 'Pat', 'family_name': 'Example', 'birth_date': '1980-01-01'}, 'fields': {}}}
        inputs = {'service_date': today.isoformat(), 'member_id': 'M123', 'relationship': '18', 'subscriber': {'firstName': 'Pat', 'lastName': 'Example', 'birthDate': '1980-01-01'},
                  'patient': {'patient_first_name': 'Pat', 'patient_last_name': 'Example', 'patient_birth_date': '1980-01-01'},
                  'visit_type': 'new', 'lines': [{**row, 'service_status': 'scheduled'} for row in lines()], 'place_of_service': '11', 'rendering_provider': {'npi': '1234567890'}}
        source = {'appointment_id': 'visit', 'active_coverages': 1, 'plan': 'Choice', 'coverage_id': 'coverage', 'location_id': 'office'}
        token = api._visit_context_token(inputs, source)
        raw = payload()
        raw['planDateInformation'] = {'planBegin': '20200101'}
        result = {'check_id': 'case', 'codes': api._previsit_codes(inputs), 'available_codes': api._previsit_codes(inputs), 'suggestions': None, 'issues': [], 'checked_at': datetime.now(timezone.utc).isoformat()}
        case = {'id': 'case', 'revision': 4, 'source_mode': 'commercial_previsit', 'previsit': {'checked_at': result['checked_at']}, 'previsit_raw_object_key': 'protected',
                'previsit_context': {'result': result, 'context_token': token, 'inputs': inputs, 'source': source, 'payer_id': 'payer-b'}}
        with patch.object(api, 'date', wraps=date) as clock, \
             patch.object(api, '_session', AsyncMock(return_value=session)), patch.object(api.store, 'get_case', return_value=case) as get_case, \
             patch.object(api.ecw_backend, 'fetch_inputs', AsyncMock(return_value=(inputs, [], source))) as fetch_inputs, patch.object(api, '_ecw_practice_config', return_value={}), \
             patch.object(api.staff_store, 'list_library', return_value=[]), \
             patch.object(api.object_store, 'get_object_bytes', return_value=json.dumps(raw).encode()), \
             patch.object(api.commercial_store, 'list_connections', return_value=[{'id': 'payer', 'stedi_payer_id': 'payer-b', 'status': 'staff_guidance_enabled'}]), \
             patch.object(api, '_practice_path', return_value=({}, {'plan_matcher': 'Choice', 'evidence_reference': 'library:synthetic-contract'}, {'rules': {'cost_share': 'payer_returned', 'service_type_by_code': {'93000': '30'}, 'library_source': {'document_id': 'synthetic-contract', 'reference': 'library:synthetic-contract', 'sha256': 'synthetic-hash'}}})), \
             patch.object(api.staff_store, 'get_library', return_value={'kind': 'contract', 'content_type': 'application/pdf', 'sha256': 'synthetic-hash', 'label': 'Synthetic contract'}), \
             patch.object(api.commercial_store, 'matching_rates', return_value=[{**row, 'version_id': 'synthetic-rate'} for row in rates()]), patch.object(api, '_save', side_effect=lambda value, *_: {**value, 'revision': 5}) as save, \
             patch.object(api.httpx, 'AsyncClient', side_effect=AssertionError('No paid payer call during review')):
            clock.today.return_value = today
            updated = await api.update_visit_review('case', api.VisitReviewInput(context_token=token, revision=4, payments_received_cents=1500, payment_reference='Ledger #23'), MagicMock())
            assert updated['price_range']['collection']['amount_cents'] == 6500
            assert updated['revision'] == 5
            assert get_case.call_args.kwargs['practice_id'] == 'clinic-b'
            assert case['visit_review_history'][0]['actor_id'] == 'staff-b'
            assert updated['audit_trail'][0]['changes'] == ['Recorded payments']
            assert updated['audit_trail'][0]['by'] == 'Staff B'
            assert 'actor_id' not in updated['audit_trail'][0]
            for data in ({'revision': 3}, {'context_token': 'x'*64}, {'selected_ids': ['not-a-service']}, {'confirmed_units': {'a': 0}}):
                with self.assertRaises(HTTPException):
                    await api.update_visit_review('case', api.VisitReviewInput(**{'context_token': token, 'revision': 4, **data}), MagicMock())
            assert save.call_count == 1
            case['previsit']['checked_at'] = (datetime.now(timezone.utc)-timedelta(days=2)).isoformat()
            with self.assertRaises(HTTPException):
                await api.update_visit_review('case', api.VisitReviewInput(context_token=token, revision=4), MagicMock())
            historical_inputs = {**inputs, 'service_date': (today-timedelta(days=1)).isoformat()}
            historical_token = api._visit_context_token(historical_inputs, source)
            case['previsit_context'].update(inputs=historical_inputs, context_token=historical_token)
            case['visit_review']['context_token'] = historical_token
            fetch_inputs.return_value = (historical_inputs, [], source)
            historical = await api.update_visit_review('case', api.VisitReviewInput(
                context_token=historical_token, revision=4), MagicMock())
            assert historical['revision'] == 5
            assert fetch_inputs.await_args.kwargs['review_service_date'] == historical_inputs['service_date']

    async def test_ecw_pagination_follows_only_practice_origin_and_reports_truncation(self):
        calls = []
        def handler(request):
            calls.append(str(request.url))
            return httpx.Response(200, json={'entry': [{'resource': {'id': str(len(calls))}}], 'link': [{'relation': 'next', 'url': '?page=2'}] if len(calls) == 1 else []})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            rows = await ecw_backend._search(client, 'https://ecw.example/fhir', 'secret', 'Coverage', {'patient': 'p'})
        assert [row['id'] for row in rows] == ['1', '2']
        assert calls[1] == 'https://ecw.example/fhir/Coverage?page=2'
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={'link': [{'relation': 'next', 'url': 'https://other.example/leak'}]}))) as client:
            with self.assertRaises(ecw_backend.EcwBackendError):
                await ecw_backend._search(client, 'https://ecw.example/fhir', 'secret', 'Coverage', {})


def test_cash_prices_are_separate_and_available_even_when_insurance_fails():
    cash_rates = [{**row, 'cash_cents': 7500} for row in rates()]
    codes = lines(); codes[1]['units'] = 2
    result = visit_estimate.price_lines(codes, cash_rates, {'active': False, 'network_status': 'unknown'}, {})
    assert result['cash_complete'] and result['cash_max_cents'] == 22500
    assert not result['complete'] and 'patient_max_cents' not in result
    assert result['lines'][1]['cash_cents'] == 15000
    cash_rates[1]['cash_cents'] = None
    partial = visit_estimate.price_lines(codes, cash_rates, {}, {})
    assert not partial['cash_complete'] and 'cash_max_cents' not in partial
    assert partial['lines'][0]['cash_source'] == 'Contract 2026'
    assert partial['lines'][1]['cash_cents'] is None  # never fall back to allowed amount
    cash_rates[1]['cash_cents'] = 0
    zero = visit_estimate.price_lines(codes, cash_rates, {}, {}, alternatives=True)
    assert zero['cash_min_cents'] == 0 and zero['cash_max_cents'] == 7500


def test_unavailable_allowed_rate_is_typed_and_does_not_use_cash_or_another_cpt():
    selected = [{'id': 'office', 'code': '99204', 'units': 1}]
    rate = {'code': '99203', 'allowed_cents': 14000, 'cash_cents': 9000}
    result = visit_estimate.price_lines(selected, [rate], {'active': True, 'network_status': 'in_network'}, {})
    line = result['lines'][0]
    assert line['rate_resolution'] == {'status': 'RATE_UNAVAILABLE', 'matched_candidate_count': 0,
                                       'source_checked': 'scoped_active_contract_rate_candidates',
                                       'provider_network_verified': True}
    assert line['allowed_cents'] is None and line['calculation'] is None
    conflict = visit_estimate.price_lines(selected, [{**rate, 'code': '99204'}, {**rate, 'code': '99204'}],
                                          {'active': True, 'network_status': 'in_network'}, {})
    assert conflict['lines'][0]['rate_resolution']['status'] == 'RATE_CONFLICT'


def test_procedure_groups_and_recommendations_are_grounded_in_comparable_ecw_visits():
    codes = [{'id': code, 'code': code, 'source': 'Contract service option', 'units': 1}
             for code in ['99203', '95907', '95909', '95886']]
    history = [{'visit_type': 'new', 'coded_services': ['99203']},
               {'visit_type': 'not_returned', 'coded_services': ['95909', '95886']},
               {'visit_type': 'not_returned', 'coded_services': ['95909', '95886']}]
    result = visit_estimate.service_plan(codes, {'reason': 'EMG for arm numbness', 'visit_type': 'new'}, {'recent_completed_appointments': history})
    assert result['kind'] == 'emg_ncs'
    assert [group['id'] for group in result['groups']] == ['nerve', 'muscle', 'visit']
    assert result['recommended_ids'] == ['95909', '95886']
    assert result['groups'][0]['selection_mode'] == 'single'
    assert result['groups'][1]['role'] == 'Additional services'
    assert visit_estimate.service_plan(codes, {'reason': 'EMG'}, {})['recommended_ids'] == []
    history.append({'coded_services': ['95907']}); history.append({'coded_services': ['95907']})
    assert '95909' not in visit_estimate.service_plan(codes, {'reason': 'EMG'}, {'recent_completed_appointments': history})['recommended_ids']
    codes[1]['source'] = 'eCW scheduled service'
    assert visit_estimate.service_plan(codes, {'reason': 'EMG'}, {})['recommended_ids'] == ['95907']
    alternatives = api._previsit_codes({'reason': 'New patient EMG', 'visit_type': 'new', 'lines': []})
    assert [row['code'] for row in alternatives] == [str(code) for code in range(95907, 95914)]
    assert all(row['source'] == 'conditional NCS alternative' for row in alternatives)
    assert not any(row['code'] in {'95885', '95886', '95887'} for row in alternatives)
    assert api._previsit_codes({'reason': 'EMG, 3 nerve conduction studies planned', 'lines': []})[0]['code'] == '95908'
    assert len(api._previsit_codes({'reason': 'EMG; 3 sleep studies on file', 'lines': []})) == 7


def test_saved_ecw_verification_requires_matching_policy_date_and_fresh_success():
    row = {'resourceType': 'CoverageEligibilityResponse', 'id': 'verified', 'status': 'active', 'outcome': 'complete',
           'patient': {'reference': 'Patient/p'}, 'servicedDate': DAY,
           'created': datetime.now(timezone.utc).isoformat(), 'insurance': [{'coverage': {'reference': 'Coverage/c'}, 'inforce': True}]}
    def check(value):
        return ecw_backend.saved_eligibility_summary([value], 'p', 'c', DAY)
    assert check(row)['status'] == 'verified_active'
    assert check({**row, 'insurance': [{'coverage': {'reference': 'Coverage/c'}, 'inforce': False}]})['status'] == 'verified_inactive'
    for change in ({'status': 'cancelled'}, {'outcome': 'partial'}, {'patient': {'reference': 'Patient/other'}},
                   {'servicedDate': '2000-01-01'}, {'created': (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()},
                   {'created': (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()},
                   {'insurance': [{'coverage': {'reference': 'Coverage/other'}, 'inforce': True}]},
                   {'insurance': [{'coverage': {'reference': 'Coverage/c'}, 'inforce': 'true'}]}, {'insurance': 42},
                   {'servicedDate': None, 'servicedPeriod': {'start': 'invalid', 'end': 'invalid'}}):
        assert check({**row, **change})['status'] == 'check_with_stedi'
    opposite = {**row, 'insurance': [{'coverage': {'reference': 'Coverage/c'}, 'inforce': False}]}
    assert ecw_backend.saved_eligibility_summary([row, opposite], 'p', 'c', DAY)['status'] == 'review'
    assert ecw_backend.saved_eligibility_summary([{'resourceType': 'Coverage', 'status': 'active'}], 'p', 'c', DAY)['status'] == 'check_with_stedi'


def test_coded_emg_wins_over_generic_visit_text_and_duplicate_ncs_cannot_double_price():
    inputs = {'reason': 'Scheduled follow-up', 'visit_type': 'established',
              'lines': [{'code': '95909', 'service_status': 'scheduled'}]}
    available = [{'id': 'order', 'code': '95909', 'source': 'eCW scheduled service'},
                 {'id': 'charge', 'code': '95909', 'source': 'eCW scheduled service'}]
    plan = visit_estimate.service_plan(available, inputs, {})
    assert plan['kind'] == 'emg_ncs'
    assert plan['groups'][0]['role'] == 'Main service'
    assert plan['recommended_ids'] == []
    from app.insurance import cpt_rules
    assert cpt_rules.service_selection_issues(['95909', '95909'])

def test_pelvis_mri_does_not_inherit_office_coinsurance():
    raw = payload()
    raw['benefitsInformation'][-1]['serviceTypeCodes'] = ['98']
    benefits = commercial.normalize_stedi_271(raw, '98', True)
    codes = [{'id': 'office', 'code': '99203', 'units': 1},
             {'id': 'mri', 'code': '72195', 'units': 1}]
    rates = [{'code': row['code'], 'allowed_cents': 10000,
              'source_reference': 'library:synthetic-rate'} for row in codes]
    result = visit_estimate.price_lines(codes, rates, benefits,
        {'cost_share': 'payer_returned'}, payload=raw, service_date=DAY)
    office, mri = result['lines']
    assert office['benefits']['coinsurance_percent'] == '20.00'
    assert mri['benefits']['resolved_service_type'] == '62'
    assert mri['benefits']['coinsurance_percent'] is None
    assert result['complete'] is False

def test_booked_pelvis_mri_requests_its_own_service_category():
    assert api._previsit_service_types({'lines': [
        {'code': '99203', 'service_status': 'scheduled'},
        {'code': '72195', 'service_status': 'scheduled'}]}) == ['98', '62', '30']

def test_selected_pelvis_mri_carries_mri_category_into_fresh_inquiry():
    from app.api.routers.commercial_flow.commercial_previsit_service_scope import reviewed_service_types
    case = {'previsit_context': {'source': {'appointment_id': 'synthetic-visit'},
            'inputs': {'service_date': DAY}, 'result': {'codes': [
                {'id': 'office', 'code': '99203'}, {'id': 'mri', 'code': '72195'}]}},
            'visit_review': {'context_token': 'synthetic-context',
                             'selected_ids': ['office', 'mri']}}
    assert reviewed_service_types([case], 'synthetic-visit', DAY, 'synthetic-context') == ['98', '62']
