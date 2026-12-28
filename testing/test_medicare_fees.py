"""Synthetic checks for the clinic-approved Medicare fee schedule."""
from __future__ import annotations

import hashlib
import json
from unittest.mock import MagicMock

from app.core import patient_store
from app.core.patient_schema_insurance import initialize_insurance
from app.insurance import amount_explanation, arrival_zero_default, collection_guidance, commercial, encounter_summary, medicare_fees
from app.api.routers.commercial_flow.commercial_previsit_network_guard import apply_nmct_contract_absence
from app.api.routers import commercial_estimator as api
from app.api.routers.commercial_flow import commercial_previsit_pricing as previsit_pricing
from app.api.routers.commercial_flow import commercial_previsit_saved_pricing as saved_pricing
from app.api.routers.commercial_flow.commercial_previsit_medicare import apply_part_b_met_deductible


def test_original_medicare_general_met_deductible_applies_to_dbs_scope():
    identity = {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}
    benefits = {'original_medicare': True, 'active': True, 'identity': identity,
                'deductible_remaining_cents': None,
                'review_reasons': ['Confirm the remaining individual deductible that applies to this visit.']}
    row = {'code': 'C', 'serviceTypeCodes': ['30'], 'insuranceType': 'MEDICARE_PART_B',
           'timeQualifier': 'REMAINING', 'coverageLevel': 'INDIVIDUAL',
           'benefitAmount': '0'}
    apply_part_b_met_deductible({'benefitsInformation': [row]}, '2026-10-07', benefits)
    assert benefits['deductible_remaining_cents'] == 0
    assert benefits['deductible_id'] == 'benefitsInformation[0]'
    assert benefits['deductible_applicability'] == 'ALREADY_MET'
    assert not benefits['review_reasons']
    conflicted = {**benefits, 'deductible_remaining_cents': None}
    apply_part_b_met_deductible({'benefitsInformation': [row, {**row, 'benefitAmount': '100'}]},
                                '2026-10-07', conflicted)
    assert conflicted['deductible_remaining_cents'] is None


def test_medicare_office_line_keeps_general_part_b_met_deductible(monkeypatch):
    """An office STC 98 re-normalization must retain the sourced STC 30 Part B balance."""
    payload = {'payerId': 'CMS', 'plans': [{'benefits': {
        'statuses': [{'status': 'ACTIVE_COVERAGE', 'insuranceType': 'MEDICARE_PART_A',
                      'service': {'system': 'STC', 'value': '30'}},
                     {'status': 'ACTIVE_COVERAGE', 'insuranceType': 'MEDICARE_PART_B',
                      'service': {'system': 'STC', 'value': '30'}}],
        'coInsurance': [{'insuranceType': 'MEDICARE_PART_B', 'percent': '0.2',
                         'service': {'system': 'STC', 'value': '30'}}],
        'deductible': [{'insuranceType': 'MEDICARE_PART_A', 'amount': '1736',
                        'coverageLevel': 'INDIVIDUAL', 'timePeriod': 'REMAINING',
                        'service': {'system': 'STC', 'value': '30'}},
                       {'insuranceType': 'MEDICARE_PART_B', 'amount': '0',
                        'coverageLevel': 'INDIVIDUAL', 'timePeriod': 'REMAINING',
                        'service': {'system': 'STC', 'value': '30'}}],
    }}]}
    bound = {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}
    benefits = commercial.normalize_stedi_271(payload, '30', False, service_date='2026-12-03',
                                               place_of_service='11')
    benefits.update(identity=bound, original_medicare=True)
    apply_part_b_met_deductible(payload, '2026-12-03', benefits)
    assert benefits['deductible_remaining_cents'] == 0
    monkeypatch.setattr(medicare_fees, 'estimate_rate', lambda *args, **kwargs: {
        'id': 'medicare:synthetic:99204', 'code': '99204', 'modifier': '',
        'allowed_cents': 18049, 'basis': 'medicare_fee_schedule',
        'source_reference': 'Synthetic database row', 'effective_from': '2026-11-13'})
    priced, issues = api._previsit_range('synthetic-clinic',
        {'service_date': '2026-12-03', 'place_of_service': '11'},
        {'rendering_provider': {'npi': '1234567890'}}, 'CMS',
        [{'id': 'office', 'code': '99204', 'units': 1, 'modifiers': []}], benefits,
        payload=payload, review={'selected_ids': ['office']})
    assert not issues
    line = priced['lines'][0]
    assert line['benefits']['deductible_remaining_cents'] == 0
    assert line['benefits']['deductible_applicability'] == 'ALREADY_MET'
    assert priced['complete'] is True
    assert line['calculation']['patient_cents'] == 3610


