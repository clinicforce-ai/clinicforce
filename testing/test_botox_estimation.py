"""Synthetic Botox planning and financial guards; no payer or eCW calls."""
from copy import deepcopy
from datetime import date
import json
from unittest.mock import MagicMock, patch

import pytest

from app.api.routers import commercial_estimator as api
from app.insurance import amount_explanation, botox_review, commercial, cpt_suggester, encounter_summary, visit_estimate
from app.insurance import collection_guidance


DAY = date.today().isoformat()
BOOKING = {'reason': 'Botox injection, 200 units received', 'visit_type': 'established',
           'lines': [{'id': 'ecw-em', 'code': '99214', 'units': 1,
                      'service_status': 'scheduled'}]}


def _facts(**changes):
    return {'botox': {'evidence_reference': 'Synthetic chart review',
                      'modifier_reference': 'Synthetic coding review',
                      'indication': 'Documented medical indication',
                      'anatomical_region': 'Documented facial region',
                      'encounter_status': 'planned', 'brand': 'Botox',
                      'supply_source': 'clinic', 'planned_units': 80, 'administered_units': 80,
                      'discarded_units': 0, 'separate_em_documented': False,
                      **changes},
            'confirmed_modifiers': {'J0585': [], '64612': [], '64615': []}}


def _codes(*entries):
    return [{'id': code, 'code': code, 'units': units, 'modifiers': []}
            for code, units in entries]


def test_bare_booking_without_comparable_history_keeps_procedure_unselected():
    assert api._previsit_codes(BOOKING) == []
    assert api._previsit_codes({'reason': 'BTX', 'visit_type': 'established', 'lines': []}) == []
    assert api._previsit_service_types(BOOKING) == ['98', '1', '2', '30']
    assert api._previsit_service_types({'reason': 'BTX', 'lines': []}) == ['98', '1', '2', '30']
    assert api._previsit_service_types({'reason': 'Botox injection received from pharmacy', 'lines': []}) == ['98', '1', '2', '30']
    available = _codes(('99214', 1), ('64612', 1), ('J0585', 80))
    for row in available:
        row['source'] = 'eCW scheduled service'
    model = MagicMock()
    model.converse.return_value = {'output': {'message': {'content': [{'toolUse': {
        'name': 'submit_visit_plan', 'input': {'services': [{'code': '64612', 'units': 1}],
            'reason': 'Guessed from BTX', 'assumptions': [], 'cash_package': ''}}}]}}}
    with patch.object(cpt_suggester.boto3, 'client', return_value=model):
        plan = cpt_suggester.recommend_visit_plan(BOOKING, {}, available)
        assert plan['kind'] == 'botox' and plan['recommended_ids'] == []
        model.converse.assert_not_called()


def test_televisit_after_botox_is_an_office_follow_up_not_an_injection_booking():
    visit = {'reason': '1 month fu after Botox', 'appointment_type': 'Televisit',
             'visit_type': 'established', 'lines': []}
    assert not botox_review.is_botox_visit(visit)
    assert {row['code'] for row in api._previsit_codes(visit)} == {
        '99212', '99213', '99214', '99215'}
    assert api._previsit_service_types(visit) == ['98', '30']
    with patch.object(cpt_suggester.boto3, 'client', side_effect=RuntimeError('offline')):
        plan = cpt_suggester.recommend_visit_plan(visit, {}, api._previsit_codes(visit))
    assert plan['kind'] == 'office' and plan['recommended_ids'] == ['99213:1']
    assert botox_review.is_botox_visit({**visit, 'reason': 'Repeat Botox injection after follow-up'})
    assert botox_review.is_botox_visit({**visit, 'lines': [
        {'code': '64615', 'service_status': 'scheduled', 'description': 'Botox injection'}]})


