"""Refundable BlueCard office deposit with explicit family applicability and a scoped fee."""

import pytest

from app.insurance import collection_guidance, encounter_summary
from testing.synthetic_policy import ADVANCE_POLICY


def booked():
    identity = {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}
    def term(key, kind, stc, amount=None, *, level='INDIVIDUAL', network='IN_NETWORK', period='', note='', percent=None):
        return {'id': key, 'kind': kind, 'service_type_code': stc, 'amount_cents': amount,
                'coverage_level': level, 'network': network, 'time_period': period,
                'plan_association': 'medical', 'plan_index': 0, 'payer_note': note, 'percent': percent}
    options = [term('copay', 'copay', '98', 0, network='IN_AND_OUT_OF_NETWORK', note='BENEFITCLASS-SPECIALIST'),
        term('coins', 'coinsurance', '98', percent='20.0', note='BENEFITCLASS-SPECIALIST'),
        term('ded', 'deductible', '30', 160000, level='FAMILY', period='REMAINING', note='DEDUCTIBLE APPLIES TO ALL BENEFITS UNLESS OTHERWISE INDICATED.'),
        term('oop', 'out_of_pocket', '30', 200000, period='REMAINING')]
    benefits = {'active': True, 'identity': identity, 'service_date_matches': True,
        'network_status': 'in_network', 'network_source': 'clinic_group_agreement',
        'copay_cents': 0, 'copay_id': 'copay', 'coinsurance_percent': '20.0', 'coinsurance_id': 'coins',
        'deductible_applies': True, 'deductible_applicability_ids': ['ded'],
        'family_deductible_remaining_cents': 160000, 'family_deductible_id': 'ded',
        'oop_remaining_cents': 200000, 'oop_id': 'oop', 'reported_options': options}
    terms = {**benefits, 'deductible_remaining_cents': 160000, 'deductible_id': 'ded',
             'deductible_balance_scope': 'family_fallback', 'deductible_applicability': 'APPLIES'}
    code = {'id': 'office', 'code': '99213', 'units': 1}
    return {'payer': 'Blue Cross Blue Shield Tx', 'payment_mode': 'insurance',
        'appointment_id': 'synthetic-appointment', 'service_date': '2026-12-23',
        'checked_at': '2026-12-22T20:00:00Z', 'eligibility_request_state': 'complete',
        'stedi_payer': {'id': 'QDTRP'}, 'ecw_active_coverage_count': 1,
        'nmct_fixed_office_copay_advance_enabled': True,
        'plan_details': {'stedi': {'names': ['Synthetic HDHP'], 'verification_payer': {
            'payer_id': 'synthetic-home-plan', 'evidence_path': 'synthetic:verification'}}},
        'appointment_context': {'place_of_service': '11'},
        'network_evidence': {'product_network_source': 'signed_bluecard_agreement'},
        'identity': identity, 'benefits': benefits, 'codes': [code], 'selected_ids': ['office'],
        'service_selection_status': 'preview', 'service_plan': {'recommended_ids': ['office']},
        'collection_policy': {**ADVANCE_POLICY, 'allow_bluecard_office_refundable_deposit': True},
        'price_range': {'mode': 'services', 'complete': False, 'lines': [{**code,
            'allowed_cents': 9000, 'allowed_basis': 'bcbstx_rate_fallback', 'rate_source': 'library:synthetic',
            'rate_resolution': {'status': 'RESOLVED', 'provider_network_verified': True},
            'benefits': terms, 'issues': ['Confirm whether the positive family deductible balance applies to this service.']}]}}


def test_scoped_fee_family_office_deposit_is_numeric():
    r = booked()
    g = collection_guidance.build(r)
    assert g['amount_cents'] == 9000
    assert g['collection_rule']['mode'] == 'bluecard_family_office_refundable_deposit'
    assert encounter_summary.build({**r, 'collection_guidance': g})['collect_today_cents'] == 9000
    assert collection_guidance.build(r, {'payments': {'reference': 'receipt', 'amount_cents': 500}})['amount_cents'] == 8500


@pytest.mark.parametrize('mutation', [
    lambda r: r['benefits']['reported_options'][2].update(payer_note=''),
    lambda r: r['price_range']['lines'][0]['benefits'].update(deductible_applies=False),
    lambda r: r['network_evidence'].update(product_network_source='shared_product_word'),
    lambda r: r['collection_policy'].update(allow_bluecard_office_refundable_deposit=False),
    lambda r: r['benefits'].update(has_secondary=True),
    lambda r: r['price_range']['lines'][0].update(rate_source='unverified'),
])
def test_deposit_requires_explicit_evidence(mutation):
    r = booked()
    mutation(r)
    assert collection_guidance.build(r)['amount_cents'] is None


def test_summary_rechecks_scoped_family_deposit_math():
    result = booked()
    guidance = collection_guidance.build(result)
    guidance['bluecard_family_deposit']['coinsurance_cents'] = 1
    summary = encounter_summary.build({**result, 'collection_guidance': guidance})
    assert summary['collect_today_cents'] is None
    assert summary['integrity_error'] == 'collection_amount_mismatch'


def test_scoped_office_deposit_respects_remaining_family_out_of_pocket_cap():
    result = booked()
    result['benefits']['reported_options'].append({'id': 'family-oop', 'kind': 'out_of_pocket',
        'service_type_code': '30', 'coverage_level': 'FAMILY', 'network': 'IN_NETWORK',
        'time_period': 'REMAINING', 'plan_association': 'medical', 'plan_index': 0,
        'amount_cents': 2000})
    assert collection_guidance.build(result)['amount_cents'] == 2000