def test_schema_defines_fee_table_without_seeding_amounts():
    cursor = MagicMock()
    initialize_insurance(cursor)
    statements = [call.args[0] for call in cursor.execute.call_args_list]
    assert any('CREATE TABLE IF NOT EXISTS medicare_fee_schedule' in sql for sql in statements)
    assert not any('INSERT INTO medicare_fee_schedule' in sql for sql in statements)
    assert not any('INSERT INTO medicare_fee_schedule' in call.args[0]
                   for call in cursor.executemany.call_args_list)


def test_lookup_reads_database_value_and_rejects_unpriced_scope(monkeypatch):
    db = MagicMock()
    db.__enter__.return_value = db
    db.execute.return_value.fetchone.return_value = {
        'code': '99204', 'allowed_cents': 18050,
        'source_reference': 'Synthetic adjusted database row', 'effective_from': '2026-11-13'}
    monkeypatch.setattr(patient_store, '_connection', lambda: db)
    args = dict(service_date='2026-11-13', place_of_service='11',
                provider_npi='1234567890', patient_binding='synthetic-binding')
    rate = medicare_fees.estimate_rate('99204', [], 1, **args)
    assert rate['allowed_cents'] == 18050
    assert rate['source_reference'] == 'Synthetic adjusted database row'
    assert medicare_fees.estimate_rate('99204', ['25'], 1, **args) is None
    assert medicare_fees.estimate_rate('99204', [], 1,
        **{**args, 'service_date': '2026-11-12'}) is None
    assert medicare_fees.estimate_rate('99204', [], 1,
        **{**args, 'patient_binding': ''}) is None


def test_live_visit_uses_medicare_database_fee_for_original_and_advantage(monkeypatch):
    def lookup(code, modifiers, units, *, service_date, place_of_service, provider_npi, patient_binding):
        if code != '99204' or modifiers or not patient_binding:
            return None
        return {'id': 'medicare:99204', 'code': code, 'modifier': '',
                'allowed_cents': 18049, 'basis': 'medicare_fee_schedule',
                'source_reference': 'Synthetic approved database row',
                'effective_from': '2026-11-13', 'service_date': service_date,
                'place_of_service': place_of_service, 'provider_npi': provider_npi,
                'patient_binding': patient_binding}
    monkeypatch.setattr(medicare_fees, 'estimate_rate', lookup)
    inputs = {'service_date': '2026-11-13', 'place_of_service': '11'}
    source = {'rendering_provider': {'npi': '1234567890'}}
    codes = [{'id': 'office', 'code': '99204', 'units': 1, 'modifiers': []}]
    base = {'active': True, 'coverage_level': 'individual', 'service_date_matches': True,
            'identity': {'binding': 'synthetic-binding', 'status': 'matched', 'match_version': 2},
            'cost_share': 'coinsurance', 'coinsurance_percent': '20',
            'deductible_remaining_cents': 0, 'oop_remaining_cents': 100000,
            'referral_signal': 'not_required', 'authorization_signal': 'not_required',
            'review_reasons': [], 'requires_review': False}
    for payer_id, name, network in [
        ('CMSMED', 'Original Medicare', 'in_network'),
        ('87726', 'Regional Medicare Advantage PPO', 'out_of_network'),
    ]:
        benefits = {**base, 'network_status': network,
                    'network_source': 'clinic_contract_inventory',
                    'plan_details': {'names': [name]}}
        priced, issues = api._previsit_range('synthetic-clinic', inputs, source, payer_id,
            codes, benefits, review={'selected_ids': ['office']})
        assert not issues
        assert priced['lines'][0]['allowed_basis'] == 'medicare_fee_schedule'
        assert priced['lines'][0]['allowed_cents'] == 18049
        assert priced['complete'] and priced['patient_max_cents'] == 3610