def test_saved_uncoded_post_botox_televisit_reprojects_office_zero_check_in():
    identity = {'status': 'matched', 'match_version': 2, 'binding': 'synthetic-current-binding'}
    inputs = {'reason': '1 month fu after Botox', 'appointment_type': 'Televisit',
              'visit_type': 'established', 'place_of_service': '10',
              'telehealth_modality': 'audio_video', 'service_date': DAY, 'lines': []}
    saved = {'payment_mode': 'insurance', 'payer': 'Blue Cross Blue Shield Tx',
             'stedi_payer': {'id': 'QDTRP'}, 'service_date': DAY,
             'checked_at': f'{DAY}T10:00:00Z', 'identity': identity,
             'requested_service_types': ['98', '1', '2', '30'],
             'appointment_context': {'appointment_type': 'Televisit', 'place_of_service': '10'},
             'plan_details': {'stedi': {'names': ['PREFERRED PROVIDER OPTION MEDICAL']}},
             'benefits': {'active': True, 'network_status': 'in_network',
                          'network_source': 'clinic_group_agreement', 'identity': identity,
                          'service_date_matches': None, 'reported_options': [
                              {'kind': 'coinsurance', 'service_type_code': '98',
                               'network': 'IN_NETWORK', 'plan_association': 'medical',
                               'places_of_service': ['10'], 'percent': '20', 'plan_index': 0}]},
             'service_plan': {'kind': 'botox', 'recommended_ids': [], 'selection_source': 'suggested'},
             'service_selection_status': 'preview', 'codes': [], 'selected_ids': [],
             'available_codes': [{'id': 'drug', 'code': 'J0585', 'units': 100}],
             'botox_review': {}, 'selected_service_count': 0,
             'price_range': {'mode': 'services', 'complete': False, 'lines': [],
                             'service_issues': ['Confirm the documented injection procedure.']}}
    case = {'previsit': {'request_state': 'complete'}, 'previsit_context': {
                'inputs': inputs, 'source': {}, 'result': saved, 'payer_id': 'QDTRP'},
            'visit_review': {}, 'revision': 0}
    projected = api._previsit_result(case)
    assert projected['service_plan']['kind'] == 'office'
    assert 'botox_review' not in projected
    assert {row['code'] for row in projected['available_codes']} == {
        '99212', '99213', '99214', '99215'}
    assert projected['collection_guidance']['amount_cents'] == 0
    assert projected['collection_guidance']['basis'] == 'claim_after_service'
    assert projected['encounter_summary']['collect_today_cents'] == 0
    assert case['previsit_context']['result']['service_plan']['kind'] == 'botox'
    suggested = deepcopy(case)
    suggested_result = suggested['previsit_context']['result']
    suggested_result['service_plan'].update(
        recommended_ids=['cash:64615'], recommended_units={'cash:64615': 1},
        recommendation_basis='One provisional injection procedure from comparable completed eCW history.',
        method='history')
    suggested_result.update(
        codes=[{'id': 'cash:64615', 'code': '64615', 'units': 1,
                'modifiers': [], 'service_family': 'chemodenervation'}],
        selected_ids=['cash:64615'], selected_service_count=1)
    suggested_result['price_range']['lines'] = [
        {'id': 'cash:64615', 'code': '64615', 'allowed_cents': None}]
    suggested_result['price_range']['scenarios'] = [{'code': '64615', 'allowed_cents': None}]
    suggested_result['price_range']['collection'] = {'action': 'verify_before_collecting'}
    suggested_result['cpt_authorization'] = {'decisions': {'64615': {}}}
    projected_suggested = api._previsit_result(suggested)
    assert projected_suggested['service_plan']['kind'] == 'office'
    assert {group['id'] for group in projected_suggested['service_plan']['groups']} == {'visit'}
    assert projected_suggested['codes'] == projected_suggested['selected_ids'] == []
    assert projected_suggested['price_range']['lines'] == projected_suggested['price_range']['scenarios'] == []
    assert projected_suggested['price_range']['collection'] is None
    assert 'cpt_authorization' not in projected_suggested
    assert projected_suggested['collection_guidance']['amount_cents'] == 0
    assert projected_suggested['encounter_summary']['collect_today_cents'] == 0
    assert suggested_result['selected_ids'] == ['cash:64615']
    established_without_label = deepcopy(suggested)
    established_without_label['previsit_context']['inputs'].pop('visit_type')
    established_without_label['previsit_context']['result']['established_for_planning'] = True
    projected_established = api._previsit_result(established_without_label)
    assert {row['code'] for row in projected_established['available_codes']} == {
        '99212', '99213', '99214', '99215'}
    assert projected_established['collection_guidance']['amount_cents'] == 0
    unknown_status = deepcopy(established_without_label)
    unknown_status['previsit_context']['result']['established_for_planning'] = False
    assert api._previsit_result(unknown_status)['available_codes'] == []
    reviewed_suggestion = deepcopy(suggested)
    reviewed_suggestion['visit_review']['selected_ids'] = ['cash:64615']
    assert api._previsit_result(reviewed_suggestion)['service_plan']['kind'] == 'botox'
    changed_suggestion = deepcopy(suggested)
    changed_suggestion['previsit_context']['result']['service_plan']['recommended_ids'] = []
    assert api._previsit_result(changed_suggestion)['service_plan']['kind'] == 'botox'
    old_cash_fallback = deepcopy(case)
    old_cash_fallback['previsit_context']['result'].update(payment_mode='cash', cash_fallback={})
    restored = api._previsit_result(old_cash_fallback)
    assert restored['payment_mode'] == 'insurance' and 'cash_fallback' not in restored
    assert restored['collection_guidance']['amount_cents'] == 0
    no_office_benefit = deepcopy(case)
    no_office_benefit['previsit_context']['result']['benefits']['reported_options'] = []
    pending = api._previsit_result(no_office_benefit)
    assert pending['service_plan']['kind'] == 'office'
    assert pending['collection_guidance']['amount_cents'] is None
    for mutation in (
        lambda value: value['previsit_context']['inputs'].update(reason='Repeat Botox injection today'),
        lambda value: value['previsit_context']['inputs'].update(lines=[
            {'code': '64615', 'description': 'Botox injection', 'service_status': 'scheduled'}]),
        lambda value: value['previsit_context']['inputs'].update(lines=[
            {'code': '95907', 'description': 'Nerve conduction study', 'service_status': 'scheduled'}]),
        lambda value: value['visit_review'].update(selected_ids=[]),
        lambda value: value['previsit_context']['inputs'].update(place_of_service='11'),
        lambda value: value['previsit_context']['result'].update(codes=[
            {'id': 'injection', 'code': '64615', 'units': 1}]),
    ):
        changed = deepcopy(case)
        mutation(changed)
        assert api._previsit_result(changed)['service_plan']['kind'] == 'botox'