def test_original_medicare_office_without_network_or_oop_returns_twenty_percent(monkeypatch):
    def lookup(code, modifiers, units, *, service_date, place_of_service, provider_npi, patient_binding):
        return {'id': 'synthetic-medicare-fee', 'code': code, 'modifier': '',
                'allowed_cents': 11960, 'basis': 'medicare_fee_schedule',
                'source_reference': 'Synthetic approved fee', 'effective_from': '2026-11-13',
                'service_date': service_date, 'place_of_service': place_of_service,
                'provider_npi': provider_npi, 'patient_binding': patient_binding}
    monkeypatch.setattr(medicare_fees, 'estimate_rate', lookup)
    identity = {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}
    benefits = {'active': True, 'original_medicare': True, 'has_secondary': False,
        'service_date_matches': True, 'coverage_level': 'individual', 'identity': identity,
        'network_status': 'unknown', 'deductible_remaining_cents': 0,
        'coinsurance_percent': '20.0', 'copay_cents': None, 'oop_remaining_cents': None,
        'referral_signal': 'unknown', 'authorization_signal': 'unknown',
        'review_reasons': ['Confirm the remaining individual out-of-pocket maximum.',
                           "Confirm the plan's referral requirement and, if required, that a referral is on file."],
        'requires_review': True}
    code = {'id': 'office', 'code': '99203', 'units': 1, 'modifiers': []}
    price, issues = api._previsit_range('synthetic-clinic',
        {'service_date': '2026-11-19', 'place_of_service': '11'},
        {'rendering_provider': {'npi': '1234567890'}}, 'JDNSN', [code], benefits,
        review={'selected_ids': ['office']})
    assert not issues and price['complete']
    assert price['lines'][0]['calculation']['patient_cents'] == 2392
    result = {'payer': 'Original Medicare', 'stedi_payer': {'id': 'JDNSN'},
              'benefits': benefits, 'identity': identity, 'price_range': price,
              'codes': [code], 'selected_ids': ['office']}
    guidance = collection_guidance.build(result)
    summary = encounter_summary.build({**result, 'collection_guidance': guidance})
    assert guidance['amount_cents'] == 2392
    assert summary['collect_today_cents'] == 2392
    protected = {**result, 'benefits': {**benefits, 'qmb_status': 'protected'}}
    protected_guidance = collection_guidance.build(protected)
    assert protected_guidance['amount_cents'] == 0
    assert protected_guidance['basis'] == 'qmb_protection'
    protected_summary = encounter_summary.build({**protected, 'collection_guidance': protected_guidance})
    assert protected_summary['collect_today_cents'] == 0
    assert protected_summary['estimated_total_patient_max_cents'] == 0
    unpriced = {**protected, 'price_range': {**price, 'complete': False,
        'lines': [{**price['lines'][0], 'calculation': None}]}}
    unpriced_guidance = collection_guidance.build(unpriced)
    assert unpriced_guidance['amount_cents'] == 0
    assert encounter_summary.build({**unpriced, 'collection_guidance': unpriced_guidance})['collect_today_cents'] == 0
    protected_with_qmb_payer = {**unpriced, 'benefits': {
        **unpriced['benefits'], 'has_secondary': True}}
    qmb_payer_guidance = collection_guidance.build(protected_with_qmb_payer)
    assert qmb_payer_guidance['amount_cents'] == 0
    assert qmb_payer_guidance['basis'] == 'qmb_protection'
    assert encounter_summary.build({**protected_with_qmb_payer,
        'collection_guidance': qmb_payer_guidance})['collect_today_cents'] == 0


def test_original_medicare_secondary_defers_primary_share(monkeypatch):
    def lookup(code, modifiers, units, *, service_date, place_of_service, provider_npi, patient_binding):
        return {'id': f'synthetic-medicare-{code}', 'code': code, 'modifier': '',
                'allowed_cents': 11960 if code == '99203' else 9633,
                'basis': 'medicare_fee_schedule', 'source_reference': 'Synthetic approved fee',
                'effective_from': '2026-11-13', 'service_date': service_date,
                'place_of_service': place_of_service, 'provider_npi': provider_npi,
                'patient_binding': patient_binding}
    monkeypatch.setattr(medicare_fees, 'estimate_rate', lookup)
    for code in ('99203', '99213'):
        identity = {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}
        benefits = {'active': True, 'original_medicare': True, 'has_secondary': True,
            'service_date_matches': True, 'coverage_level': 'individual', 'identity': identity,
            'network_status': 'unknown', 'deductible_remaining_cents': 0,
            'coinsurance_percent': '20', 'copay_cents': None, 'oop_remaining_cents': None,
            'referral_signal': 'not_required', 'authorization_signal': 'not_required',
            'review_reasons': ['Confirm which plan pays first and how additional coverage applies.'],
            'requires_review': True}
        selected = {'id': 'office', 'code': code, 'units': 1, 'modifiers': []}
        price, issues = api._previsit_range('synthetic-clinic',
            {'service_date': '2026-11-23', 'place_of_service': '11'},
            {'rendering_provider': {'npi': '1234567890'}}, 'JDNSN', [selected], benefits,
            review={'selected_ids': ['office']})
        assert not issues and price['lines'][0]['allowed_cents'] in {9633, 11960}
        result = {'payer': 'Original Medicare', 'stedi_payer': {'id': 'JDNSN'},
            'service_date': '2026-11-23', 'benefits': benefits, 'identity': identity,
            'price_range': price, 'codes': [selected], 'selected_ids': ['office'],
            'service_selection_status': 'approved', 'payment_mode': 'insurance',
            'insurance_details': {'coverage_id': 'primary'},
            'coverage_records': [
                {'id': 'primary', 'status': 'active', 'order': 1, 'payer': ['Medicare of Texas']},
                {'id': 'secondary', 'status': 'active', 'order': 2, 'payer': ['Supplement']},
            ], 'recovery': {'reason_code': 'multiple_active_policies', 'active_policy_count': 2}}
        guidance = collection_guidance.build(result)
        assert guidance['amount_cents'] == 0
        assert guidance['basis'] == 'claim_after_service'
        assert guidance['collection_rule']['mode'] == 'original_medicare_office_deferral'
        payer_order = {**result, 'benefits': {**benefits, 'primary_secondary_order': {
            'status': 'verified', 'primary_payer_id': 'JDNSN',
            'secondary_payer': 'Supplement', 'evidence_paths': ['synthetic-row']}}}
        assert collection_guidance.build(payer_order)['amount_cents'] == 0
        approved_policy = {**result, 'collection_policy': {
            'mode': 'collect_supported_advance', 'approved_by': 'synthetic-user',
            'approved_at': '2026-11-01', 'reference': 'synthetic-approval'}}
        assert collection_guidance.build(approved_policy)['collection_rule']['mode'] == 'original_medicare_office_deferral'
        assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 0
        preview = {**result, 'service_selection_status': 'preview',
                   'service_plan': {'recommended_ids': ['office']}}
        assert collection_guidance.build(preview)['amount_cents'] == 0
        paid = collection_guidance.build(result, {'payments': {'reference': 'synthetic-receipt',
                                                               'amount_cents': 500}})
        assert paid['amount_cents'] == 0
        assert encounter_summary.build({**result, 'collection_guidance': paid},
            {'payments': {'reference': 'synthetic-receipt', 'amount_cents': 500}})['collect_today_cents'] == 0
        protected = {**result, 'benefits': {**benefits, 'qmb_status': 'protected'}}
        assert collection_guidance.build(protected)['basis'] == 'qmb_protection'
        msp = {**result, 'benefits': {**benefits, 'medicare_part_b_secondary': {'status': 'reported'}}}
        assert collection_guidance.build(msp)['amount_cents'] == 0
        reversed_order = {**result, 'coverage_records': [
            {**result['coverage_records'][0], 'order': 2},
            {**result['coverage_records'][1], 'order': 1}]}
        assert collection_guidance.build(reversed_order)['amount_cents'] == 0
        conflicting_cob = {**result, 'coordination': {'status': 'primacy_reported',
            'payer_roles': [{'role': 'Primary Payer', 'payer_name': 'Other Plan'}]}}
        assert collection_guidance.build(conflicting_cob)['amount_cents'] == 0
        advantage = {**result, 'benefits': {**benefits,
            'plan_details': {'names': ['Example Medicare Advantage PPO']}}}
        assert collection_guidance.build(advantage)['amount_cents'] is None


def test_original_medicare_not_marked_out_of_network_by_missing_commercial_contract():
    result = {'payer': 'Medicare of Texas'}
    benefits = {'active': True, 'original_medicare': True, 'network_status': 'unknown'}
    assert not apply_nmct_contract_absence(result, benefits, 'Medicare of Texas', None,
                                           '2026-11-23', True)
    assert benefits['network_status'] == 'unknown'


def test_original_medicare_mixed_injection_visit_defers_unpriced_share():
    identity = {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}
    benefits = {'active': True, 'original_medicare': True, 'has_secondary': False,
                'service_date_matches': True, 'network_status': 'unknown',
                'deductible_remaining_cents': 0, 'coinsurance_percent': '20',
                'identity': identity}
    result = {'payer': 'Medicare of Texas', 'service_date': '2026-11-30',
              'stedi_payer': {'id': 'JDNSN'}, 'identity': identity, 'benefits': benefits,
              'service_selection_status': 'preview',
              'service_plan': {'recommended_ids': ['office', 'injection']},
              'codes': [{'id': 'office', 'code': '99212', 'units': 1},
                        {'id': 'injection', 'code': '96372', 'units': 1}],
              'price_range': {'mode': 'services', 'complete': False, 'lines': [
                  {'id': 'office', 'code': '99212', 'units': 1, 'allowed_cents': None,
                   'calculation': None, 'benefits': benefits},
                  {'id': 'injection', 'code': '96372', 'units': 1,
                   'allowed_cents': 1547, 'allowed_basis': 'medicare_fee_schedule',
                   'calculation': None, 'benefits': benefits}]}}
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 0
    assert guidance['basis'] == 'claim_after_service'
    assert guidance['collection_rule']['mode'] == 'original_medicare_injection_deferral'
    assert 'injection' in guidance['reason'].lower()
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 0
    for changed in ({'active': False}, {'service_date_matches': False},
                    {'source_errors': [{'kind': 'rejected'}]}):
        unsafe = {**result, 'benefits': {**benefits, **changed}}
        assert collection_guidance.build(unsafe)['amount_cents'] is None