def test_comparable_completed_botox_history_selects_one_provisional_procedure():
    available = [{'id': code, 'code': code, 'source': 'CPT planning catalog', 'units': 1}
                 for code in ('64612', '64615', 'J0585', '99214')]
    history = [{'date': '2026-09-01', 'reason': 'BTX facial spasm',
                'coded_services': ['64612', 'J0585'], 'status': 'finished'}]
    with patch.object(cpt_suggester.boto3, 'client', side_effect=RuntimeError('offline')):
        plan = cpt_suggester.recommend_visit_plan(
            {'reason': 'BTX', 'visit_type': 'established'},
            {'recent_completed_appointments': history}, available)
    assert plan['kind'] == 'botox'
    assert plan['recommended_ids'] == ['64612']
    assert plan['recommended_units'] == {'64612': 1}
    assert plan['method'] == 'history'
    assert 'J0585' not in plan['recommended_ids']


def test_botox_model_uses_comparable_history_for_provisional_procedure_only():
    available = [{'id': code, 'code': code, 'source': 'CPT planning catalog', 'units': 1}
                 for code in ('64612', '64615', 'J0585', '99214')]
    history = [{'date': '2026-09-01', 'reason': 'BTX facial spasm',
                'coded_services': ['64612', 'J0585']}]
    model = MagicMock()
    model.converse.return_value = {'output': {'message': {'content': [{'toolUse': {
        'name': 'submit_visit_plan', 'input': {'services': [{'code': '64612', 'units': 1}],
            'reason': 'Comparable prior injection.', 'assumptions': [], 'cash_package': ''}}}]}}}
    with patch.object(cpt_suggester.boto3, 'client', return_value=model):
        plan = cpt_suggester.recommend_visit_plan(
            {'reason': 'BTX', 'visit_type': 'established'},
            {'recent_completed_appointments': history}, available)
    request = json.loads(model.converse.call_args.kwargs['messages'][0]['content'][0]['text'])
    assert request['history'][0]['coded_services'] == ['64612', 'J0585']
    assert [row['code'] for row in request['available_codes']] == ['64612']
    assert plan['recommended_ids'] == ['64612'] and plan['method'] == 'llm'