def test_original_medicare_unpriced_ncs_has_explicit_claim_first_zero():
    identity = {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}
    benefits = {'active': True, 'original_medicare': True, 'has_secondary': False,
                'service_date_matches': True, 'network_status': 'unknown',
                'deductible_annual_cents': 28300, 'deductible_remaining_cents': None,
                'coinsurance_percent': '20.0', 'qmb_status': 'unknown', 'identity': identity}
    line = {'id': 'ncs', 'code': '95907', 'units': 1, 'modifiers': [],
            'allowed_cents': None, 'calculation': None, 'benefits': benefits}
    result = {'payer': 'Medicare of Texas', 'service_date': '2026-11-30',
              'stedi_payer': {'id': 'JDNSN'}, 'identity': identity, 'benefits': benefits,
              'selected_ids': ['ncs'], 'service_selection_status': 'approved',
              'codes': [{'id': 'ncs', 'code': '95907', 'units': 1, 'modifiers': []}],
              'price_range': {'mode': 'services', 'complete': False, 'lines': [line]}}
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 0
    assert guidance['collection_rule']['mode'] == 'original_medicare_ncs_deferral'
    assert '95907' in guidance['reason']
    assert 'deductible' in guidance['reason'].lower()
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 0
    explanation = amount_explanation.build(result, guidance)
    assert explanation['reason_code'] == 'collection_deferred'
    assert 'network link' not in explanation['sentence']
    assert '95907' in explanation['sentence']
    for changed in ({'active': False}, {'service_date_matches': False},
                    {'source_errors': [{'kind': 'rejected'}]}):
        unsafe = {**result, 'benefits': {**benefits, **changed}}
        assert collection_guidance.build(unsafe)['amount_cents'] is None


def test_original_medicare_uncoded_emg_booking_collects_no_advance():
    identity = {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}
    benefits = {'active': True, 'original_medicare': True, 'has_secondary': False,
                'service_date_matches': True, 'network_status': 'unknown',
                'deductible_annual_cents': 28300, 'deductible_remaining_cents': 0,
                'coinsurance_percent': '20.0', 'qmb_status': 'unknown', 'identity': identity}
    codes = [{'id': f'ncs-option:{code}', 'code': str(code), 'units': 1,
              'source': 'conditional NCS alternative'} for code in range(95907, 95914)]
    result = {'payer': 'Medicare of Texas', 'service_date': '2026-12-03',
              'stedi_payer': {'id': 'JDNSN'}, 'identity': identity, 'benefits': benefits,
              'service_selection_status': 'preview',
              'service_plan': {'kind': 'emg_ncs', 'method': 'unavailable', 'recommended_ids': []},
              'provisional_scenario': {'kind': 'ncs_study_count', 'count': 1},
              'selected_ids': [], 'codes': codes,
              'price_range': {'mode': 'alternatives', 'complete': False,
                              'lines': [{**code, 'modifiers': [], 'allowed_cents': None,
                                         'calculation': None, 'benefits': benefits} for code in codes]}}
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 0
    assert guidance['basis'] == 'claim_after_service'
    assert guidance['collection_rule']['mode'] == 'original_medicare_uncoded_emg_deferral'
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 0
    for changed in ({'active': False}, {'service_date_matches': False},
                    {'source_errors': [{'kind': 'rejected'}]}, {'has_secondary': True}):
        unsafe = {**result, 'benefits': {**benefits, **changed}}
        assert collection_guidance.build(unsafe)['amount_cents'] is None
    assert collection_guidance.build({**result, 'identity': {'status': 'unmatched'}})['amount_cents'] is None
    assert collection_guidance.build({**result, 'price_range': {
        **result['price_range'], 'service_issues': ['Confirm the selected procedure.']}})['amount_cents'] is None
    modified_lines = [dict(line) for line in result['price_range']['lines']]
    modified_lines[0]['modifiers'] = ['TC']
    assert collection_guidance.build({**result, 'price_range': {
        **result['price_range'], 'lines': modified_lines}})['amount_cents'] is None
    assert collection_guidance.build({**result, 'service_plan': {'kind': 'office'}})['amount_cents'] is None


def test_original_medicare_dbs_with_secondary_collects_refundable_primary_share(monkeypatch):
    monkeypatch.setattr(medicare_fees, 'estimate_rate', lambda *args, **kwargs: None)
    identity = {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}
    benefits = {'active': True, 'original_medicare': True, 'has_secondary': True,
                'service_date_matches': None, 'network_status': 'unknown',
                'deductible_remaining_cents': 0, 'coinsurance_percent': '20.0',
                'identity': identity}
    result = {'payer': 'Medicare of Texas', 'service_date': '2026-10-07',
              'stedi_payer': {'id': 'JDNSN'}, 'identity': identity, 'benefits': benefits,
              'payment_mode': 'insurance', 'service_selection_status': 'approved',
              'appointment_context': {'place_of_service': '11'},
              'insurance_details': {'coverage_id': 'primary'},
              'coverage_records': [
                  {'id': 'primary', 'status': 'active', 'order': 1, 'payer': ['Medicare of Texas']},
                  {'id': 'secondary', 'status': 'active', 'order': 2, 'payer': ['Blue Cross Texas']}],
              'recovery': {'reason_code': 'multiple_active_policies', 'active_policy_count': 2},
              'codes': [{'id': 'office', 'code': '99214', 'units': None, 'modifiers': [],
                         'source': 'eCW scheduled service'},
                        {'id': 'device', 'code': '95970', 'units': None, 'modifiers': [],
                         'source': 'eCW scheduled service'}],
              'selected_ids': ['office', 'device']}
    price, issues = api._previsit_range('synthetic-clinic',
        {'service_date': '2026-10-07', 'place_of_service': '11', 'reason': 'DBS programming'},
        {'rendering_provider': {'npi': '1234567890'}}, 'JDNSN', result['codes'], benefits,
        review={'selected_ids': result['selected_ids']})
    assert not price['complete'] and [line['code'] for line in price['lines']] == ['99214', '95970']
    assert all(line['units'] is None for line in price['lines'])
    assert issues
    result['price_range'] = price
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 3151
    assert guidance['basis'] == 'medicare_dbs_refundable_advance'
    assert guidance['reference_total_cents'] == 15754
    assert guidance['reference_lines'] == [
        {'code': '99214', 'allowed_cents': 13741, 'primary_coinsurance_cents': 2748,
         'assumed_units': 1, 'source': 'public_cms_q4_houston'},
        {'code': '95970', 'allowed_cents': 2013, 'primary_coinsurance_cents': 403,
         'assumed_units': 1, 'source': 'public_cms_q4_houston'}]
    assert guidance['collection_rule']['mode'] == 'original_medicare_dbs_refundable_advance'
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 3151
    reversed_records = {**result, 'coverage_records': list(reversed(result['coverage_records']))}
    assert collection_guidance.build(reversed_records)['amount_cents'] == 3151
    paid = {'payments': {'reference': 'synthetic-receipt', 'amount_cents': 500}}
    paid_guidance = collection_guidance.build(result, paid)
    assert paid_guidance['amount_cents'] == 2651
    assert encounter_summary.build({**result, 'collection_guidance': paid_guidance}, paid)['collect_today_cents'] == 2651
    protected = {**result, 'benefits': {**benefits, 'qmb_status': 'protected'}}
    assert collection_guidance.build(protected)['amount_cents'] == 0
    wrong_code = {**result, 'codes': [{**result['codes'][0], 'code': '99213'}, result['codes'][1]]}
    assert collection_guidance.build(wrong_code)['amount_cents'] != 3151
    programmed = {**result, 'service_date': '2026-11-30',
                  'codes': [result['codes'][0], {**result['codes'][1], 'code': '95983'}],
                  'price_range': {**price, 'lines': [price['lines'][0], {
                      **price['lines'][1], 'code': '95983', 'unit_allowed_cents': 5289,
                      'allowed_basis': 'medicare_fee_schedule',
                      'rate_resolution': {'status': 'RESOLVED'},
                      'rate_effective_from': '2026-11-13'}]}}
    assert collection_guidance.build(programmed)['amount_cents'] == 3806
    no_programming_fee = {**programmed, 'price_range': {**programmed['price_range'],
        'lines': [price['lines'][0], {**programmed['price_range']['lines'][1],
            'unit_allowed_cents': None, 'rate_resolution': {'status': 'RATE_UNAVAILABLE'}}]}}
    assert collection_guidance.build(no_programming_fee)['amount_cents'] != 3806
    for changed in ({'active': False}, {'service_date_matches': False},
                    {'source_errors': [{'kind': 'rejected'}]}):
        assert collection_guidance.build({**result, 'benefits': {**benefits, **changed}})['amount_cents'] is None
    blocked = {**result, 'benefits': {**benefits, 'active': None},
               'eligibility_failure': {'kind': 'provider_enrollment'},
               'eligibility_request_state': 'not_requested'}
    assert collection_guidance.build(blocked)['amount_cents'] is None