def test_conflicting_completed_botox_procedures_do_not_select_one_from_bare_btx():
    history = [{'reason': 'BTX facial spasm', 'coded_services': ['64612']},
               {'reason': 'BTX chronic migraine', 'coded_services': ['64615']}]
    assert botox_review.planning_procedure({'reason': 'BTX'},
                                            {'recent_completed_appointments': history}) is None
    assert botox_review.planning_procedure({'reason': 'BTX for chronic migraine'}, {}) == '64615'


def test_provisional_office_injection_uses_exact_fee_and_injection_benefit_only():
    result = {'payment_mode': 'insurance', 'service_selection_status': 'preview', 'codes': [],
              'service_plan': {'kind': 'botox'}, 'stedi_payer': {'id': 'QDTRP'},
              'requested_service_types': ['98', '1', '2'],
              'benefits': {'active': True, 'network_status': 'in_network',
                           'network_source': 'clinic_group_agreement',
                           'identity': {'binding': 'synthetic', 'status': 'matched', 'match_version': 2}, 'has_secondary': False},
              'collection_policy': {'mode': 'collect_supported_advance'},
              'suggestions': {'groups': [{'codes': [{'code': '64612'}, {'code': '64613'}]}]},
              'available_codes': [{'code': '64612', 'units': 1, 'modifiers': [],
                                   'unit_allowed_cents': 13114, 'rate_source': 'Synthetic clinic fee row'}]}
    note = 'INJECTIONS - PROFESSIONAL'
    options = [
        {'kind': 'coinsurance', 'service_type_code': 'BY', 'coverage_level': 'INDIVIDUAL',
         'places_of_service': ['11'], 'network': 'IN_NETWORK', 'percent': '20', 'payer_note': note},
    ]
    options.extend({'kind': kind, 'service_type_code': '30', 'coverage_level': 'FAMILY',
                    'time_period': 'REMAINING', 'network': 'IN_NETWORK', 'amount_cents': amount,
                    'payer_note': note} for kind, amount in [('deductible', 0), ('out_of_pocket', 128382)])
    scenario = botox_review.provisional_office_injection(result, options)
    assert scenario['patient_share_cents'] == 2623
    assert scenario['allowed_cents'] == 13114
    alternatives = {**result,
                    'suggestions': {'groups': [{'codes': [{'code': '64612'}, {'code': '64615'}]}]},
                    'available_codes': [*result['available_codes'],
                                        {'code': '64615', 'units': 1, 'modifiers': [],
                                         'unit_allowed_cents': None, 'rate_source': None}]}
    assert botox_review.provisional_office_injection(alternatives, options)['code'] == '64612'
    assert botox_review.provisional_office_injection({**alternatives, 'available_codes': [
        *result['available_codes'], {'code': '64615', 'units': 1, 'modifiers': [],
                                     'unit_allowed_cents': 20000, 'rate_source': 'Second clinic fee'}]}, options) is None
    assert botox_review.provisional_office_injection(result, options + [{**options[0], 'kind': 'copay'}]) is None
    individual_limit = {**options[-1], 'coverage_level': 'INDIVIDUAL', 'amount_cents': 0}
    assert botox_review.provisional_office_injection(result, options + [individual_limit])['patient_share_cents'] == 0
    assert botox_review.provisional_office_injection({**result, 'available_codes': []}, options) is None
    assert botox_review.provisional_office_injection({**result, 'benefits': {**result['benefits'], 'has_secondary': True}}, options) is None
    assert botox_review.provisional_office_injection(result, options, {'payments': {'amount_cents': 100}}) is None