def test_pending_medicare_eligibility_has_no_saved_zero_amount():
    result = {'nmct_fixed_office_copay_advance_enabled': True,
              'eligibility_request_state': 'pending', 'payment_mode': 'insurance'}
    guidance = arrival_zero_default.apply(result, collection_guidance.build(result))
    assert guidance['amount_cents'] is None


def test_original_medicare_prices_without_commercial_connection(monkeypatch):
    monkeypatch.setattr(previsit_pricing._api.commercial_store, 'list_connections', lambda _: [])
    monkeypatch.setattr(previsit_pricing._api.network_participation, 'is_nmct_practice', lambda _: True)
    monkeypatch.setattr(previsit_pricing._api.staff_store, 'list_library', lambda _: [])
    monkeypatch.setattr(previsit_pricing._api.network_participation, 'nmct_library_contract', lambda *args: None)
    monkeypatch.setattr(previsit_pricing.library_network_exclusions, 'applicable_exclusion', lambda *args: None)
    monkeypatch.setattr(previsit_pricing, 'apply_nmct_product_attestation', lambda *args: False)
    monkeypatch.setattr(medicare_fees, 'estimate_rate', lambda code, modifiers, units, **scope: {
        'id': 'synthetic-medicare-fee', 'code': code, 'modifier': '', 'allowed_cents': 9633,
        'basis': 'medicare_fee_schedule', 'source_reference': 'Synthetic clinic fee',
        'effective_from': '2026-11-13', **scope})
    identity = {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}
    benefits = {'active': True, 'original_medicare': True, 'has_secondary': False,
        'service_date_matches': True, 'coverage_level': 'individual', 'identity': identity,
        'network_status': 'unknown', 'deductible_remaining_cents': 0,
        'coinsurance_percent': '20', 'copay_cents': None, 'oop_remaining_cents': None,
        'referral_signal': 'not_required', 'authorization_signal': 'not_required',
        'review_reasons': [], 'requires_review': False}
    result = {'payer': 'Medicare of Texas', 'codes': [
        {'id': 'office', 'code': '99213', 'units': 1, 'modifiers': []}], 'issues': []}
    previsit_pricing._attach_previsit_pricing(result, 'synthetic-clinic',
        {'service_date': '2026-11-23', 'place_of_service': '11'},
        {'rendering_provider': {'npi': '1234567890'}}, 'JDNSN', benefits,
        review={'selected_ids': ['office']})
    assert result['price_range']['lines'][0]['allowed_cents'] == 9633
    assert result['price_range']['patient_min_cents'] == 1927
    assert benefits['network_status'] == 'in_network'
    assert benefits['network_source'] == 'clinic_nmct_insurer_policy'
    assert 'temporary_rate_reference' not in result
    result.update(stedi_payer={'id': 'JDNSN'}, benefits=benefits, identity=identity,
                  selected_ids=['office'], service_selection_status='approved')
    assert collection_guidance.build(result)['amount_cents'] == 1927


def test_structured_qmb_period_blocks_medicare_cost_sharing():
    response = {'payerId': 'CMS', 'benefitsInformation': [
        {'code': '1', 'serviceTypeCodes': ['30'], 'coverageLevelCode': 'IND',
         'insuranceTypeCode': 'MB'},
        {'code': '1', 'serviceTypeCodes': ['30'], 'coverageLevelCode': 'IND',
         'insuranceTypeCode': 'QM',
         'dates': {'eligibility': {'start': '2026-01-01', 'end': '2026-12-31'}}},
    ]}
    active = commercial.normalize_stedi_271(response, '98', False,
                                              service_date='2026-11-23')
    assert active['qmb_status'] == 'protected'
    later = commercial.normalize_stedi_271(response, '98', False,
                                             service_date='2027-01-01')
    assert later['qmb_status'] == 'unknown'