def test_clinical_review_requires_documented_drug_procedure_dose_and_separate_em():
    drug = _codes(('J0585', 80))
    assert 'injection procedure' in ' '.join(botox_review.clinical_issues(drug, _facts()))
    both = _codes(('64612', 1), ('J0585', 80))
    assert botox_review.clinical_issues(both, _facts()) == []
    assert 'modifiers' in ' '.join(botox_review.clinical_issues(both, {
        **_facts(), 'confirmed_modifiers': {'J0585': []}}))
    assert 'planned Botox dose' in ' '.join(botox_review.clinical_issues(both, _facts(planned_units=200)))
    assert 'clinic supplied' in ' '.join(botox_review.clinical_issues(both, _facts(supply_source='specialty_pharmacy')))
    assert 'administered brand' in ' '.join(botox_review.clinical_issues(both, _facts(brand='other')))
    consult = _codes(('99214', 1), ('64612', 1), ('J0585', 80))
    assert 'separate office E/M' in ' '.join(botox_review.clinical_issues(consult, _facts()))
    assert botox_review.clinical_issues(consult, _facts(separate_em_documented=True)) == []
    assert botox_review.clinical_issues(both, _facts(administered_units=None, discarded_units=None)) == []
    assert 'payer waste policy' in ' '.join(botox_review.clinical_issues(
        both, _facts(encounter_status='performed', discarded_units=20)))
    assert botox_review.clinical_issues(_codes(('99214', 1)), _facts(), botox_visit=True)
    assert 'duplicate J0585' in ' '.join(botox_review.clinical_issues(
        _codes(('J0585', 80), ('J0585', 80), ('64612', 1)), _facts()))


def test_historical_completed_encounter_needs_performed_evidence():
    selected = _codes(('64612', 1), ('J0585', 80))
    assert 'performed care' in ' '.join(botox_review.clinical_issues(selected, _facts(), completed=True))
    assert botox_review.clinical_issues(selected, _facts(encounter_status='performed'), completed=True) == []


def test_office_copay_cannot_price_drug_or_injection_even_with_rates():
    raw = {'benefitsInformation': [
        {'code': '1', 'serviceTypeCodes': ['30'], 'inPlanNetworkIndicatorCode': 'Y'},
        {'code': 'B', 'serviceTypeCodes': ['98'], 'inPlanNetworkIndicatorCode': 'Y', 'benefitAmount': '20'},
        {'code': 'B', 'serviceTypeCodes': ['98'], 'inPlanNetworkIndicatorCode': 'Y', 'benefitAmount': '40'},
    ]}
    benefits = commercial.normalize_stedi_271(raw, '98', True)
    selected = _codes(('64612', 1), ('J0585', 80))
    rates = [{'code': row['code'], 'allowed_cents': 10000, 'source_reference': 'Synthetic UHC rate'}
             for row in selected]
    price = visit_estimate.price_lines(selected, rates, benefits, {}, payload=raw, service_date=DAY)
    assert not price['complete']
    for line in price['lines']:
        assert line['calculation'] is None
        assert line['benefits']['authorization_signal'] == 'unknown'
        assert any('medical-benefit cost-share' in issue for issue in line['issues'])
        assert 'office' not in str(line.get('benefit_basis', '')).lower()


def test_verified_drug_and_procedure_terms_allocate_one_deductible_and_keep_pa_separate():
    raw = {'benefitsInformation': [
        {'code': '1', 'serviceTypeCodes': ['30'], 'inPlanNetworkIndicatorCode': 'Y'},
        {'code': 'C', 'serviceTypeCodes': ['30'], 'coverageLevelCode': 'IND',
         'timeQualifierCode': '29', 'inPlanNetworkIndicatorCode': 'Y', 'benefitAmount': '50'},
        {'code': 'G', 'serviceTypeCodes': ['30'], 'coverageLevelCode': 'IND',
         'timeQualifierCode': '29', 'inPlanNetworkIndicatorCode': 'Y', 'benefitAmount': '500'},
        {'code': 'A', 'serviceTypeCodes': ['1'], 'inPlanNetworkIndicatorCode': 'Y',
         'benefitPercent': '.20'},
        {'code': 'A', 'serviceTypeCodes': ['2'], 'inPlanNetworkIndicatorCode': 'Y',
         'benefitPercent': '.30'},
        {'code': 'B', 'serviceTypeCodes': ['98'], 'inPlanNetworkIndicatorCode': 'Y',
         'benefitAmount': '40'},
    ]}
    benefits = commercial.normalize_stedi_271(raw, '30', True)
    selected = _codes(('J0585', 80), ('64612', 1))
    rates = [{'code': row['code'], 'allowed_cents': 100,
              'source_reference': 'Synthetic exact-product contract'} for row in selected]
    evidence = {'reference': 'Synthetic payer portal decision', 'verified_at': DAY,
                'valid_from': DAY, 'valid_to': DAY, 'units': 80, 'status': 'valid'}
    reviews = {
        'J0585': {'benefits': {**evidence, 'service_type_code': '1',
                              'selected_ids': ['benefitsInformation[3]'],
                              'cost_share': 'coinsurance', 'deductible_applies': True},
                  'authorization': evidence, 'referral': {**evidence, 'status': 'not_required'}},
        '64612': {'benefits': {**evidence, 'service_type_code': '2',
                              'selected_ids': ['benefitsInformation[4]'],
                              'cost_share': 'coinsurance', 'deductible_applies': True},
                  'authorization': {**evidence, 'status': 'not_required'},
                  'referral': {**evidence, 'status': 'not_required'}},
    }
    price = visit_estimate.price_lines(selected, rates, benefits, {}, payload=raw,
                                       service_date=DAY, reviews=reviews)
    assert price['complete'] and price['patient_max_cents'] == 5630
    assert [line['calculation']['patient_cents'] for line in price['lines']] == [5600, 30]
    assert [line['benefits']['coinsurance_percent'] for line in price['lines']] == ['20.00', '30.00']
    assert all(line['benefits']['requirements']['authorization']['cleared'] for line in price['lines'])
    assert all(line['rate_source'] == 'Synthetic exact-product contract' for line in price['lines'])
    missing_rate = visit_estimate.price_lines(selected, rates[:1], benefits, {}, payload=raw,
                                              service_date=DAY, reviews=reviews)
    assert not missing_rate['complete'] and missing_rate['lines'][1]['calculation'] is None
    no_approval = {**reviews, 'J0585': {**reviews['J0585'], 'authorization': {}}}
    pending = visit_estimate.price_lines(selected, rates, benefits, {}, payload=raw,
                                         service_date=DAY, reviews=no_approval)
    assert not pending['lines'][0]['benefits']['requirements']['authorization']['cleared']
    assert pending['lines'][1]['benefits']['requirements']['authorization']['cleared']