def test_new_stedi_qmb_plan_period_applies_only_on_visit_date():
    response = {'payerId': 'CMS', 'plans': [{'benefits': {
        'statuses': [{'service': {'system': 'STC', 'value': '30'},
                      'status': 'ACTIVE_COVERAGE', 'insuranceType': 'MEDICARE_PART_B',
                      'dates': {'plan': {'start': '2026-10-01'}}}],
        'coInsurance': [{'service': {'system': 'STC', 'value': '30'},
                         'insuranceType': 'QUALIFIED_MEDICARE_BENEFICIARY',
                         'percentage': '0',
                         'dates': {'plan': {'start': '2026-11-01', 'end': '2026-12-31'}}}],
    }}]}
    for service_date, expected in [('2026-10-30', 'unknown'),
                                   ('2026-11-30', 'protected'),
                                   ('2027-01-01', 'unknown')]:
        result = commercial.normalize_stedi_271(response, '98', False,
                                                service_date=service_date)
        assert result['qmb_status'] == expected


def test_saved_medicare_reprices_from_verified_271_and_current_fee(monkeypatch):
    payload = {'payerId': 'CMS', 'benefitsInformation': [
        {'code': '1', 'serviceTypeCodes': ['30'], 'coverageLevelCode': 'IND',
         'insuranceTypeCode': 'MB'},
        {'code': 'C', 'serviceTypeCodes': ['30'], 'coverageLevelCode': 'IND',
         'timeQualifierCode': '29', 'benefitAmount': '0'},
        {'code': 'A', 'serviceTypeCodes': ['30'], 'coverageLevelCode': 'IND',
         'benefitPercent': '.20'},
    ]}
    raw = json.dumps(payload).encode()
    monkeypatch.setattr(saved_pricing._api.object_store, 'get_object_bytes', lambda _: raw)
    identity = {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}
    fresh = {'active': True, 'original_medicare': True, 'has_secondary': True,
        'service_date_matches': True, 'coverage_level': 'individual', 'identity': identity,
        'network_status': 'unknown', 'deductible_remaining_cents': 0,
        'coinsurance_percent': '20', 'copay_cents': None, 'oop_remaining_cents': None,
        'referral_signal': 'not_required', 'authorization_signal': 'not_required',
        'review_reasons': ['Confirm which plan pays first and how additional coverage applies.'],
        'requires_review': True}
    monkeypatch.setattr(saved_pricing._api, '_case_benefits', lambda *args: fresh)
    monkeypatch.setattr(medicare_fees, 'estimate_rate', lambda code, modifiers, units, **scope: {
        'id': 'synthetic-medicare-fee', 'code': code, 'modifier': '', 'allowed_cents': 9633,
        'basis': 'medicare_fee_schedule', 'source_reference': 'Synthetic clinic fee',
        'effective_from': '2026-11-13', **scope})
    selected = {'id': 'office', 'code': '99213', 'units': 1, 'modifiers': []}
    case = {'previsit': {'request_state': 'complete'}, 'previsit_raw_object_key': 'synthetic-key',
        'previsit_raw_sha256': hashlib.sha256(raw).hexdigest(),
        'previsit_context': {'payer_id': 'JDNSN',
            'inputs': {'service_date': '2026-11-23', 'place_of_service': '11'},
            'source': {'rendering_provider': {'npi': '1234567890'}}},
        'visit_review': {'selected_ids': ['office']}}
    result = {'payer': 'Medicare of Texas', 'benefits': {**fresh, 'network_status': 'out_of_network',
        'network_source': 'clinic_no_insurer_contract'},
        'identity': identity, 'codes': [selected], 'price_range': {'lines': []},
        'service_date': '2026-11-23', 'service_selection_status': 'approved',
        'selected_ids': ['office'], 'insurance_details': {'coverage_id': 'primary'},
        'coverage_records': [
            {'id': 'primary', 'status': 'active', 'order': 1, 'payer': ['Medicare of Texas']},
            {'id': 'secondary', 'status': 'active', 'order': 2, 'payer': ['Supplement']}],
        'temporary_rate_reference': {'source': 'old BCBS proxy'}}
    saved_pricing.refresh_saved_network_pricing(result, case, 'synthetic-clinic', None,
                                                ('out_of_network', 'clinic_no_insurer_contract'))
    saved_pricing.refresh_saved_cross_payer_planning(result, case, 'synthetic-clinic', None)
    assert result['price_range']['lines'][0]['allowed_cents'] == 9633
    assert result['price_range']['lines'][0]['allowed_basis'] == 'medicare_fee_schedule'
    assert 'temporary_rate_reference' not in result
    assert collection_guidance.build(result)['amount_cents'] == 0