def test_unresolved_botox_preserves_insurance_and_authorized_deferral():
    benefits = {'active': True, 'network_status': 'unknown',
                'identity': {'status': 'review', 'binding': 'synthetic'}}
    result = {'payment_mode': 'insurance', 'benefits': benefits,
              'identity': benefits['identity'], 'botox_review': {},
              'price_range': {'complete': False, 'lines': [],
                              'service_issues': ['Confirm the documented injection procedure.']}}
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] is None
    assert guidance['status'] == 'action_required'
    assert result['payment_mode'] == 'insurance'
    result['service_plan'] = {'kind': 'botox', 'recommended_ids': []}
    result['plan_details'] = {'stedi': {'names': ['Choice Plus']}}
    result['payer'] = 'UnitedHealthcare'
    result['codes'] = []
    sentence = amount_explanation.build(result, guidance)['sentence']
    assert 'select the documented injection, drug units' in sentence
    assert 'select the documented office CPT' not in sentence
    result['collection_policy'] = {'mode': 'defer_to_claim', 'approved_by': 'Admin',
                                   'approved_at': '2026-10-01T00:00:00Z', 'reference': 'Synthetic approval'}
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 0 and guidance['basis'] == 'claim_after_service'


@pytest.mark.parametrize('change', [None, 'unbound', 'wrong_date', 'secondary', 'wrong_product',
                                   'wrong_setting', 'drug_line', 'copay', 'exact_copay', 'denied', 'pending'])
def test_cigna_oap_single_botox_injection_defers_unverified_cost_sharing(change):
    codes = _codes(('64612', 1))
    identity = {'status': 'matched', 'match_version': 2, 'binding': 'synthetic-binding'}
    benefits = {'active': True, 'service_date_matches': True, 'identity': identity,
                'network_status': 'in_network', 'network_source': 'payer_participation_message'}
    line = {**codes[0], 'allowed_cents': 10000, 'benefit_basis': 'Service category needs mapping',
            'benefits': {'copay_cents': None, 'coinsurance_percent': '20',
                         'deductible_remaining_cents': 0, 'oop_remaining_cents': 200000}}
    result = {'payment_mode': 'insurance', 'payer': 'Cigna', 'stedi_payer': {'id': 'HGJLR'},
              'plan_details': {'stedi': {'names': ['Open Access Plus']}}, 'service_date': DAY,
              'checked_at': f'{DAY}T10:00:00Z',
              'appointment_context': {'place_of_service': '11'}, 'eligibility_request_state': 'complete',
              'nmct_fixed_office_copay_advance_enabled': True, 'benefits': benefits, 'codes': codes,
              'service_plan': {'kind': 'botox'}, 'botox_review': {},
              'price_range': {'mode': 'services', 'complete': False, 'lines': [line],
                              'service_issues': botox_review.clinical_issues(codes, {})}}
    if change == 'unbound':
        benefits.pop('identity')
    elif change == 'wrong_date':
        benefits['service_date_matches'] = False
    elif change == 'secondary':
        benefits['has_secondary'] = True
    elif change == 'wrong_product':
        result['plan_details']['stedi']['names'] = ['PPO']
    elif change == 'wrong_setting':
        result['appointment_context']['place_of_service'] = '22'
    elif change == 'drug_line':
        codes.extend(_codes(('J0585', 100)))
        result['price_range']['lines'].extend(codes[1:])
    elif change == 'copay':
        line['benefits']['copay_cents'] = 3000
    elif change == 'exact_copay':
        result['cpt_authorization'] = {'financial_terms': {'64612': {'copay_cents': 3000}}}
    elif change == 'denied':
        line['benefits']['requirements'] = {'authorization': {'required': 'required', 'status': 'denied'}}
    elif change == 'pending':
        result['eligibility_request_state'] = 'pending'
    guidance = collection_guidance.build(result)
    assert 'chart evidence reference' in result['price_range']['service_issues'][0]
    if change:
        assert (guidance.get('collection_rule') or {}).get('mode') != 'cigna_cost_estimate_deferral'
    else:
        assert guidance['amount_cents'] == 0
        assert guidance['basis'] == 'claim_after_service'
        assert guidance['collection_rule']['mode'] == 'cigna_cost_estimate_deferral'
        summary = encounter_summary.build({**result, 'collection_guidance': guidance})
        assert summary['collect_today_cents'] == 0
        assert summary['estimated_total_patient_min_cents'] is None
