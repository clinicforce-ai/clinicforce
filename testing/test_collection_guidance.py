from copy import deepcopy
import hashlib
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from app.insurance import amount_explanation, arrival_zero_default, collection_guidance, commercial, encounter_summary, evidence_resolution, identity, visit_estimate
from app.api.routers import commercial_estimator as api
from app.api.routers.commercial_flow.commercial_previsit_reuse import saved_benefits_for_review
from app.api.routers.commercial_flow.commercial_previsit_benefits import refresh_saved_expired_inactive_coverage
from app.api.routers.commercial_flow.commercial_previsit_benefits import refresh_saved_bluecard_office_benefits
from app.api.routers.commercial_flow.commercial_saved_cash import apply_unroutable_phcs_cash
from test_visit_estimate import DAY, payload as synthetic_271
from testing.synthetic_policy import ADVANCE_POLICY, COPAY_POLICY


def scenario(amount=3800):
    return {'collection_policy': ADVANCE_POLICY,
            'benefits': {'active': True, 'network_status': 'in_network',
                         'network_source': 'clinic_library_contract'},
            'identity': {'status': 'warning', 'binding': 'synthetic-current-binding', 'match_version': 2},
            'price_range': {'complete': True, 'mode': 'services', 'patient_min_cents': amount, 'patient_max_cents': amount,
                'lines': [{'id': 'office', 'code': '99203', 'units': 1,
                    'calculation': {'patient_cents': amount}, 'benefits': {'active': True,
                    'requirements': {kind: {'required': 'unknown', 'cleared': False} for kind in ('referral', 'authorization')}}}]}}


def matched_bluecard_individual_office():
    result = scenario()
    result.update(payment_mode='insurance', payer='Blue Cross Blue Shield Tx',
        service_date='2026-12-15', checked_at='2026-12-15T14:05:59Z',
        stedi_payer={'id': 'QDTRP'}, ecw_active_coverage_count=1,
        nmct_bcbstx_refundable_advance_enabled=True,
        plan_details={'stedi': {'names': ['EXCELLUS BLUE PPO SIGNATURE DEDUCTIBLE 3'],
                                'verification_payer': {'evidence_path': 'synthetic:home-plan'}}},
        network_evidence={'decision': 'confirmed_participating'},
        appointment_context={'place_of_service': '11'},
        selected_ids=['office'],
        codes=[{'id': 'office', 'code': '99203', 'units': 1, 'modifiers': []}],
        card_check={'status': 'conflict', 'conflicts': ['member_id']},
        temporary_rate_reference={'complete': True, 'source': 'NMCT Clinical Library Blue Cross fee schedule',
            'lines': [{'id': 'office', 'code': '99203', 'units': 1, 'modifiers': [],
                       'unit_reference_cents': 10117, 'source_reference': 'library:synthetic-fee'}]})
    result['identity']['status'] = 'matched'
    result['collection_policy'] = {**ADVANCE_POLICY, 'allow_bluecard_office_refundable_deposit': True}
    result['benefits'].update(service_date_matches=True, has_secondary=False,
        deductible_remaining_cents=289252, oop_remaining_cents=619252,
        reported_options=[
            {'id': 'ded', 'kind': 'deductible', 'service_type_code': '30',
             'coverage_level': 'INDIVIDUAL', 'network': 'IN_NETWORK',
             'plan_association': 'medical', 'plan_index': 0,
             'time_period': 'REMAINING', 'amount_cents': 289252},
            {'id': 'oop', 'kind': 'out_of_pocket', 'service_type_code': '30',
             'coverage_level': 'INDIVIDUAL', 'network': 'IN_NETWORK',
             'plan_association': 'medical', 'plan_index': 0,
             'time_period': 'REMAINING', 'amount_cents': 619252},
            {'id': 'office-coin', 'kind': 'coinsurance', 'service_type_code': '98',
             'coverage_level': 'INDIVIDUAL', 'network': 'IN_NETWORK',
             'plan_association': 'medical', 'plan_index': 0,
             'percent': '20.0', 'payer_note': 'OFFICE VISITS'}])
    result['price_range'].update(complete=False, patient_min_cents=None, patient_max_cents=None)
    line = result['price_range']['lines'][0]
    line.update(calculation=None, allowed_cents=None, modifiers=[],
                rate_resolution={'status': 'RATE_UNAVAILABLE'})
    line['benefits'].update(network_status='in_network', service_date_matches=True,
        deductible_applies=True, deductible_remaining_cents=289252,
        oop_remaining_cents=619252, coinsurance_percent='20.0',
        coinsurance_id='office-coin', copay_cents=None)
    return result


def test_independently_matched_bluecard_office_uses_refundable_deposit_despite_card_ocr_conflict():
    result = matched_bluecard_individual_office()
    result['benefits']['service_date_matches'] = None
    result['benefits']['coverage_evidence'] = {'status': 'ACTIVE', 'start': '2026-04-01'}
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 10117
    assert guidance['collection_rule']['mode'] == 'bluecard_individual_office_refundable_deposit'
    assert guidance['clinic_fee_reference_cents'] == 10117
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 10117
    assert collection_guidance.build(result, {'payments': {'reference': 'synthetic-receipt',
        'amount_cents': 2000}})['amount_cents'] == 8117
    without_card = deepcopy(result)
    without_card['card_check'] = {'status': 'not_found'}
    assert collection_guidance.build(without_card)['amount_cents'] == 10117
    repriced = deepcopy(result)
    repriced['temporary_rate_reference'] = {}
    repriced['price_range']['lines'][0].update(
        allowed_cents=10117, allowed_basis='bcbstx_rate_fallback',
        rate_source='library:synthetic-fee', rate_resolution={'status': 'RESOLVED'})
    assert collection_guidance.build(repriced)['amount_cents'] == 10117


def test_saved_bluecard_office_reparses_only_checksum_verified_patient_bound_271():
    result = matched_bluecard_individual_office()
    result['benefits']['active'] = None
    result['codes'][0]['modifiers'] = []
    raw = b'{"plans": []}'
    case = {'previsit': {'request_state': 'complete'},
            'previsit_raw_object_key': 'synthetic-protected-response',
            'previsit_raw_sha256': hashlib.sha256(raw).hexdigest(),
            'previsit_context': {'inputs': {'service_date': '2026-12-15'},
                                 'source': {'active_coverages': 1}}}
    fresh = {**result['benefits'], 'active': True, 'service_date_matches': None,
             'coverage_evidence': {'status': 'ACTIVE', 'start': '2026-04-01'},
             'identity': result['identity']}
    with patch.object(api.object_store, 'get_object_bytes', return_value=raw), \
         patch('app.api.routers.commercial_flow.commercial_previsit_benefits.case_benefits',
               return_value=fresh):
        assert refresh_saved_bluecard_office_benefits(result, case) is True
    assert result['benefits']['active'] is True
    tampered = matched_bluecard_individual_office()
    tampered['benefits']['active'] = None
    with patch.object(api.object_store, 'get_object_bytes', return_value=b'changed'):
        assert refresh_saved_bluecard_office_benefits(tampered, case) is False
    assert tampered['benefits']['active'] is None


@pytest.mark.parametrize('change', [
    lambda r: r.update(ecw_active_coverage_count=2),
    lambda r: r['identity'].update(status='review'),
    lambda r: r['benefits'].update(active=False),
    lambda r: r['benefits'].update(service_date_matches=False),
    lambda r: r['benefits'].update(has_secondary=True),
    lambda r: r['benefits'].update(network_status='unknown'),
    lambda r: r['benefits'].update(oop_remaining_cents=1000),
    lambda r: r['card_check'].update(conflicts=['member_id', 'group_number']),
    lambda r: r['collection_policy'].update(allow_bluecard_office_refundable_deposit=False),
    lambda r: r.update(checked_at='2026-12-14T14:05:59Z'),
    lambda r: r['temporary_rate_reference']['lines'][0].update(code='99204'),
    lambda r: (r.update(temporary_rate_reference={}),
               r['price_range']['lines'][0].update(allowed_cents=10117,
                   allowed_basis='bcbstx_rate_fallback', rate_source='unverified',
                   rate_resolution={'status': 'RESOLVED'})),
    lambda r: r['price_range']['lines'][0]['benefits'].update(deductible_applies=False),
    lambda r: r['price_range']['lines'][0]['benefits']['requirements']['authorization'].update(status='denied'),
    lambda r: r['benefits']['reported_options'].append({
        'kind': 'copay', 'service_type_code': '98', 'network': 'IN_NETWORK',
        'plan_association': 'medical', 'plan_index': 0, 'amount_cents': 3000,
        'payer_note': 'OFFICE VISITS'}),
])
def test_bluecard_individual_deposit_requires_matching_policy_benefits_and_rate(change):
    result = matched_bluecard_individual_office()
    change(result)
    assert (collection_guidance.build(result).get('collection_rule') or {}).get('mode') != 'bluecard_individual_office_refundable_deposit'


def family_zero_office_result():
    result = scenario(0)
    result.update(payment_mode='insurance', payer='Example Commercial', service_date='2026-12-02',
        appointment_context={'place_of_service': '11'}, service_selection_status='approved',
        codes=[{'id': 'office', 'code': '99203', 'units': 1}])
    result['benefits'].update(service_date_matches=True, identity=result['identity'])
    result['price_range'].update(complete=False, patient_min_cents=None, patient_max_cents=None)
    line = result['price_range']['lines'][0]
    line.update(allowed_cents=10036, allowed_basis='clinic_contract',
        rate_resolution={'status': 'RESOLVED'}, calculation=None,
        issues=['Confirm whether authorization applies to this service and, if required, that it is approved.',
                "Confirm the plan's referral requirement and, if required, that a referral is on file.",
                "Review the payer's benefit limits before estimating patient cost."])
    line['benefits'].update(network_status='in_network', identity=result['identity'],
        deductible_balance_scope='family_fallback', deductible_remaining_cents=0,
        deductible_id='family-deductible', oop_balance_scope='family_fallback',
        oop_remaining_cents=180550, oop_id='family-oop',
        copay_cents=0, copay_id='office-copay',
        coinsurance_percent='0', coinsurance_id='office-coinsurance')
    return result


def test_family_zero_cost_share_sets_check_in_zero_without_claiming_final_share():
    result = family_zero_office_result()
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 0
    assert guidance['basis'] == 'claim_after_service'
    assert guidance['collection_rule']['mode'] == 'family_balance_zero_cost_share_deferral'
    assert guidance['requirements']['authorization'] == 'No requirement reported'
    summary = encounter_summary.build({**result, 'collection_guidance': guidance})
    assert summary['collect_today_cents'] == 0
    assert summary['complete'] is False
    assert summary['estimated_total_patient_min_cents'] is None

    proposed = family_zero_office_result()
    proposed['service_selection_status'] = 'preview'
    proposed['service_plan'] = {'recommended_ids': ['office']}
    proposed['price_range']['lines'][0]['allowed_basis'] = 'payer_fee_schedule'
    proposed['price_range']['lines'][0]['issues'] = [
        "Review the payer's benefit limits before estimating patient cost."]
    assert collection_guidance.build(proposed)['amount_cents'] == 0


@pytest.mark.parametrize('change', ['copay', 'coinsurance', 'family_deductible', 'family_source',
    'rate', 'other_issue', 'inactive', 'identity', 'network', 'secondary',
    'denied_authorization', 'unmatched_preview'])
def test_family_zero_deferral_requires_sourced_zero_terms_and_safe_coverage(change):
    result = family_zero_office_result()
    line = result['price_range']['lines'][0]
    terms = line['benefits']
    if change == 'copay': terms['copay_cents'] = 2500
    elif change == 'coinsurance': terms['coinsurance_percent'] = '20'
    elif change == 'family_deductible': terms['deductible_remaining_cents'] = 5000
    elif change == 'family_source': terms['deductible_id'] = None
    elif change == 'rate': line['rate_resolution']['status'] = 'RATE_UNAVAILABLE'
    elif change == 'other_issue': line['issues'].append('The service is not covered.')
    elif change == 'inactive': result['benefits']['active'] = False
    elif change == 'identity': result['identity']['binding'] = None
    elif change == 'network': result['benefits']['network_status'] = 'out_of_network'
    elif change == 'secondary': result['benefits']['has_secondary'] = True
    elif change == 'denied_authorization': terms['requirements']['authorization']['status'] = 'denied'
    elif change == 'unmatched_preview': result['service_selection_status'] = 'preview'
    guidance = collection_guidance.build(result)
    assert (guidance.get('collection_rule') or {}).get('mode') != 'family_balance_zero_cost_share_deferral'


def test_positive_family_balance_proxy_is_estimated_but_not_collected_as_member_cap():
    result = scenario(2500)
    result.update(payment_mode='insurance', payer='UnitedHealthcare', service_date='2026-12-02',
        appointment_context={'place_of_service': '11'}, service_selection_status='approved',
        codes=[{'id': 'office', 'code': '99203', 'units': 1}], selected_ids=['office'])
    result['benefits'].update(service_date_matches=True, identity=result['identity'])
    line = result['price_range']['lines'][0]
    line.update(allowed_cents=10000, allowed_basis='clinic_contract',
        rate_resolution={'status': 'RESOLVED'})
    line['benefits'].update(network_status='in_network', identity=result['identity'],
        deductible_balance_scope='family_fallback', oop_balance_scope='family_fallback',
        deductible_remaining_cents=0, oop_remaining_cents=20000,
        copay_cents=0, coinsurance_percent='25',
        requirements={kind: {'required': 'not_required', 'cleared': True}
                      for kind in ('referral', 'authorization')})
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] is None
    assert guidance['basis'] == 'missing_collection_inputs'
    assert 'member-specific remaining limit' in guidance['reason']


def test_aetna_emg_without_service_terms_collects_zero_at_check_in():
    result = scenario()
    result.update(payment_mode='insurance', payer='Aetna', service_date='2026-12-01',
                  appointment_context={'place_of_service': '11'},
                  nmct_fixed_office_copay_advance_enabled=True,
                  ecw_coverage_active=True, eligibility_error='multiple_cards',
                  card_check={'status': 'multiple_cards'},
                  codes=[{'id': 'ncs', 'code': '95908', 'units': 1},
                         {'id': 'needle', 'code': '95885', 'units': 1}])
    result['benefits'] = {'active': None}
    result['price_range'] = {'mode': 'services', 'complete': False,
                             'lines': [{'id': 'ncs', 'code': '95908', 'units': 1,
                                        'calculation': None, 'benefits': {}},
                                       {'id': 'needle', 'code': '95885', 'units': 1,
                                        'calculation': None, 'benefits': {}}]}
    guidance = arrival_zero_default.apply(result, collection_guidance.build(result))
    assert guidance['amount_cents'] == 0
    assert guidance['basis'] == 'claim_after_service'
    assert guidance['collection_rule']['mode'] == 'clinic_zero_arrival_default'
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 0
    assert 'administrator' not in amount_explanation.build(result, guidance)['sentence'].lower()
    assert 'final patient share' in guidance['reason'].lower()

    returned = deepcopy(result)
    returned['eligibility_error'] = None
    returned['card_check']['status'] = 'matched'
    returned['identity']['status'] = 'matched'
    returned['benefits'].update(active=True, service_date_matches=False,
                                returned_service_dates={'start': '2026-11-30'},
                                identity=returned['identity'])
    for line in returned['price_range']['lines']:
        line['benefits'] = {'active': True, 'service_date_matches': False}
    returned_guidance = arrival_zero_default.apply(returned, collection_guidance.build(returned))
    assert returned_guidance['amount_cents'] == 0
    assert encounter_summary.build({**returned, 'collection_guidance': returned_guidance})['collect_today_cents'] == 0

    for change in (
        lambda row: row.update(payment_mode='cash'),
        lambda row: row.update(ecw_coverage_active=False),
        lambda row: row.update(nmct_fixed_office_copay_advance_enabled=False),
        lambda row: row['benefits'].update(active=False),
        lambda row: row['benefits'].update(coverage_evidence={'status': 'EXPIRED'}),
        lambda row: row['benefits'].update(has_secondary=True),
        lambda row: row['card_check'].update(status='conflict'),
        lambda row: row['codes'][1].update(code='99213'),
    ):
        blocked = deepcopy(result)
        change(blocked)
        assert arrival_zero_default.apply(blocked, collection_guidance.build(blocked)).get('collection_rule', {}).get('mode') != 'clinic_zero_arrival_default'


def test_aetna_home_video_clinic_assumption_collects_capped_coinsurance():
    person = {'status': 'matched', 'binding': 'synthetic-person', 'match_version': 2}
    rows = [
        {'id': 'tele-coinsurance', 'kind': 'coinsurance', 'service_type_code': '98',
         'percent': '20.0', 'coverage_level': 'INDIVIDUAL', 'network': 'IN_AND_OUT_OF_NETWORK',
         'places_of_service': ['02'], 'payer_note': 'Specialist visit by telemedicine'},
        {'id': 'tele-copay', 'kind': 'copay', 'service_type_code': '98', 'amount_cents': 0,
         'coverage_level': 'INDIVIDUAL', 'network': 'IN_AND_OUT_OF_NETWORK',
         'places_of_service': ['02'], 'payer_note': 'Specialist visit by telemedicine'},
        {'id': 'deductible', 'kind': 'deductible', 'service_type_code': '30',
         'amount_cents': 0, 'coverage_level': 'INDIVIDUAL',
         'network': 'IN_AND_OUT_OF_NETWORK', 'time_period': 'REMAINING',
         'plan_association': 'medical'},
        {'id': 'oop', 'kind': 'out_of_pocket', 'service_type_code': '30',
         'amount_cents': 761, 'coverage_level': 'INDIVIDUAL',
         'network': 'IN_AND_OUT_OF_NETWORK', 'time_period': 'REMAINING',
         'plan_association': 'medical'},
    ]
    benefits = {'active': True, 'identity': person, 'service_date_matches': False,
                'returned_service_dates': {'start': '2026-11-29'},
                'plan_details': {'names': ['Synthetic Low Deductible']},
                'network_status': 'unknown', 'deductible_remaining_cents': 0,
                'deductible_id': 'deductible', 'oop_id': 'oop',
                'oop_remaining_cents': 761, 'reported_options': rows}
    line = {'id': 'office', 'code': '99213', 'units': 1, 'modifiers': [],
            'allowed_cents': 7553, 'allowed_basis': 'aetna_fee_schedule',
            'benefits': {'active': True, 'identity': person, 'service_date_matches': False}}
    result = {'payer': 'Aetna', 'checked_at': '2026-11-29T22:11:35Z',
              'service_date': '2026-11-30', 'payment_mode': 'insurance',
              'nmct_fixed_office_copay_advance_enabled': True,
              'telehealth': {'place_of_service': '10', 'modality': 'audio_video'},
              'appointment_context': {'place_of_service': '10'},
              'plan_details': {'stedi': {'names': ['Synthetic Low Deductible']}},
              'identity': person, 'benefits': benefits,
              'codes': [{'id': 'office', 'code': '99213', 'units': 1, 'modifiers': []}],
              'price_range': {'mode': 'services', 'complete': False, 'lines': [line]}}
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 761
    assert guidance['basis'] == 'aetna_clinic_assumed_televisit'
    assert 'assum' in guidance['reason'].lower()
    assert '..' not in amount_explanation.build(result, guidance)['sentence']
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 761
    paid_review = {'payments': {'reference': 'synthetic-receipt', 'amount_cents': 200}}
    paid_guidance = collection_guidance.build(result, paid_review)
    assert paid_guidance['amount_cents'] == 561
    assert encounter_summary.build({**result, 'collection_guidance': paid_guidance}, paid_review)['collect_today_cents'] == 561
    corrupt = {**guidance, 'amount_cents': 762}
    corrupt_summary = encounter_summary.build({**result, 'collection_guidance': corrupt})
    assert corrupt_summary['collect_today_cents'] is None
    assert corrupt_summary['integrity_error'] == 'collection_amount_mismatch'

    for change in (
        lambda value: value['benefits'].update(active=False),
        lambda value: value['benefits'].update(has_secondary=True),
        lambda value: value['benefits'].update(oop_remaining_cents=None),
        lambda value: value['benefits'].update(source_errors=[{'kind': 'invalid_source'}]),
        lambda value: value['benefits'].update(network_status='out_of_network'),
        lambda value: value['benefits'].update(coverage_status_conflict=True),
        lambda value: value['price_range']['lines'][0].update(allowed_basis='unrelated_fee'),
    ):
        blocked = deepcopy(result)
        change(blocked)
        assert collection_guidance.build(blocked)['amount_cents'] is None


@pytest.mark.parametrize('gap', ['prior_date', 'identity', 'unpriced', 'no_payer_benefits', 'no_ecw_policy'])
def test_unresolved_insured_visit_has_pending_collection_without_zero_patient_share(gap):
    result = scenario()
    result.update(payment_mode='insurance', payer='Aetna', service_date='2026-11-23',
                  appointment_context={'place_of_service': '11'},
                  nmct_fixed_office_copay_advance_enabled=True)
    result['benefits'].update(service_date_matches=True, identity=result['identity'])
    if gap == 'prior_date':
        result['benefits']['service_date_matches'] = False
    elif gap == 'identity':
        result['identity'] = {'status': 'review', 'binding': None,
                              'differences': [{'field': 'member_id'}]}
    elif gap == 'unpriced':
        result['price_range'].update(complete=False, patient_min_cents=None,
                                     patient_max_cents=None)
        result['price_range']['lines'][0]['calculation'] = None
        result['price_range']['lines'][0]['rate_resolution'] = {'status': 'RATE_UNAVAILABLE'}
    elif gap == 'no_payer_benefits':
        result['benefits'] = {}
    elif gap == 'no_ecw_policy':
        result['benefits'] = {}
        result['identity'] = {}
        result['coverage_records'] = []
    guidance = arrival_zero_default.apply(result, collection_guidance.build(result))
    assert guidance['amount_cents'] is None
    assert guidance['status'] == 'action_required'
    if gap == 'unpriced':
        assert 'No applicable clinic rate is linked for CPT 99203' in guidance['reason']
    if gap == 'identity':
        assert guidance['basis'] == 'identity_recheck_required'
    else:
        assert guidance['basis'] == 'missing_collection_inputs'
    assert 'collection_rule' not in guidance
    summary = encounter_summary.build({**result, 'collection_guidance': guidance})
    assert summary['collect_today_cents'] is None
    assert summary['complete'] is False
    assert summary['estimated_total_patient_min_cents'] is None
    assert 'Collect $0' not in amount_explanation.build(result, guidance)['sentence']


def test_expired_inactive_policy_has_zero_check_in_hold_without_zero_patient_share():
    result = scenario()
    result.update(payment_mode='insurance', service_date='2026-11-30', checked_at='2026-11-29T15:00:00Z')
    result['identity'].update(status='matched')
    result['benefits'].update(active=False, identity=result['identity'],
        coverage_evidence={'status': 'INACTIVE', 'reported_status': 'INACTIVE',
                           'start': '2026-11-30', 'end': '2026-10-31'})
    result['price_range'].update(cash_complete=True, cash_min_cents=15000,
                                 cash_max_cents=15000)
    result['recovery'] = {'state': 'complete', 'outcome': 'review_needed', 'exhausted': True,
                          'active_policy_count': 0, 'raw_candidate_count': 1}
    guidance = arrival_zero_default.apply(result, collection_guidance.build(result), {'payment_mode': 'insurance'})
    assert guidance['amount_cents'] is None
    assert guidance['check_in_collection_cents'] == 0
    assert guidance['check_in_decision'] == 'inactive_policy_self_pay_recommended'
    assert guidance['self_pay_recommendation']['amount_cents'] == 15000
    assert '2026-10-31' in guidance['reason']
    assert amount_explanation.build(result, guidance)['reason_code'] == 'inactive_policy_self_pay_recommended'
    summary = encounter_summary.build({**result, 'collection_guidance': guidance})
    assert summary['collect_today_cents'] is None
    assert summary['estimated_total_patient_min_cents'] is None

    automatic = deepcopy(result)
    cash = arrival_zero_default.apply(automatic, collection_guidance.build(automatic))
    assert automatic['payment_mode'] == 'cash'
    assert cash['basis'] == 'practice_cash_price'
    assert cash['amount_cents'] == 15000
    assert encounter_summary.build({**automatic, 'collection_guidance': cash})['collect_today_cents'] == 15000

    no_charge = deepcopy(result)
    no_charge['price_range'].update(cash_min_cents=0, cash_max_cents=0)
    zero_cash = arrival_zero_default.apply(no_charge, collection_guidance.build(no_charge))
    assert no_charge['payment_mode'] == 'cash'
    assert zero_cash['amount_cents'] == 0

    unrouted = deepcopy(result)
    unrouted['benefits']['active'] = None
    unrouted['recovery'] = {'state': 'complete', 'outcome': 'review_needed', 'active_policy_count': 0}
    unresolved = arrival_zero_default.apply(unrouted, collection_guidance.build(unrouted))
    assert unrouted['payment_mode'] == 'insurance'
    assert unresolved['amount_cents'] is None

    pending_recovery = deepcopy(result)
    pending_recovery['recovery']['state'] = 'pending'
    arrival_zero_default.apply(pending_recovery, collection_guidance.build(pending_recovery))
    assert pending_recovery['payment_mode'] == 'insurance'

    no_discovery = deepcopy(result)
    no_discovery['recovery'].pop('raw_candidate_count')
    arrival_zero_default.apply(no_discovery, collection_guidance.build(no_discovery))
    assert no_discovery['payment_mode'] == 'insurance'

    overlapping = deepcopy(result)
    overlapping['coverage_records'] = [{'status': 'active'}, {'status': 'active'}]
    arrival_zero_default.apply(overlapping, collection_guidance.build(overlapping))
    assert overlapping['payment_mode'] == 'insurance'

    alternate = deepcopy(result)
    alternate['recovery'] = {'active_policy_count': 1}
    assert 'check_in_decision' not in arrival_zero_default.apply(alternate, collection_guidance.build(alternate))
    unbound = deepcopy(result)
    unbound['identity']['status'] = 'review'
    assert 'check_in_decision' not in arrival_zero_default.apply(unbound, collection_guidance.build(unbound))
    unpriced = deepcopy(result)
    unpriced['price_range']['cash_complete'] = False
    hold = arrival_zero_default.apply(unpriced, collection_guidance.build(unpriced))
    assert hold['check_in_decision'] == 'inactive_policy_hold'
    assert 'self_pay_recommendation' not in hold


def test_unroutable_phcs_office_uses_clinic_cash_amount_after_exhausted_discovery():
    result = scenario()
    result.update(payment_mode='insurance', payer='phcs', checked_at=None,
                  appointment_context={'place_of_service': '11'},
                  eligibility_request_state='rejected',
                  eligibility_failure={'kind': 'payer_routing_unresolved'},
                  recovery={'state': 'complete', 'outcome': 'review_needed', 'exhausted': True,
                            'active_policy_count': 0, 'raw_candidate_count': 1,
                            'candidates': [{'active_medical': False}]},
                  coverage_records=[{'status': 'active'}])
    result['benefits'] = {'active': None}
    result['price_range'].update(complete=False, cash_complete=True,
                                 cash_min_cents=25000, cash_max_cents=25000,
                                 patient_min_cents=None, patient_max_cents=None)
    assert apply_unroutable_phcs_cash(result, None)
    assert result['payment_mode'] == 'cash'
    assert result['cash_fallback']['kind'] == 'phcs_routing_unresolved'
    guidance = collection_guidance.build(result)
    assert guidance['basis'] == 'practice_cash_price'
    assert guidance['amount_cents'] == 25000
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 25000
    paid = {'payments': {'reference': 'synthetic-receipt', 'amount_cents': 30000}}
    assert collection_guidance.build(result, paid)['amount_cents'] == 0

    for change, review in (
        (lambda row: row['recovery'].update(exhausted=False), None),
        (lambda row: row['recovery'].update(active_policy_count=1), None),
        (lambda row: row['benefits'].update(active=True), None),
        (lambda row: row['coverage_records'].append({'status': 'active'}), None),
        (lambda row: row['price_range'].update(cash_complete=False), None),
        (lambda row: row['price_range']['lines'].append({'code': '95886', 'units': 1}), None),
        (lambda row: row.update(payer='Aetna'), None),
        (lambda row: None, {'payment_mode': 'insurance'}),
    ):
        blocked = deepcopy(result)
        blocked['payment_mode'] = 'insurance'
        blocked.pop('cash_fallback', None)
        change(blocked)
        assert not apply_unroutable_phcs_cash(blocked, review)
        assert blocked['payment_mode'] == 'insurance'


def test_saved_expired_policy_reprojects_verified_raw_before_recommending_cash():
    result = scenario()
    result.update(payment_mode='insurance', service_date='2026-11-30', checked_at='2026-11-29T15:00:00Z')
    result['price_range'].update(cash_complete=True, cash_min_cents=15000, cash_max_cents=15000)
    result['benefits'].update(active=None, coverage_status_conflict=True,
        coverage_evidence={'status': 'CONFLICT', 'reported_status': 'INACTIVE', 'end': '2026-10-31'})
    fresh = deepcopy(result['benefits'])
    fresh.update(active=False, coverage_status_conflict=False,
        coverage_evidence={'status': 'INACTIVE', 'reported_status': 'INACTIVE', 'end': '2026-10-31'},
        identity={**result['identity'], 'status': 'matched'})
    result['recovery'] = {'state': 'complete', 'outcome': 'review_needed', 'exhausted': True,
                          'active_policy_count': 0, 'raw_candidate_count': 1}
    raw = b'{"synthetic":true}'
    case = {'previsit': {'request_state': 'complete'},
            'previsit_raw_object_key': 'synthetic/saved-271',
            'previsit_raw_sha256': hashlib.sha256(raw).hexdigest(),
            'previsit_context': {'inputs': {'service_date': '2026-11-30'}, 'source': {}}}
    with patch('app.api.routers.commercial_estimator.object_store.get_object_bytes', return_value=raw), \
         patch('app.api.routers.commercial_flow.commercial_previsit_benefits.case_benefits', return_value=fresh):
        refresh_saved_expired_inactive_coverage(result, case)
    guidance = arrival_zero_default.apply(result, collection_guidance.build(result), {'payment_mode': 'insurance'})
    assert result['benefits']['active'] is False
    assert guidance['self_pay_recommendation']['amount_cents'] == 15000
    assert guidance['amount_cents'] is None

    tampered = deepcopy(result)
    tampered['benefits'].update(active=None, coverage_status_conflict=True,
        coverage_evidence={'status': 'CONFLICT', 'reported_status': 'INACTIVE', 'end': '2026-10-31'})
    with patch('app.api.routers.commercial_estimator.object_store.get_object_bytes', return_value=b'changed'):
        refresh_saved_expired_inactive_coverage(tampered, case)
    assert tampered['benefits']['active'] is None


def test_payer_name_recheck_without_supported_advance_stays_pending():
    result = scenario()
    result.update(payment_mode='insurance', nmct_fixed_office_copay_advance_enabled=True)
    result['identity'] = {'status': 'reconciled', 'match_version': 2,
        'binding': 'synthetic-binding', 'reconciliation_rule': 'payer_name_recheck',
        'differences': [{'field': 'first_name'}]}
    guidance = arrival_zero_default.apply(result, {'amount_cents': None,
        'status': 'action_required', 'basis': 'missing_collection_inputs',
        'reason': 'A separate visit requirement remains open.'})
    assert guidance['amount_cents'] is None
    assert guidance['basis'] == 'collection_review_required'
    assert 'payer-name recheck matched' in guidance['reason']


def test_nmct_can_collect_sourced_stedi_office_copay_with_a_date_or_roster_mismatch():
    result = scenario()
    result.update(payment_mode='insurance', payer='Aetna', service_date='2026-11-23',
                  appointment_context={'place_of_service': '11'},
                  nmct_fixed_office_copay_advance_enabled=True,
                  service_selection_status='approved',
                  codes=[{'id': 'office', 'code': '99203', 'units': 1}], selected_ids=['office'])
    result['benefits'].update(service_date_matches=False, identity=result['identity'],
        network_source='clinic_product_roster', returned_service_dates={'start': '2026-11-21'},
        coverage_evidence={'status': 'ACTIVE', 'start': '2026-01-01'})
    result['price_range'].update(complete=False, patient_min_cents=None, patient_max_cents=None)
    line = result['price_range']['lines'][0]
    line.update(allowed_cents=9000, allowed_basis='clinic_contract', rate_resolution={'status': 'RESOLVED'})
    row = {'id': 'office-copay', 'kind': 'copay', 'service_type_code': '98',
           'network': 'IN_NETWORK', 'coverage_level': 'INDIVIDUAL', 'time_period': 'VISIT',
           'amount_cents': 3000, 'places_of_service': ['11'], 'payer_note': 'Office specialist visit'}
    line['benefits'].update(copay_cents=3000, copay_id='office-copay', copay_period='VISIT',
        coinsurance_percent='0', deductible_remaining_cents=0, oop_remaining_cents=50000,
        network_status='in_network', reported_options=[row])
    result['benefits']['reported_options'] = [row]
    review = {'payments': {'reference': 'synthetic-receipt', 'amount_cents': 500}}
    guidance = arrival_zero_default.apply(result, collection_guidance.build(result, review), review)
    assert guidance['amount_cents'] == 3000
    assert guidance['basis'] == 'office_copay'
    assert guidance['collection_rule']['mode'] == 'nmct_stedi_provisional_office_copay'
    assert guidance['payer_response_date'] == '2026-11-21'
    assert result['benefits']['service_date_matches'] is False
    summary = encounter_summary.build({**result, 'collection_guidance': guidance}, review)
    assert summary['collect_today_cents'] == 3000
    assert summary['complete'] is False

    aetna = deepcopy(result)
    aetna['identity'].update(status='matched', payer_self_subscriber=True)
    aetna.update(service_selection_status='preview', service_plan={'recommended_ids': ['office']})
    aetna['codes'][0]['code'] = '99213'
    office = aetna['price_range']['lines'][0]
    office.update(code='99213', allowed_cents=7553, allowed_basis='aetna_fee_schedule')
    terms = office['benefits']
    terms.update(copay_cents=7500, oop_remaining_cents=55375, copay_period='',
                 service_date_matches=False, review_reasons=[
                     'Payer evidence covers a different service date.',
                     'Confirm whether authorization applies to this service and, if required, that it is approved.',
                     "Confirm the plan's referral requirement and, if required, that a referral is on file."])
    employee = terms['reported_options'][0]
    employee.update(coverage_level='EMPLOYEE_ONLY', amount_cents=7500, time_period='',
                    payer_note='GYN Visit,COPAY INCLUDED IN OOP Specialist Visit or Evaluation,COPAY INCLUDED IN OOP')
    for payment, expected in [(None, 7500), (review, 7500)]:
        decision = arrival_zero_default.apply(aetna, collection_guidance.build(aetna, payment), payment)
        assert decision['amount_cents'] == expected
        assert encounter_summary.build({**aetna, 'collection_guidance': decision}, payment)['collect_today_cents'] == expected
    from app.insurance.collection import stedi_office_copay
    for copay, limit, expected in [(4000, 10000, 4000), (6000, 2500, 6000), (9000, 10000, 9000)]:
        employee['amount_cents'] = terms['copay_cents'] = copay
        terms['oop_remaining_cents'] = limit
        assert stedi_office_copay.eligible(aetna, review)[0] == expected
    aetna['identity']['payer_self_subscriber'] = False
    assert stedi_office_copay.eligible(aetna) is None
    aetna['identity']['payer_self_subscriber'] = True
    employee['places_of_service'] = []
    assert stedi_office_copay.eligible(aetna) is None
    employee['places_of_service'] = ['11']
    terms['requirements']['authorization']['status'] = 'denied'
    assert stedi_office_copay.eligible(aetna) is None

    for period in ('', 'SERVICE'):
        visit_copay = deepcopy(result)
        visit_copay['price_range']['lines'][0]['benefits']['copay_period'] = period
        visit_copay['price_range']['lines'][0]['benefits']['reported_options'][0]['time_period'] = period
        visit_copay['benefits']['reported_options'][0]['time_period'] = period
        visit_guidance = arrival_zero_default.apply(
            visit_copay, collection_guidance.build(visit_copay, review), review)
        assert visit_guidance['amount_cents'] == 3000
        assert visit_guidance['collection_rule']['mode'] == 'nmct_stedi_provisional_office_copay'

    no_roster = deepcopy(result)
    no_roster['benefits'].update(network_status='unknown', network_source=None)
    no_roster_guidance = arrival_zero_default.apply(no_roster, collection_guidance.build(no_roster, review), review)
    assert no_roster_guidance['amount_cents'] == 3000
    assert encounter_summary.build({**no_roster, 'collection_guidance': no_roster_guidance}, review)['collect_today_cents'] == 3000
    same_day = deepcopy(no_roster)
    same_day['benefits']['service_date_matches'] = True
    same_day['benefits']['returned_service_dates']['start'] = '2026-11-23'
    same_day_guidance = arrival_zero_default.apply(same_day, collection_guidance.build(same_day, review), review)
    assert same_day_guidance['amount_cents'] == 3000
    assert encounter_summary.build({**same_day, 'collection_guidance': same_day_guidance}, review)['collect_today_cents'] == 3000

    for change in ('identity', 'terminated', 'qmb', 'medicare', 'other_care', 'out_of_network'):
        unsafe = deepcopy(result)
        if change == 'identity':
            unsafe['identity'] = {'status': 'review', 'match_version': 2}
            unsafe['benefits']['identity'] = unsafe['identity']
        elif change == 'terminated':
            unsafe['benefits']['coverage_evidence']['end'] = '2026-11-22'
        elif change == 'qmb':
            unsafe['benefits']['qmb_status'] = 'protected'
        elif change == 'medicare':
            unsafe['plan_details'] = {'stedi': {'names': ['BP Medicare PPO ESA']}}
        elif change == 'out_of_network':
            unsafe['benefits'].update(network_status='out_of_network', network_source='payer_participation_message')
        else:
            unsafe['price_range']['lines'].append({'id': 'other', 'code': '70552', 'units': 1})
        blocked = arrival_zero_default.apply(unsafe, collection_guidance.build(unsafe, review), review)
        assert blocked['amount_cents'] is None, change
        assert (blocked.get('collection_rule') or {}).get('mode') != 'nmct_stedi_provisional_office_copay', change


def test_saved_employee_copay_requires_verified_subscriber_binding():
    from app.api.routers.commercial_flow.commercial_previsit_saved_identity import restore_aetna_subscriber_scope

    case = {'previsit_raw_object_key': 'saved', 'previsit_raw_sha256': 'digest',
            'previsit_context': {'inputs': {}, 'source': {'coverage_id': 'policy'}}}
    payload = {'subscriber': {'firstName': 'Sam', 'lastName': 'Example', 'memberId': 'ABC123'}}
    terms = {'copay_id': 'specialist', 'reported_options': [
        {'id': 'specialist', 'coverage_level': 'EMPLOYEE_ONLY'}]}
    result = {'payer': 'Aetna', 'price_range': {'lines': [{'benefits': terms}]},
              'identity': identity.stedi_response_identity(payload, {'coverage_id': 'policy'})}
    result['identity'].pop('payer_self_subscriber')
    with patch.object(api.object_store, 'verified_json', return_value=None) as read:
        restore_aetna_subscriber_scope(result, case)
        assert 'payer_self_subscriber' not in result['identity']
        read.return_value = {**payload, 'dependent': {'firstName': 'Alex', 'lastName': 'Example'}}
        restore_aetna_subscriber_scope(result, case)
        assert 'payer_self_subscriber' not in result['identity']
        read.return_value = payload
        restore_aetna_subscriber_scope(result, case)
        assert result['identity']['payer_self_subscriber'] is True


def test_umr_choice_plus_specialist_row_supports_card_matched_advance():
    result = scenario()
    result.pop('collection_policy')
    result.update(payment_mode='insurance', payer='UMR', service_date='2026-12-15',
                  appointment_context={'place_of_service': '11'},
                  nmct_fixed_office_copay_advance_enabled=True,
                  umr_choice_plus_pricing=True,
                  card_check={'status': 'payer_verified', 'card_specialist_copay_cents': 4000},
                  service_selection_status='preview',
                  service_plan={'recommended_ids': ['office']},
                  codes=[{'id': 'office', 'code': '99203', 'units': 1, 'source': 'LLM proposal'}])
    result['benefits'].update(identity=result['identity'], service_date_matches=True,
        returned_service_dates={'start': '2026-12-15'},
        coverage_evidence={'status': 'ACTIVE', 'start': '2026-01-01'},
        oop_remaining_cents=677577)
    result['price_range'].update(complete=False, patient_min_cents=None, patient_max_cents=None)
    row = {'id': 'specialist-copay', 'kind': 'copay', 'service_type_code': '98',
           'network': 'IN_NETWORK', 'coverage_level': 'INDIVIDUAL',
           'time_period': '', 'amount_cents': 4000,
           'places_of_service': [], 'payer_note': 'Specialist'}
    line = result['price_range']['lines'][0]
    line.update(allowed_cents=10036, allowed_basis='payer_fee_schedule',
                rate_resolution={'status': 'RESOLVED'}, calculation=None)
    line['benefits'].update(active=True, network_status='in_network',
        copay_cents=4000, copay_id='specialist-copay', copay_period='',
        oop_remaining_cents=677577, reported_options=[row])
    guidance = arrival_zero_default.apply(result, collection_guidance.build(result))
    assert guidance['amount_cents'] == 4000
    assert guidance['collection_rule']['mode'] == 'nmct_stedi_provisional_office_copay'
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 4000
    result['card_check']['card_specialist_copay_cents'] = 5000
    blocked = arrival_zero_default.apply(result, collection_guidance.build(result))
    assert (blocked.get('collection_rule') or {}).get('mode') != 'nmct_stedi_provisional_office_copay'


def test_active_in_network_office_copay_is_collected_before_other_cost_sharing():
    result = scenario()
    result.pop('collection_policy')
    result.update(payment_mode='insurance', payer='Example PPO', service_date='2026-11-30',
                  appointment_context={'place_of_service': '11'},
                  nmct_fixed_office_copay_advance_enabled=True,
                  service_selection_status='approved',
                  codes=[{'id': 'office', 'code': '99203', 'units': 1}])
    result['benefits'].update(identity=result['identity'], service_date_matches=True,
        returned_service_dates={'start': '2026-11-30'},
        coverage_evidence={'status': 'ACTIVE', 'start': '2026-01-01'},
        oop_remaining_cents=10000)
    price = result['price_range']
    price.update(complete=False, patient_min_cents=None, patient_max_cents=None)
    line = price['lines'][0]
    line.update(allowed_cents=11156, allowed_basis='clinic_contract',
                rate_resolution={'status': 'RESOLVED'}, calculation=None)
    row = {'id': 'office-copay', 'kind': 'copay', 'service_type_code': '98',
           'network': 'IN_NETWORK', 'coverage_level': 'INDIVIDUAL',
           'time_period': 'VISIT', 'amount_cents': 3500,
           'places_of_service': ['11'], 'payer_note': 'Office specialist visit'}
    line['benefits'].update(active=True, network_status='in_network',
        copay_cents=3500, copay_id='office-copay', copay_period='VISIT',
        deductible_applies=True, deductible_remaining_cents=50000,
        coinsurance_percent='20', cost_share='cumulative',
        oop_remaining_cents=10000, reported_options=[row])
    result['benefits']['reported_options'] = [row]

    guidance = arrival_zero_default.apply(result, collection_guidance.build(result))
    assert guidance['amount_cents'] == 3500
    assert guidance['basis'] == 'office_copay'
    assert guidance['collection_rule']['mode'] == 'nmct_stedi_provisional_office_copay'

    recommended = deepcopy(result)
    recommended['service_selection_status'] = 'preview'
    recommended['codes'][0]['source'] = 'LLM proposal'
    recommended['service_plan'] = {'recommended_ids': ['office']}
    proposed = arrival_zero_default.apply(recommended, collection_guidance.build(recommended))
    assert proposed['amount_cents'] == 3500

    near_limit = deepcopy(result)
    near_limit['benefits']['oop_remaining_cents'] = 2000
    near_limit['price_range']['lines'][0]['benefits']['oop_remaining_cents'] = 2000
    assert arrival_zero_default.apply(near_limit, collection_guidance.build(near_limit))['amount_cents'] == 3500

    met = deepcopy(result)
    met['benefits'].update(oop_remaining_cents=0, oop_id='payer-individual-oop')
    met['price_range']['lines'][0]['benefits']['oop_remaining_cents'] = 0
    zero = arrival_zero_default.apply(met, collection_guidance.build(met))
    assert zero['amount_cents'] == 0
    assert zero['basis'] == 'claim_after_service'

    inactive = deepcopy(result)
    inactive['benefits'].update(active=False,
        coverage_evidence={'status': 'INACTIVE', 'start': '2026-01-01', 'end': '2026-10-31'})
    blocked = arrival_zero_default.apply(inactive, collection_guidance.build(inactive))
    assert blocked['amount_cents'] != 3500

    expired = deepcopy(result)
    expired['benefits']['coverage_evidence']['end'] = '2026-10-31'
    assert arrival_zero_default.apply(expired, collection_guidance.build(expired))['amount_cents'] != 3500


def test_nmct_reports_potential_office_copay_with_exact_blockers():
    result = scenario()
    result.update(payment_mode='insurance', payer='Aetna', service_date='2026-11-23',
                  appointment_context={'place_of_service': '11'},
                  nmct_fixed_office_copay_advance_enabled=True,
                  service_selection_status='preview',
                  plan_details={'stedi': {'names': ['BP Medicare PPO ESA']}},
                  codes=[{'id': 'office', 'code': '99213', 'units': 1, 'source': 'LLM proposal'}])
    result['benefits'].update(service_date_matches=False,
        returned_service_dates={'start': '2026-11-21'},
        coverage_evidence={'status': 'ACTIVE', 'start': '2026-01-01'},
        oop_remaining_cents=102747)
    result['price_range'].update(complete=False, patient_min_cents=None,
                                 patient_max_cents=None, service_issues=[])
    line = result['price_range']['lines'][0]
    row = {'id': 'office-copay', 'kind': 'copay', 'service_type_code': '98',
           'network': 'IN_AND_OUT_OF_NETWORK', 'coverage_level': 'INDIVIDUAL', 'time_period': '',
           'amount_cents': 3000, 'places_of_service': ['11'],
           'payer_note': 'Specialist visit'}
    line.update(code='99213', allowed_cents=9633, calculation=None)
    line['benefits'].update(copay_cents=3000, copay_id='office-copay', copay_period='VISIT',
        oop_remaining_cents=102747, reported_options=[row])
    result['benefits']['reported_options'] = [row]
    result['benefits']['identity'] = result['identity']
    medicare = arrival_zero_default.apply(result, collection_guidance.build(result))
    assert medicare['amount_cents'] is None
    assert medicare['potential_office_collection']['amount_cents'] == 3000
    assert medicare['potential_office_collection']['office_code'] == '99213'
    assert 'medicare_protection_unknown' in {issue['code'] for issue in medicare['potential_office_collection']['issues']}
    assert 'copay_period_unverified' not in {issue['code'] for issue in medicare['potential_office_collection']['issues']}

    mismatched = deepcopy(result)
    mismatched['plan_details']['stedi']['names'] = ['BP Choice PPO']
    mismatched['identity'] = {'status': 'review', 'match_version': 2, 'binding': None,
        'differences': [
            {'field': 'first_name', 'ecw': 'Morgan', 'payer': 'Megan'},
            {'field': 'member_id', 'ecw': 'A123', 'payer': 'B456'}],
        'policy_differences': [
            {'field': 'subscriber_first', 'ecw': 'Morgan', 'payer': 'Megan'}]}
    mismatched['benefits']['identity'] = mismatched['identity']
    identity_guidance = arrival_zero_default.apply(mismatched, collection_guidance.build(mismatched))
    assert identity_guidance['amount_cents'] is None
    assert identity_guidance['basis'] == 'identity_recheck_required'
    potential = identity_guidance['potential_office_collection']
    assert potential['amount_cents'] == 3000
    assert [(issue['field'], issue['ecw'], issue['payer']) for issue in potential['issues']
            if issue['code'] == 'identity_difference'] == [
        ('first_name', 'Morgan', 'Megan'), ('member_id', 'A123', 'B456'),
        ('subscriber_first', 'Morgan', 'Megan')]
    from app.insurance.collection.amount_actions import _collection_action
    action = _collection_action('policy_identity_mismatch', mismatched)
    assert 'patient first name: eCW Morgan, payer Megan' in action
    assert 'member ID: eCW A123, payer B456' in action
    assert 'subscriber first name: eCW Morgan, payer Megan' in action

    imaging = deepcopy(result)
    imaging['plan_details']['stedi']['names'] = ['Aetna Choice POS II']
    imaging['codes'] = [imaging['codes'][0],
        {'id': 'imaging', 'code': '70552', 'units': 1, 'source': 'LLM proposal'}]
    imaging['price_range']['lines'][0]['code'] = '99203'
    imaging['codes'][0]['code'] = '99203'
    imaging['price_range']['lines'][0]['allowed_cents'] = 9325
    imaging['price_range']['lines'][0]['benefits'].update(copay_cents=8000,
        oop_remaining_cents=319197)
    imaging['price_range']['lines'][0]['benefits']['reported_options'][0]['amount_cents'] = 8000
    imaging['price_range']['lines'][0]['benefits']['reported_options'][0].update(
        network='IN_NETWORK', coverage_level='EMPLOYEE_ONLY')
    imaging['price_range']['lines'].append({'id': 'imaging', 'code': '70552', 'units': 1,
        'description': 'Brain MRI without contrast', 'allowed_cents': None, 'issues': ['Rate unavailable']})
    imaging['benefits']['oop_remaining_cents'] = 319197
    imaging_guidance = arrival_zero_default.apply(imaging, collection_guidance.build(imaging))
    assert imaging_guidance['amount_cents'] is None
    potential = imaging_guidance['potential_office_collection']
    assert potential['amount_cents'] == 8000
    assert potential['office_code'] == '99203'
    assert potential['other_codes'] == ['70552']
    assert 'other_service_unpriced' in {issue['code'] for issue in potential['issues']}
    assert 'mri_contrast_code_mismatch' in {issue['code'] for issue in potential['issues']}
    assert 'office_not_selected' in {issue['code'] for issue in potential['issues']}

    unsourced = deepcopy(imaging)
    unsourced['price_range']['lines'][0]['benefits']['reported_options'] = []
    unsourced['benefits']['reported_options'] = []
    unsourced_guidance = arrival_zero_default.apply(unsourced, collection_guidance.build(unsourced))
    assert unsourced_guidance['amount_cents'] is None
    assert 'potential_office_collection' not in unsourced_guidance


@pytest.mark.parametrize('legacy_cash_fallback', [False, True])
def test_nmct_saved_insured_visit_reprojects_missing_payer_evidence_to_pending(legacy_cash_fallback):
    result = scenario()
    result.update(payment_mode='insurance', payer='Aetna', service_date='2026-12-15')
    result['benefits'] = {}
    result['price_range'].update(complete=False, patient_min_cents=None,
                                 patient_max_cents=None)
    result['price_range']['lines'][0]['calculation'] = None
    if legacy_cash_fallback:
        result.update(payment_mode='cash', cash_fallback={'reason': 'older automatic quote'})
    case = {'previsit_context': {'result': result, 'source': {},
                                 'inputs': {'service_date': '2026-12-15'}}}
    with patch.object(api.network_participation, 'is_nmct_practice', return_value=True), \
         patch.object(api.staff_store, 'list_library', return_value=[]):
        projected = api._previsit_result(case, 'nmct')
    assert projected['collection_guidance']['amount_cents'] is None
    assert projected['payment_mode'] == 'insurance'
    assert 'cash_fallback' not in projected
    assert 'collection_rule' not in projected['collection_guidance']
    assert projected['encounter_summary']['collect_today_cents'] is None
    assert projected['encounter_summary']['estimated_total_patient_min_cents'] is None
    assert 'Collect $0' not in projected['payment_explanation']['sentence']
    trace = next(row for row in projected['evidence_resolution'] if row['field'] == 'collection_amount')
    assert trace['status'] != 'resolved'


def test_explicit_nmct_cash_without_price_stays_pending():
    result = scenario()
    result.update(payment_mode='cash', nmct_fixed_office_copay_advance_enabled=True)
    result['price_range'].update(cash_complete=False, cash_min_cents=None,
                                 cash_max_cents=None)
    guidance = arrival_zero_default.apply(result, collection_guidance.build(result))
    assert guidance['amount_cents'] is None
    assert guidance['basis'] == 'practice_cash_price'
    assert 'collection_rule' not in guidance
    assert 'Collect $0' not in amount_explanation.build(result, guidance)['sentence']
    summary = encounter_summary.build({**result, 'collection_guidance': guidance})
    assert summary['collect_today_cents'] is None
    assert summary['complete'] is False
    assert summary['estimated_total_patient_min_cents'] is None


@pytest.mark.parametrize('invalid_amount', [-1, '3000', 100_000_001])
def test_nmct_invalid_advance_is_rejected(invalid_amount):
    guidance = arrival_zero_default.apply(
        {'payment_mode': 'insurance', 'nmct_fixed_office_copay_advance_enabled': True},
        {'amount_cents': invalid_amount, 'reason': 'Unsupported amount'})
    assert guidance['amount_cents'] is None
    assert guidance['basis'] == 'invalid_collection_amount'


@pytest.mark.parametrize('payment_mode', ['cash', 'insurance'])
def test_nmct_zero_default_preserves_supported_advance(payment_mode):
    guidance = {'amount_cents': 3000, 'basis': 'practice_cash_price' if payment_mode == 'cash' else 'office_copay'}
    assert arrival_zero_default.apply(
        {'payment_mode': payment_mode, 'nmct_fixed_office_copay_advance_enabled': True},
        guidance) is guidance


def test_saved_explicit_nmct_cash_without_quote_reopens_pending():
    result = scenario()
    result.update(payment_mode='cash', service_date='2026-12-15')
    result['price_range'].update(cash_complete=False, cash_min_cents=None,
                                 cash_max_cents=None)
    case = {'visit_review': {'payment_mode': 'cash'},
            'previsit_context': {'result': result, 'source': {},
                                 'inputs': {'service_date': '2026-12-15'}}}
    with patch.object(api.network_participation, 'is_nmct_practice', return_value=True), \
         patch.object(api.staff_store, 'list_library', return_value=[]):
        reopened = api._previsit_result(case, 'nmct')
    assert reopened['payment_mode'] == 'cash'
    assert reopened['collection_guidance']['amount_cents'] is None
    assert reopened['collection_guidance']['basis'] == 'practice_cash_price'
    assert reopened['encounter_summary']['collect_today_cents'] is None
    assert reopened['encounter_summary']['complete'] is False
    assert reopened['payment_explanation']['reason_code'] != 'cash_collection_deferred'
    trace = next(row for row in reopened['evidence_resolution'] if row['field'] == 'collection_amount')
    assert trace['status'] != 'resolved'


def test_bcbstx_ppo_unpriced_home_follow_up_defers_check_in_without_staff_confirmation():
    result = scenario()
    result.update(payment_mode='insurance', payer='Blue Cross Blue Shield Tx',
        stedi_payer={'id': 'QDTRP'}, service_date='2026-11-21',
        checked_at='2026-11-21T10:00:00Z', requested_service_types=['98', '30'],
        appointment_context={'place_of_service': '10', 'appointment_type': 'Televisit'},
        plan_details={'stedi': {'names': ['PREFERRED PROVIDER OPTION MEDICAL']}},
        service_plan={'kind': 'office', 'recommended_ids': []},
        service_selection_status='preview', codes=[], selected_ids=[])
    result['benefits'].update(identity=result['identity'], network_source='clinic_group_agreement',
        service_date_matches=None, has_secondary=False, deductible_remaining_cents=None,
        oop_remaining_cents=None, reported_options=[
            {'kind': 'coinsurance', 'service_type_code': '98', 'network': 'IN_NETWORK',
             'plan_association': 'medical', 'places_of_service': ['10'], 'percent': '20',
             'plan_index': 0},
            {'kind': 'deductible', 'service_type_code': '30', 'network': 'IN_NETWORK',
             'plan_association': 'medical', 'coverage_level': 'FAMILY',
             'time_period': 'REMAINING', 'amount_cents': 0, 'plan_index': 0},
            {'kind': 'out_of_pocket', 'service_type_code': '30', 'network': 'IN_NETWORK',
             'plan_association': 'medical', 'coverage_level': 'FAMILY',
             'time_period': 'REMAINING', 'amount_cents': 110980, 'plan_index': 0}])
    result['price_range'].update(complete=False, patient_min_cents=None,
                                 patient_max_cents=None, lines=[], service_issues=[])
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 0
    assert guidance['basis'] == 'claim_after_service'
    assert guidance['collection_rule']['mode'] == 'bcbstx_ppo_televisit_deferral'
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 0
    explanation = amount_explanation.build(result, guidance)['sentence']
    assert 'Collect $0' in explanation and 'planned home televisit' in explanation
    assert collection_guidance.build({**result, 'checked_at': '2026-10-01T10:00:00Z'})['amount_cents'] == 0
    proposed = deepcopy(result)
    proposed.update(codes=[{'id': 'office', 'code': '99213', 'units': 1, 'modifiers': []}],
                    selected_ids=['office'], service_plan={'kind': 'office', 'recommended_ids': ['office']})
    proposed['price_range'].update(lines=[{'id': 'office', 'code': '99213', 'units': 1}],
                                   service_issues=['No matched POS 10 clinic allowance.'])
    assert collection_guidance.build(proposed)['amount_cents'] == 0
    bad_line = deepcopy(proposed)
    bad_line['price_range']['lines'][0]['benefits'] = {
        'source_errors': [{'kind': 'invalid_source'}]}
    assert collection_guidance.build(bad_line)['amount_cents'] is None
    for mutation in (
        lambda value: value['benefits'].update(active=False),
        lambda value: value['benefits'].update(has_secondary=True),
        lambda value: value['benefits'].update(network_conflict=True),
        lambda value: value['benefits'].update(source_errors=[{'kind': 'invalid_source'}]),
        lambda value: value['benefits'].update(service_date_matches=False),
        lambda value: value['benefits'].update(network_status='out_of_network'),
        lambda value: value['benefits'].update(copay_cents=2500),
        lambda value: value['benefits']['reported_options'][0].update(percent='30'),
        lambda value: value['benefits']['reported_options'].append({
            'kind': 'copay', 'service_type_code': '98', 'network': 'IN_NETWORK',
            'plan_association': 'medical', 'places_of_service': ['10'], 'amount_cents': 2500}),
        lambda value: value['benefits']['reported_options'].append({
            'kind': 'copay', 'service_type_code': '98', 'network': 'IN_NETWORK',
            'plan_association': 'unassigned', 'places_of_service': ['10'], 'amount_cents': 2500}),
        lambda value: value['appointment_context'].update(place_of_service='11'),
        lambda value: value.update(codes=[{'id': 'drug', 'code': 'J0585', 'units': 100}]),
    ):
        blocked = deepcopy(result)
        mutation(blocked)
        assert collection_guidance.build(blocked)['amount_cents'] is None


def test_bcbstx_botox_met_family_oop_defers_check_in_without_a_priced_cpt():
    result = scenario()
    result.update(payment_mode='insurance', payer='Blue Cross Blue Shield Tx',
        stedi_payer={'id': 'QDTRP'}, service_date='2026-11-20', checked_at='2026-11-19T12:00:00Z',
        requested_service_types=['98', '30'], appointment_context={'place_of_service': '11'},
        plan_details={'stedi': {'names': ['PREFERRED PROVIDER OPTION MEDICAL']}},
        service_plan={'kind': 'botox', 'recommended_ids': []}, service_selection_status='preview',
        codes=[], selected_ids=[], botox_review={}, separate_em_planned=False)
    result['benefits'].update(identity=result['identity'], network_source='clinic_group_agreement',
        service_date_matches=True, family_oop_remaining_cents=0, has_secondary=False,
        reported_options=[
            {'id': 'injection-coinsurance', 'kind': 'coinsurance', 'service_type_code': 'BY',
             'coverage_level': 'INDIVIDUAL', 'network': 'IN_NETWORK', 'places_of_service': ['11'],
             'plan_association': 'medical', 'payer_note': 'INJECTIONS - PROFESSIONAL', 'percent': '0'},
            {'id': 'family-deductible', 'kind': 'deductible', 'service_type_code': '30',
             'coverage_level': 'FAMILY', 'network': 'IN_NETWORK', 'time_period': 'REMAINING',
             'plan_association': 'medical', 'payer_note': 'INJECTIONS - PROFESSIONAL', 'amount_cents': 0},
            {'id': 'family-oop', 'kind': 'out_of_pocket', 'service_type_code': '30',
             'coverage_level': 'FAMILY', 'network': 'IN_NETWORK', 'time_period': 'REMAINING',
             'plan_association': 'medical', 'payer_note': 'INJECTIONS - PROFESSIONAL', 'amount_cents': 0}])
    result['price_range'].update(complete=False, patient_min_cents=None, patient_max_cents=None,
                                 lines=[], service_issues=['No billable CPT is selected.'])
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 0
    assert guidance['basis'] == 'claim_after_service'
    assert guidance['collection_rule']['mode'] == 'bcbstx_botox_family_oop_deferral'
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 0
    assert 'Collect $0' in amount_explanation.build(result, guidance)['sentence']
    payer_did_not_echo_date = deepcopy(result)
    payer_did_not_echo_date['benefits']['service_date_matches'] = None
    assert collection_guidance.build(payer_did_not_echo_date)['amount_cents'] == 0
    assert collection_guidance.build({**result, 'checked_at': '2026-09-01T12:00:00Z'})['amount_cents'] == 0
    for mutation in (
        lambda value: value['benefits']['reported_options'][2].update(amount_cents=100),
        lambda value: value['benefits']['reported_options'][2].update(plan_association='unassigned'),
        lambda value: value['benefits']['reported_options'].append({
            'kind': 'out_of_pocket', 'service_type_code': '30', 'coverage_level': 'INDIVIDUAL',
            'network': 'IN_NETWORK', 'time_period': 'REMAINING', 'plan_association': 'medical',
            'payer_note': 'INJECTIONS - PROFESSIONAL', 'amount_cents': 100}),
        lambda value: value['benefits']['reported_options'].append({
            'kind': 'copay', 'service_type_code': 'BY', 'coverage_level': 'INDIVIDUAL',
            'network': 'IN_NETWORK', 'places_of_service': ['11'],
            'payer_note': 'INJECTIONS - PROFESSIONAL', 'amount_cents': 2000}),
        lambda value: value['benefits'].update(has_secondary=True),
        lambda value: value['benefits'].update(network_conflict=True),
        lambda value: value['benefits'].update(service_date_matches=False),
        lambda value: value['benefits'].update(source_errors=[{'kind': 'invalid_source'}]),
        lambda value: value['plan_details']['stedi'].update(names=['OTHER PRODUCT']),
        lambda value: value.update(separate_em_planned=True),
    ):
        blocked = deepcopy(result)
        mutation(blocked)
        assert collection_guidance.build(blocked)['amount_cents'] is None


def test_bcbstx_plus_office_missing_balances_defers_collection_and_keeps_share_unknown():
    result = scenario()
    result.update(payer='Blue Cross Blue Shield Tx', stedi_payer={'id': 'QDTRP'},
        service_date='2026-11-19', appointment_context={'place_of_service': '11'},
        plan_details={'stedi': {'names': ['PREFERRED PROVIDER OPTION PLUS MEDICAL']}},
        codes=[{'id': 'office', 'code': '99213', 'units': 1, 'modifiers': []}],
        selected_ids=['office'])
    result['benefits'].update(identity=result['identity'], service_date_matches=True,
        deductible_annual_cents=400000, oop_annual_cents=750000,
        deductible_remaining_cents=None, oop_remaining_cents=None,
        coinsurance_percent='20.0')
    result['price_range'].update(complete=False, patient_min_cents=None,
        patient_max_cents=None, service_issues=[])
    line = result['price_range']['lines'][0]
    line.update(code='99213', allowed_cents=7615, allowed_basis='clinic_contract',
        modifiers=[], calculation=None, rate_resolution={'status': 'RESOLVED'})
    line['benefits'].update(active=True, network_status='in_network',
        service_date_matches=True, copay_cents=None, coinsurance_percent='20.0',
        deductible_remaining_cents=None, oop_remaining_cents=None)
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 0
    assert guidance['collection_rule']['mode'] == 'bcbstx_plus_office_deferral'
    assert guidance['services'][0]['patient_cents'] is None
    assert '$15.23' in guidance['reason'] and '$76.15' in guidance['reason']
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 0
    assert '$15.23' in amount_explanation.build(result, guidance)['sentence']
    for mutation in (
        lambda value: value['plan_details']['stedi'].update(names=['ANOTHER PPO PRODUCT']),
        lambda value: value['benefits'].update(has_secondary=True),
        lambda value: value['benefits'].update(source_errors=[{'kind': 'invalid_source'}]),
        lambda value: value['benefits'].update(service_date_matches=False),
        lambda value: value['benefits'].update(deductible_annual_cents=None),
        lambda value: value['appointment_context'].update(place_of_service='10'),
        lambda value: value['price_range']['lines'][0]['benefits'].update(copay_cents=2500),
        lambda value: value['price_range']['lines'][0].update(allowed_cents=0),
    ):
        blocked = deepcopy(result)
        mutation(blocked)
        assert collection_guidance.build(blocked)['amount_cents'] is None


def test_bcbstx_plus_new_office_without_cost_share_terms_defers_check_in():
    result = scenario()
    result.update(payer='Blue Cross Blue Shield Tx', service_date='2026-11-20',
        appointment_context={'place_of_service': '11'},
        plan_details={'stedi': {'names': ['PREFERRED PROVIDER OPTION PLUS MEDICAL']}},
        codes=[{'id': 'office', 'code': '99204', 'units': 1, 'modifiers': []}],
        selected_ids=['office'])
    result['benefits'].update(identity=result['identity'], service_date_matches=True,
        deductible_remaining_cents=None, oop_remaining_cents=None)
    result['price_range'].update(complete=False, patient_min_cents=None,
        patient_max_cents=None, service_issues=[])
    line = result['price_range']['lines'][0]
    line.update(code='99204', allowed_cents=16000, allowed_basis='clinic_contract',
        modifiers=[], calculation=None, rate_resolution={'status': 'RESOLVED'})
    line['benefits'].update(active=True, network_status='in_network',
        service_date_matches=True, copay_cents=None, coinsurance_percent=None,
        deductible_remaining_cents=None, oop_remaining_cents=None,
        deductible_applies=None)
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 0
    assert guidance['collection_rule']['mode'] == 'bcbstx_plus_office_deferral'
    assert guidance['services'][0]['patient_cents'] is None
    assert 'cost-sharing terms' in guidance['reason']
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 0
    assert 'Collect $0' in amount_explanation.build(result, guidance)['sentence']

    for mutation in (
        lambda value: value['benefits'].update(has_secondary=True),
        lambda value: value['benefits'].update(network_conflict=True),
        lambda value: value['benefits'].update(source_errors=[{'kind': 'invalid_source'}]),
        lambda value: value['price_range']['lines'][0]['benefits'].update(copay_cents=2500),
        lambda value: value['price_range']['lines'][0]['benefits'].update(coinsurance_percent='20.0'),
        lambda value: value['price_range']['lines'][0].update(allowed_cents=0),
    ):
        blocked = deepcopy(result)
        mutation(blocked)
        assert collection_guidance.build(blocked)['amount_cents'] is None


@pytest.mark.parametrize('code,payer', [('99203', 'Aetna'), ('99213', 'Cigna'), ('99214', 'Humana')])
def test_confirmed_individual_oop_zero_collects_zero_before_patient_type_rules(code, payer):
    result = scenario(4000)
    result.update(payer=payer, codes=[{'id': 'office', 'code': code, 'units': 1}])
    result['price_range']['lines'][0]['code'] = code
    result['price_range']['service_issues'] = ['Another planned service is not priced.']
    result['benefits'].update(identity=result['identity'], oop_remaining_cents=0,
                              oop_id='synthetic-individual-oop')
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 0
    assert guidance['basis'] == 'claim_after_service'
    assert [service['code'] for service in guidance['services']] == [code]
    assert 'Collect $0' in amount_explanation.build(result, guidance)['sentence']
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 0

    for change in ({'active': False}, {'oop_remaining_cents': 100},
                   {'oop_id': None}, {'service_date_matches': False},
                   {'oop_remaining_conflict_ids': ['other-balance']}):
        altered = deepcopy(result)
        altered['benefits'].update(change)
        assert collection_guidance.build(altered)['amount_cents'] is None


def test_aetna_esa_office_zero_oop_collects_zero_despite_payer_date_echo():
    result = scenario(4000)
    result.update(payer='Aetna', service_date='2026-11-19',
                  appointment_context={'place_of_service': '11'},
                  codes=[{'id': 'office', 'code': '99213', 'units': 1, 'modifiers': []}],
                  plan_details={'stedi': {'names': ['Medicare (V01) ESA PPO Plan']}})
    result['price_range']['lines'][0]['code'] = '99213'
    result['benefits'].update(identity=result['identity'], network_status='unknown',
                              network_source=None, service_date_matches=False,
                              returned_service_dates={'start': '2026-11-18'},
                              plan_details={'names': ['Medicare (V01) ESA PPO Plan']},
                              oop_remaining_cents=0, oop_id='synthetic-individual-oop')
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 0
    assert guidance['basis'] == 'claim_after_service'
    assert guidance['collection_rule']['mode'] == 'individual_oop_zero_deferral'
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 0
    assert 'Collect $0' in amount_explanation.build(result, guidance)['sentence']
    for change in ({'plan_details': {'names': ['Aetna Medicare HMO']}},
                   {'oop_remaining_cents': 100}, {'oop_id': None},
                   {'network_status': 'out_of_network'}, {'historical_only': True}):
        other = deepcopy(result)
        other['benefits'].update(change)
        assert collection_guidance.build(other)['amount_cents'] is None
    for change in ({'payer': 'Humana'},
                   {'appointment_context': {'place_of_service': '10'}},
                   {'codes': [{'id': 'office', 'code': '95908', 'units': 1}]}):
        other = {**result, **change}
        assert collection_guidance.build(other)['amount_cents'] is None


def test_aetna_prior_date_televisit_with_met_individual_oop_defers_check_in():
    result = scenario()
    result.pop('collection_policy')
    result.update(payer='Aetna', service_date='2026-11-17', checked_at='2026-11-16T12:00:00Z',
                  plan_details={'stedi': {'names': ['Synthetic Low Deductible']}},
                  telehealth={'place_of_service': '10', 'modality': 'audio_video'},
                  appointment_context={'place_of_service': '10'},
                  codes=[{'id': 'office', 'code': '99213', 'units': 1, 'modifiers': []}])
    result['benefits'].update(identity=result['identity'], network_status='unknown',
        plan_details={'names': ['Synthetic Low Deductible']},
        network_source=None, service_date_matches=False, oop_remaining_cents=0,
        oop_id='medical-oop', reported_options=[{
            'id': 'medical-oop', 'kind': 'out_of_pocket', 'amount_cents': 0,
            'coverage_level': 'INDIVIDUAL', 'time_period': 'REMAINING',
            'network': 'IN_NETWORK', 'plan_association': 'medical'}])
    result['price_range'].update(complete=False, patient_min_cents=None,
                                 patient_max_cents=None, service_issues=[])
    line = result['price_range']['lines'][0]
    line.update(code='99213', modifiers=[], calculation=None, allowed_cents=None)
    line['benefits'].update(service_date_matches=False, active=True)
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 0
    assert guidance['basis'] == 'claim_after_service'
    assert guidance['collection_rule']['mode'] == 'aetna_televisit_oop_deferral'
    assert 'Collect $0' in amount_explanation.build(result, guidance)['sentence']
    for change in ({'active': False}, {'oop_remaining_cents': 100},
                   {'oop_id': None}, {'plan_details': {'names': ['Other product']}},
                   {'network_status': 'out_of_network'}, {'has_secondary': True}):
        altered = deepcopy(result)
        altered['benefits'].update(change)
        assert collection_guidance.build(altered)['amount_cents'] is None


def test_humana_essentials_emg_returns_zero_check_in_with_unresolved_qmb():
    result = scenario()
    result.pop('collection_policy')
    result.update(payment_mode='insurance', payer='Humana Health Plan', benefit_source='Stedi',
                  service_date='2026-12-18', eligibility_request_state='complete',
                  appointment_context={'place_of_service': '11'},
                  nmct_fixed_office_copay_advance_enabled=True,
                  plan_details={'stedi': {'names': ['Humana Essentials'],
                                         'medicare_ppo_evidence': 'synthetic-active-stc30'}},
                  codes=[{'id': 'ncs', 'code': '95908', 'units': 1},
                         {'id': 'emg', 'code': '95886', 'units': 2}])
    result['identity']['status'] = 'matched'
    result['benefits'].update(service_date_matches=True, qmb_status='unknown')
    result['price_range'] = {
        'mode': 'services', 'complete': False,
        'lines': [{**code, 'allowed_cents': None, 'benefits': {'active': True}}
                  for code in result['codes']],
    }

    def guidance_for(value):
        return arrival_zero_default.apply(value, collection_guidance.build(value))

    guidance = guidance_for(result)
    assert guidance['amount_cents'] == 0
    assert guidance['basis'] == 'claim_after_service'
    summary = encounter_summary.build({**result, 'collection_guidance': guidance})
    assert summary['collect_today_cents'] == 0
    assert summary['estimated_total_patient_min_cents'] is None
    assert summary['estimated_total_patient_max_cents'] is None
    assert summary['integrity_error'] is None

    protected = deepcopy(result)
    protected['benefits']['qmb_status'] = 'protected'
    assert guidance_for(protected)['basis'] == 'qmb_protection'

    for key, change in (
        ('benefits', {'active': False}),
        ('benefits', {'service_date_matches': False}),
        ('benefits', {'source_errors': [{'kind': 'saved_raw_unavailable'}]}),
        ('identity', {'status': 'review'}),
        ('plan_details', {'stedi': {'names': ['Humana Essentials']}}),
    ):
        altered = deepcopy(result)
        altered[key].update(change)
        assert guidance_for(altered)['amount_cents'] is None


def test_humana_medicare_ppo_withholds_copay_until_qmb_check():
    result = scenario(4000)
    result.update(payer='Humana Health Plan', plan_details={'stedi': {
        'names': ['Humana Honor'], 'medicare_ppo_evidence': 'synthetic-status'}})
    result['identity'] = {'status': 'matched', 'binding': 'synthetic-binding', 'match_version': 2}
    result['benefits'].update(identity=result['identity'], copay_cents=4000,
                              coinsurance_percent='0', oop_remaining_cents=423799,
                              service_date_matches=True)
    line = result['price_range']['lines'][0]
    line.update(allowed_cents=11362, allowed_basis='payer_fee_schedule',
                rate_resolution={'status': 'RESOLVED'})
    line['benefits'].update(copay_cents=4000, coinsurance_percent='0',
                            oop_remaining_cents=423799, copay_period='VISIT',
                            copay_id='synthetic-stedi-office-copay',
                            reported_options=[{'id': 'synthetic-stedi-office-copay',
                                'kind': 'copay', 'service_type_code': '98',
                                'amount_cents': 4000, 'network': 'IN_NETWORK'}])
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] is None
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] is None
    paid = collection_guidance.build(result, {'payments': {'reference': 'synthetic-receipt', 'amount_cents': 1500}})
    assert paid['amount_cents'] is None
    for changed in (
        {'billing_protection': {'status': 'qmb'}},
        {'identity': {'status': 'review'}},
        {'benefits': {**result['benefits'], 'has_secondary': True}},
        {'benefits': {**result['benefits'], 'service_date_matches': False}},
        {'price_range': {**result['price_range'], 'lines': [{**line, 'benefits': {
            **line['benefits'], 'deductible_applies': True}}]}},
        {'price_range': {**result['price_range'], 'lines': [{**line, 'benefits': {
            **line['benefits'], 'copay_id': 'other-benefit'}}]}},
    ):
        assert collection_guidance.build({**result, **changed})['amount_cents'] in {None, 0}, changed


def test_nmct_collects_matched_stedi_office_copay_without_cpt_rate():
    result = scenario(1500)
    result.pop('collection_policy')
    result.update(payer='Humana Health Plan', plan_details={'stedi': {
        'names': ['Humana TotalComplete'], 'medicare_hmo_evidence': 'synthetic-active-stc30'}},
        nmct_fixed_office_copay_advance_enabled=True)
    result['identity'] = {'status': 'matched', 'binding': 'synthetic-binding', 'match_version': 2}
    result['benefits'].update(identity=result['identity'], service_date_matches=True,
        oop_remaining_cents=331000, coinsurance_percent='0')
    price = result['price_range']
    price.update(complete=False, patient_min_cents=None, patient_max_cents=None)
    line = price['lines'][0]
    line.update(allowed_cents=None, allowed_basis='clinic_contract', calculation=None,
        rate_resolution={'status': 'RATE_UNAVAILABLE'},
        issues=['Verify the active clinic contract rate and exact plan mapping for this code, modifier and visit.',
                'Confirm the remaining individual deductible that applies to this visit.'])
    line['benefits'].update(copay_cents=1500, coinsurance_percent='0',
        oop_remaining_cents=331000, copay_period='VISIT', copay_id='synthetic-hmo-office-copay',
        reported_options=[{'id': 'synthetic-hmo-office-copay', 'kind': 'copay',
            'service_type_code': '98', 'amount_cents': 1500, 'network': 'IN_NETWORK',
            'time_period': 'VISIT', 'coverage_level': 'INDIVIDUAL',
            'payer_note': 'PHYSICIAN OFFICE VISIT SPECIALIST'}])
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 1500
    assert guidance['basis'] == 'office_copay'
    assert guidance['collection_rule']['mode'] == 'nmct_fixed_office_copay_advance'
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 1500
    for period in ('', 'SERVICE'):
        nmct = deepcopy(result)
        nmct['price_range']['lines'][0]['benefits']['copay_period'] = period
        nmct['price_range']['lines'][0]['benefits']['reported_options'][0]['time_period'] = period
        visit_guidance = collection_guidance.build(nmct)
        assert visit_guidance['amount_cents'] == 1500
        assert visit_guidance['collection_rule']['mode'] == 'nmct_fixed_office_copay_advance'
    with_fee = deepcopy(result)
    with_fee['price_range']['lines'][0].update(allowed_cents=11362,
        allowed_basis='payer_fee_schedule', rate_resolution={'status': 'RESOLVED'},
        issues=['Confirm the remaining individual deductible that applies to this visit.'])
    assert collection_guidance.build(with_fee)['amount_cents'] == 1500
    paid = collection_guidance.build(result, {'payments': {'reference': 'synthetic-receipt', 'amount_cents': 500}})
    assert paid['amount_cents'] == 1500
    assert not result.get('billing_protection')
    protected = {**result, 'billing_protection': {'status': 'qmb',
        'identity_binding': 'synthetic-binding', 'reference': 'synthetic member verification',
        'verified_at': '2026-11-16T12:00:00Z'}}
    assert collection_guidance.build(protected)['basis'] == 'qmb_protection'
    assert collection_guidance.build(protected)['amount_cents'] == 0
    other_payer = deepcopy(result)
    other_payer.update(payer='Example Health', plan_details={'stedi': {'names': ['Example Choice']}})
    assert collection_guidance.build(other_payer)['amount_cents'] == 1500
    deferred = {**result, 'collection_policy': {'mode': 'defer_to_claim',
        'approved_by': 'clinic', 'approved_at': '2026-11-01T00:00:00Z',
        'reference': 'synthetic deferral'}}
    assert collection_guidance.build(deferred)['amount_cents'] == 0
    for changed in (
        {'billing_protection': {'status': 'qmb'}},
        {'identity': {'status': 'review'}},
        {'benefits': {**result['benefits'], 'has_secondary': True}},
        {'benefits': {**result['benefits'], 'network_status': 'unknown'}},
        {'nmct_fixed_office_copay_advance_enabled': False},
        {'price_range': {**price, 'lines': [{**line, 'benefits': {
            **line['benefits'], 'reported_options': []}}]}},
        {'price_range': {**price, 'lines': [{**line, 'benefits': {
            **line['benefits'], 'deductible_applies': True}}]}},
    ):
        assert collection_guidance.build({**result, **changed})['amount_cents'] in {None, 0}


def test_selected_office_copay_survives_unpriced_separate_procedure():
    result = scenario(4000)
    result.update(payer='Cigna', service_selection_status='approved',
                  separate_em_planned=True, selected_ids=['office', 'procedure'],
                  codes=[{'id': 'office', 'code': '99203', 'units': 1},
                         {'id': 'procedure', 'code': '64615', 'units': 1}])
    office = result['price_range']['lines'][0]
    office.update(calculation=None, allowed_cents=None,
                  rate_resolution={'status': 'RATE_UNAVAILABLE'})
    office['benefits'].update(copay_cents=4000, copay_period='VISIT',
                              coinsurance_percent='0', deductible_applies=False,
                              oop_remaining_cents=10000)
    procedure = {'id': 'procedure', 'code': '64615', 'units': 1, 'calculation': None,
                 'issues': ['Procedure rate is unavailable'], 'benefits': {'active': True}}
    result['price_range'].update(complete=False, patient_min_cents=None,
                                 patient_max_cents=None, service_issues=['Procedure units need review'],
                                 lines=[office, procedure])
    result['requirement_evidence'] = {'procedures': [
        {'id': 'procedure', 'code': '64615',
         'authorization': {'status': 'Required', 'pa_approval': 'DENIED'}}]}
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 4000
    assert guidance['scope'] == 'office_only'
    assert guidance['office_only_line_id'] == 'office'
    assert any('Procedure rate' in issue for issue in guidance['unresolved_service_issues'])
    assert any('authorization denied' in issue for issue in guidance['unresolved_service_issues'])
    summary = encounter_summary.build({**result, 'collection_guidance': guidance})
    assert summary['collect_today_cents'] == 4000
    assert summary['complete'] is False
    assert '64615' in summary['unpriced_codes']
    assert summary['conditional'] is True
    paid = collection_guidance.build(result, {'payments': {'reference': 'receipt', 'amount_cents': 1000}})
    assert paid['amount_cents'] == 4000
    other_source_error = deepcopy(result)
    other_source_error['price_range']['lines'][1]['benefits']['source_errors'] = [{'kind': 'rate_error'}]
    other_guidance = collection_guidance.build(other_source_error)
    assert other_guidance['amount_cents'] == 4000
    assert encounter_summary.build({**other_source_error,
                                    'collection_guidance': other_guidance})['collect_today_cents'] == 4000
    for change in ({'separate_em_planned': False}, {'identity': {'status': 'review'}},
                   {'benefits': {**result['benefits'], 'active': False}},
                   {'benefits': {**result['benefits'], 'service_date_matches': False}},
                   {'benefits': {**result['benefits'], 'has_secondary': True}},
                   {'codes': result['codes'][1:]},
                   {'price_range': {**result['price_range'], 'lines': [procedure]}}):
        assert collection_guidance.build({**result, **change})['amount_cents'] is None
    deferral = {**result, 'collection_policy': {'mode': 'defer_to_claim',
        'approved_by': 'clinic', 'approved_at': '2026-11-01', 'reference': 'synthetic deferral'}}
    assert collection_guidance.build(deferral)['amount_cents'] == 0
    denied_office = deepcopy(result)
    denied_office['price_range']['lines'][0]['benefits']['requirements'] = {
        'authorization': {'status': 'denied'}}
    assert collection_guidance.build(denied_office)['amount_cents'] is None
    invalid_office = deepcopy(result)
    invalid_office['price_range']['lines'][0]['benefits']['source_errors'] = [{'kind': 'invalid'}]
    assert collection_guidance.build(invalid_office)['amount_cents'] is None


def test_patient_share_and_collection_policy_are_independent():
    result = scenario()
    result.pop('collection_policy')
    guidance = collection_guidance.build(result)
    summary = encounter_summary.build({**result, 'collection_guidance': guidance})
    assert summary['estimated_total_patient_min_cents'] == 3800
    assert summary['collect_today_cents'] is None
    assert guidance['positive_advance_policy_missing'] is True
    trace = evidence_resolution.build({**result, 'collection_guidance': guidance,
                                       'encounter_summary': summary}, {})
    assert next(row for row in trace if row['field'] == 'patient_share')['status'] == 'resolved'
    assert next(row for row in trace if row['field'] == 'collection_amount')['status'] == 'unresolved'
    result['collection_policy'] = {'mode': 'collect_verified_copay',
        'approved_by': 'synthetic-admin', 'approved_at': '2026-10-01T12:00:00Z',
        'reference': 'Synthetic copay-only policy'}
    assert collection_guidance.build(result)['amount_cents'] is None
    result['collection_policy']['mode'] = 'defer_to_claim'
    deferred = collection_guidance.build(result)
    assert deferred['amount_cents'] == 0
    assert deferred['deferred_supported_share'] is True
    assert encounter_summary.build({**result, 'collection_guidance': deferred})['estimated_total_patient_min_cents'] == 3800


def test_original_medicare_only_office_collects_met_deductible_coinsurance():
    result = scenario(2392)
    result.pop('collection_policy')
    result['stedi_payer'] = {'id': 'JDNSN'}
    result['identity'] = {'status': 'matched', 'binding': 'synthetic-current-binding', 'match_version': 2}
    result['benefits'].update(identity=result['identity'], original_medicare=True,
        network_status='unknown', network_source=None, has_secondary=False)
    result['price_range']['lines'][0].update(allowed_cents=11960,
        allowed_basis='medicare_fee_schedule')
    result['price_range']['lines'][0]['benefits'].update(
        deductible_remaining_cents=0, copay_cents=None, coinsurance_percent='20',
        requirements={kind: {'required': False, 'cleared': True}
                      for kind in ('referral', 'authorization')})
    guidance = collection_guidance.build(result)
    summary = encounter_summary.build({**result, 'collection_guidance': guidance})
    assert guidance['amount_cents'] == 2392
    assert guidance['basis'] == 'anticipated_services'
    assert guidance['collection_rule']['mode'] == 'original_medicare_office_coinsurance'
    assert summary['collect_today_cents'] == 2392
    assert summary['estimated_total_patient_min_cents'] == 2392
    assert guidance['services'][0]['patient_cents'] == 2392
    paid = collection_guidance.build(result, {'payments': {'reference': 'synthetic-receipt', 'amount_cents': 500}})
    assert paid['amount_cents'] == 1892
    for mutation in (
        lambda value: value['benefits'].update(has_secondary=True),
        lambda value: value.update(recovery={'reason_code': 'multiple_active_policies'}),
        lambda value: value['benefits'].update(qmb_status='protected'),
        lambda value: value['price_range']['lines'][0].update(allowed_cents=None),
        lambda value: value['price_range']['lines'][0]['benefits'].update(coinsurance_percent='10'),
        lambda value: value['price_range']['lines'][0]['benefits'].update(deductible_remaining_cents=None),
    ):
        blocked = deepcopy(result)
        mutation(blocked)
        assert collection_guidance.build(blocked)['amount_cents'] != 2392
    result['price_range']['mode'] = 'alternatives'
    result['price_range']['complete'] = False
    result['price_range']['lines'].append({**result['price_range']['lines'][0], 'id': 'office-alt', 'code': '99204'})
    assert collection_guidance.build(result)['amount_cents'] == 0
    result['price_range']['lines'].pop()
    result['price_range']['mode'] = 'services'
    result['price_range']['complete'] = True
    result['benefits']['active'] = None
    assert collection_guidance.build(result)['amount_cents'] is None
    result['benefits']['active'] = True
    result['stedi_payer']['id'] = 'TPTWE'
    assert collection_guidance.build(result)['amount_cents'] == 2392
    result['benefits']['plan_details'] = {'names': ['Example Medicare Advantage PPO']}
    result['benefits']['original_medicare'] = False
    assert collection_guidance.build(result)['amount_cents'] is None
    result['benefits'].pop('plan_details')
    result['stedi_payer']['id'] = 'EXAMPLE'
    assert collection_guidance.build(result)['amount_cents'] is None


def test_texas_mac_part_b_office_reopens_insurance_without_inventing_unpriced_share():
    result = scenario()
    result.pop('collection_policy')
    result.update(payer='Medicare Texas Part B', stedi_payer={'id': '04412'},
                  service_date='2026-11-19', payment_mode='cash',
                  cash_fallback={'reason': 'older automatic quote'},
                  codes=[{'id': 'office', 'code': '99203', 'units': 1}])
    result['identity'] = {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}
    result['benefits'].update(identity=result['identity'], original_medicare=True,
                              network_status='unknown', network_source=None,
                              plan_details={'names': []})
    result['price_range'].update(complete=False, patient_min_cents=None, patient_max_cents=None)
    result['price_range']['lines'][0].update(calculation=None, allowed_cents=None)
    case = {'previsit': {'request_state': 'complete'},
            'previsit_context': {'result': result, 'source': {'plan': 'MB'},
                                 'inputs': {'service_date': '2026-11-19'}}}
    reopened = api._previsit_result(case)
    assert reopened['payment_mode'] == 'insurance'
    assert 'cash_fallback' not in reopened
    assert reopened['collection_guidance']['amount_cents'] is None
    assert reopened['collection_guidance']['basis'] == 'missing_collection_inputs'
    case['visit_review'] = {'payment_mode': 'cash'}
    assert api._previsit_result(case)['payment_mode'] == 'cash'


def test_original_medicare_office_alternatives_defer_collection_with_unresolved_policy_order():
    result = scenario()
    result.pop('collection_policy')
    result.update(payer='Medicare Texas Part B', stedi_payer={'id': '04412'},
                  service_date='2026-10-13', payment_mode='insurance',
                  recovery={'reason_code': 'multiple_active_policies', 'active_policy_count': 2},
                  codes=[])
    result['identity'] = {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}
    result['benefits'].update(identity=result['identity'], original_medicare=True,
                              network_status='unknown', network_source=None,
                              has_secondary=True, plan_details={'names': []})
    result['price_range'].update(mode='alternatives', complete=False,
                                 patient_min_cents=None, patient_max_cents=None,
                                 lines=[{'id': code, 'code': code, 'units': 1,
                                         'calculation': None, 'allowed_cents': None,
                                         'benefits': {'active': True}}
                                        for code in ('99202', '99203', '99204', '99205')])
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 0
    assert guidance['basis'] == 'claim_after_service'
    assert guidance['collection_rule']['mode'] == 'original_medicare_office_deferral'
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 0


def test_missing_price_does_not_request_an_already_approved_policy():
    result = scenario()
    result['price_range'].update(complete=False, patient_min_cents=None, patient_max_cents=None)
    result['price_range']['lines'][0].update(calculation=None, allowed_cents=None,
        rate_resolution={'status': 'RATE_UNAVAILABLE'})
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] is None
    assert guidance.get('policy_setup_required') is not True
    result.pop('collection_policy')
    assert collection_guidance.build(result)['policy_setup_required'] is True


def test_complete_contract_priced_in_network_visit_collects_calculated_share():
    result = scenario(22910)
    result.pop('collection_policy')
    line = result['price_range']['lines'][0]
    line.update(rate_resolution={'status': 'RESOLVED'}, allowed_basis='clinic_contract',
                allowed_cents=22910, unit_allowed_cents=22910)
    result['price_range'].update(allowed_min_cents=22910, allowed_max_cents=22910)
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 22910
    assert guidance['collection_rule']['mode'] == 'calculated_in_network_advance'
    result['refresh_requires_selection'] = True
    assert collection_guidance.build(result)['amount_cents'] is None
    result.pop('refresh_requires_selection')
    line['rate_resolution']['status'] = 'MISSING'
    assert collection_guidance.build(result)['amount_cents'] is None


def test_saved_uhc_oop_duplicate_is_reprojected_from_verified_evidence():
    import hashlib
    from app.api.routers.commercial_flow import commercial_previsit_saved_pricing as saved
    raw = b'{"payer":{"name":{"organization":"Synthetic Administrator"}}}'
    matched = {'status': 'matched', 'binding': 'synthetic-person', 'match_version': 2}
    result = {'payer': 'United Healthcare', 'identity': matched,
              'benefits': {'active': True, 'identity': matched, 'oop_remaining_conflict_ids': ['row-a', 'row-b']}}
    case = {'previsit_context': {'inputs': {'place_of_service': '10', 'service_date': '2026-11-14'}},
            'previsit': {'request_state': 'complete'}, 'previsit_raw_object_key': 'synthetic-key',
            'previsit_raw_sha256': hashlib.sha256(raw).hexdigest()}
    fresh = {'active': True, 'identity': matched, 'oop_remaining_cents': 337064}
    with patch.object(saved._api.object_store, 'get_object_bytes', return_value=raw), \
         patch.object(saved._api, '_case_benefits', return_value=fresh), \
         patch.object(saved, 'patient_plan_applies', return_value=True):
        saved.refresh_saved_uhc_registration_benefits(result, case)
    assert result['benefits']['oop_remaining_cents'] == 337064
    assert not result['benefits'].get('oop_remaining_conflict_ids')
    assert result['plan_details']['stedi']['response_payer_name'] == 'Synthetic Administrator'


def test_successful_saved_database_reprice_clears_old_draft_pricing_notice():
    import hashlib
    from app.api.routers.commercial_flow import commercial_previsit_saved_pricing as saved
    raw = b'{"synthetic":true}'
    result = {'payer': 'United Healthcare', 'service_date': '2026-11-14',
              'plan_details': {'stedi': {'network_names': ['UNITEDHEALTHCARE CHOICE PLUS']}},
              'benefits': {'active': True}, 'identity': {'status': 'matched'},
              'codes': [{'id': 'office', 'code': '99213', 'units': 1}],
              'price_range': {'lines': [{'code': '99213'}]},
              'issues': ["Clinic pricing: this payer's clinic estimator connection is still a draft."]}
    case = {'previsit_context': {'inputs': {'service_date': '2026-11-14'},
                                 'source': {}, 'payer_id': 'synthetic-route'},
            'previsit_raw_object_key': 'synthetic-key',
            'previsit_raw_sha256': hashlib.sha256(raw).hexdigest()}
    current = {'complete': True, 'lines': [{'code': '99213', 'allowed_cents': 8178}]}
    with patch.object(saved.payer_fees, 'schedule_for_result', return_value=('uhc', 'commercial')), \
         patch.object(saved._api.object_store, 'get_object_bytes', return_value=raw), \
         patch.object(saved._api, '_previsit_range', return_value=(current, [])), \
         patch.object(saved, 'patient_plan_applies', return_value=True), \
         patch.object(saved, '_payer_plan_pricing_source', return_value={}):
        saved._reprice_saved_new_network(result, case, 'synthetic-practice', None)
    assert result['price_range'] == current
    assert result['issues'] == []


def test_complete_saved_bcbstx_reprice_clears_obsolete_rate_and_plan_blockers():
    import hashlib
    from app.api.routers.commercial_flow import commercial_previsit_saved_pricing as saved
    raw = b'{"synthetic":true}'
    result = {'payer': 'Blue Cross Blue Shield Tx', 'service_date': '2026-12-03',
              'benefits': {'active': True, 'deductible_remaining_cents': None,
                           'oop_remaining_cents': None, 'requires_review': True,
                           'review_reasons': ['Confirm the remaining individual deductible that applies to this visit.',
                               'Confirm the remaining individual out-of-pocket maximum.',
                               "Confirm the plan's referral requirement and, if required, that a referral is on file."]},
              'identity': {'status': 'matched'},
              'codes': [{'id': 'office', 'code': '99203', 'units': 1}],
              'price_range': {'lines': [{'code': '99203'}]},
              'issues': ['The clinic fee schedule is not matched to the exact payer product.',
                         'Please enter rate for CPT 99203 from the Blue Cross Blue Shield Tx fee schedule.',
                         'Verify the visit referral requirement.']}
    case = {'previsit_context': {'inputs': {'service_date': '2026-12-03'},
                                 'source': {}, 'payer_id': 'QDTRP'},
            'previsit_raw_object_key': 'synthetic-key',
            'previsit_raw_sha256': hashlib.sha256(raw).hexdigest()}
    current = {'complete': True, 'lines': [{'code': '99203', 'allowed_cents': 10117,
               'benefits': {'deductible_default_source': 'bcbstx_epo_no_copay_rule',
                            'deductible_remaining_cents': 100000,
                            'oop_remaining_cents': 78417, 'coinsurance_percent': '15.00'},
               'calculation': {'patient_cents': 10117}}]}
    provider_issue = 'This practice has no single verified provider-network record for this eCW provider and location.'
    with patch.object(saved.payer_fees, 'schedule_for_result', return_value=None), \
         patch.object(saved._api.object_store, 'get_object_bytes', return_value=raw), \
         patch.object(saved._api, '_previsit_range', return_value=(current, [provider_issue])), \
         patch.object(saved, 'patient_plan_applies', return_value=True), \
         patch.object(saved, '_payer_plan_pricing_source', return_value={}):
        saved._reprice_saved_new_network(result, case, 'synthetic-practice',
                                        {'id': 'route', 'display_name': 'Blue Cross Blue Shield Tx'})
    assert result['price_range'] == current
    assert result['issues'] == ['Verify the visit referral requirement.']
    assert result['benefits']['deductible_remaining_cents'] == 100000
    assert result['benefits']['oop_remaining_cents'] == 78417
    assert result['benefits']['coinsurance_percent'] == '15.00'
    assert result['benefits']['review_reasons'] == ["Confirm the plan's referral requirement and, if required, that a referral is on file."]


def test_cigna_calculated_share_defers_deductible_and_coinsurance_collection():
    result = scenario(22910)
    result['payer'] = 'Cigna'
    result.pop('collection_policy')
    line = result['price_range']['lines'][0]
    line.update(rate_resolution={'status': 'RESOLVED'}, allowed_basis='clinic_contract',
                allowed_cents=22910, unit_allowed_cents=22910)
    result['price_range'].update(allowed_min_cents=22910, allowed_max_cents=22910)
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] is None
    assert guidance['basis'] == 'missing_collection_inputs'
    assert guidance['services'][0]['patient_cents'] is None


def test_cigna_ppo_single_office_quote_uses_refundable_clinic_reference_only_for_matching_case():
    result = scenario()
    result.pop('collection_policy')
    result.update(payer='Cigna', service_date='2026-11-12', checked_at='2026-11-11T12:00:00Z',
        nmct_bcbstx_refundable_advance_enabled=True,
        plan_details={'stedi': {'names': ['PPO']}},
        network_evidence={'decision': 'lacking_applicable_network_evidence'},
        appointment_context={'place_of_service': '11'},
        cpt_authorization={'pos': '11', 'network': 'unknown', 'patient_binding': 'synthetic-current-binding'},
        selected_ids=['office'], codes=[{'id': 'office', 'code': '99203', 'units': 1, 'modifiers': []}],
        temporary_rate_reference={'complete': True, 'source': 'BCBS Texas clinic schedule',
            'lines': [{'id': 'office', 'code': '99203', 'units': 1, 'modifiers': [],
                       'unit_reference_cents': 12345, 'source_reference': 'library:synthetic-fee'}]})
    result['benefits'].update(network_status='unknown', network_source='clinic_library_absent',
        service_date_matches=True, deductible_remaining_cents=90000, oop_remaining_cents=210000,
        reported_options=[
            {'kind': 'deductible', 'service_type_code': '30', 'coverage_level': 'INDIVIDUAL',
             'network': 'IN_NETWORK', 'plan_association': 'medical', 'plan_index': 0,
             'time_period': 'REMAINING', 'amount_cents': 90000},
            {'kind': 'deductible', 'service_type_code': '30', 'coverage_level': 'FAMILY',
             'network': 'IN_NETWORK', 'plan_association': 'medical', 'plan_index': 0,
             'time_period': 'REMAINING', 'amount_cents': 30000},
            {'kind': 'coinsurance', 'service_type_code': '98', 'coverage_level': 'INDIVIDUAL',
             'network': 'IN_NETWORK', 'plan_association': 'unassigned', 'plan_index': 0,
             'percent': '20.0'},
            {'kind': 'out_of_pocket', 'service_type_code': '30', 'coverage_level': 'INDIVIDUAL',
             'network': 'IN_NETWORK', 'plan_association': 'medical', 'plan_index': 0,
             'time_period': 'REMAINING', 'amount_cents': 210000},
            {'kind': 'out_of_pocket', 'service_type_code': '30', 'coverage_level': 'FAMILY',
             'network': 'IN_NETWORK', 'plan_association': 'medical', 'plan_index': 0,
             'time_period': 'REMAINING', 'amount_cents': 350000},
        ])
    result['price_range'].update(complete=False, patient_min_cents=None, patient_max_cents=None)
    line = result['price_range']['lines'][0]
    line.update(calculation=None, allowed_cents=None, modifiers=[],
        rate_resolution={'status': 'RATE_UNAVAILABLE'})
    line['benefits'].update(network_status='unknown', copay_cents=None,
        deductible_remaining_cents=90000, oop_remaining_cents=210000,
        coinsurance_percent='20.0', deductible_applies=None)
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 12345
    assert guidance['collection_rule']['mode'] == 'cigna_ppo_deductible_quote'
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 12345
    assert 'refundable Cigna PPO office quote' in amount_explanation.build(result, guidance)['sentence']
    assert collection_guidance.build(result, {'payments': {'reference': 'synthetic-receipt',
        'amount_cents': 2000}})['amount_cents'] == 10345
    lower_fee = deepcopy(result)
    lower_fee['temporary_rate_reference']['lines'][0]['unit_reference_cents'] = 10117
    assert collection_guidance.build(lower_fee)['amount_cents'] == 10117
    attested = deepcopy(lower_fee)
    attested['benefits'].update(network_status='in_network', network_source='clinic_attested_cigna_ppo')
    attested['cpt_authorization']['network'] = 'in_network'
    assert collection_guidance.build(attested)['amount_cents'] == 10117
    assert 'clinic reports this provider in network' in amount_explanation.build(
        attested, collection_guidance.build(attested))['sentence']
    for mutation in (
        lambda value: value.update(payer='Aetna'),
        lambda value: value['plan_details']['stedi'].update(names=['Open Access Plus']),
        lambda value: value['benefits'].update(network_status='out_of_network'),
        lambda value: value['benefits'].update(has_secondary=True),
        lambda value: value['benefits']['reported_options'][1].update(amount_cents=10000),
        lambda value: value['benefits']['reported_options'][3].update(amount_cents=10000),
        lambda value: value['benefits']['reported_options'].append({
            'kind': 'coinsurance', 'service_type_code': '98', 'coverage_level': 'INDIVIDUAL',
            'network': 'IN_NETWORK', 'plan_association': 'unassigned', 'plan_index': 0,
            'percent': '30.0'}),
        lambda value: value['benefits']['reported_options'].append({
            'kind': 'copay', 'service_type_code': '98', 'coverage_level': 'INDIVIDUAL',
            'network': 'IN_NETWORK', 'plan_association': 'unassigned', 'plan_index': 0,
            'amount_cents': 2500}),
        lambda value: value['benefits']['reported_options'][2].update(plan_index=1),
        lambda value: value['price_range']['lines'][0]['benefits'].update(copay_cents=2500),
        lambda value: value['temporary_rate_reference']['lines'][0].update(code='99204'),
        lambda value: value['cpt_authorization'].update(patient_binding='other-binding'),
        lambda value: value['codes'].append({'id': 'extra', 'code': '95886', 'units': 1}),
    ):
        blocked = deepcopy(result)
        mutation(blocked)
        assert collection_guidance.build(blocked)['amount_cents'] is None


def test_approved_bluecard_family_office_deposit_uses_scoped_fee_and_refunds_excess():
    result = scenario()
    result.update(payer='Blue Cross Blue Shield Tx', service_date='2026-11-19',
        stedi_payer={'id': 'QDTRP'}, plan_details={'stedi': {'verification_payer': {
            'payer_id': 'synthetic-home-blue', 'evidence_path': 'synthetic:verification'}}},
        selected_ids=['office'], codes=[{'id': 'office', 'code': '99203', 'units': 1, 'modifiers': []}],
        cpt_authorization={'state': 'complete', 'pos': '11', 'network': 'in_network',
                           'patient_binding': 'synthetic-current-binding'},
        temporary_rate_reference={'complete': True, 'source': 'NMCT Clinical Library Blue Cross fee schedule',
            'lines': [{'id': 'office', 'code': '99203', 'units': 1, 'modifiers': [],
                       'unit_reference_cents': 12345, 'source_reference': 'library:synthetic-fee'}]})
    result['collection_policy'] = {**ADVANCE_POLICY, 'allow_bluecard_office_refundable_deposit': False}
    result['benefits'].update(service_date_matches=True, oop_remaining_cents=50000,
        reported_options=[
            {'kind': 'deductible', 'service_type_code': '30', 'coverage_level': 'FAMILY',
             'network': 'IN_NETWORK', 'plan_association': 'medical', 'plan_index': 0,
             'time_period': 'REMAINING', 'amount_cents': 300000},
            {'kind': 'coinsurance', 'service_type_code': '98', 'coverage_level': 'INDIVIDUAL',
             'network': 'IN_NETWORK', 'plan_association': 'medical', 'plan_index': 0,
             'percent': '20.0', 'payer_note': 'BENEFITCLASS-SPECIALIST'},
            {'kind': 'copay', 'service_type_code': '98', 'coverage_level': 'INDIVIDUAL',
             'network': 'IN_NETWORK', 'plan_association': 'medical', 'plan_index': 0,
             'amount_cents': 0, 'payer_note': ''},
            {'kind': 'out_of_pocket', 'service_type_code': '30', 'coverage_level': 'INDIVIDUAL',
             'network': 'IN_NETWORK', 'plan_association': 'medical', 'plan_index': 0,
             'time_period': 'REMAINING', 'amount_cents': 50000},
            {'kind': 'deductible', 'service_type_code': '98', 'coverage_level': 'INDIVIDUAL',
             'network': 'IN_NETWORK', 'plan_association': 'medical', 'plan_index': 0,
             'amount_cents': 0, 'payer_note': 'BENEFITCLASS-NUTRITIONAL THERAPY DEDUCTIBLE DOES NOT APPLY'},
        ])
    result['price_range'].update(complete=False, patient_min_cents=None, patient_max_cents=None)
    line = result['price_range']['lines'][0]
    line.update(calculation=None, allowed_cents=None, rate_resolution={'status': 'RATE_UNAVAILABLE'}, modifiers=[])
    line['benefits'].update(network_status='in_network', copay_cents=None,
                           coinsurance_percent=None, deductible_applies=False)
    assert collection_guidance.build(result)['amount_cents'] is None
    result['collection_policy']['allow_bluecard_office_refundable_deposit'] = True
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 12345
    assert guidance['basis'] == 'bcbstx_refundable_advance'
    assert guidance['collection_rule']['mode'] == 'bluecard_family_office_refundable_deposit'
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 12345
    assert collection_guidance.build(result, {'payments': {'reference': 'synthetic-receipt',
        'amount_cents': 2000}})['amount_cents'] == 10345
    for mutation in (
        lambda value: value['benefits']['reported_options'].append({
            'kind': 'copay', 'service_type_code': '98', 'network': 'IN_NETWORK',
            'plan_association': 'medical', 'plan_index': 0, 'amount_cents': 3500}),
        lambda value: value['benefits']['reported_options'].append({
            'kind': 'deductible', 'service_type_code': '98', 'network': 'IN_NETWORK',
            'plan_association': 'medical', 'plan_index': 0,
            'payer_note': 'BENEFITCLASS-SPECIALIST DEDUCTIBLE DOES NOT APPLY'}),
        lambda value: value['cpt_authorization'].update(patient_binding='other-binding'),
        lambda value: value['temporary_rate_reference']['lines'][0].update(code='99204'),
        lambda value: value['benefits'].update(has_secondary=True),
        lambda value: value['plan_details']['stedi'].pop('verification_payer'),
    ):
        blocked = deepcopy(result)
        mutation(blocked)
        assert collection_guidance.build(blocked)['amount_cents'] is None


def test_blue_ppo_family_only_office_quote_collects_deductible_first_without_staff_lookup():
    result = scenario()
    result.pop('collection_policy')
    result.update(payer='Blue Cross Blue Shield Tx', service_date='2026-11-12',
        nmct_bcbstx_refundable_advance_enabled=True,
        checked_at='2026-11-11T15:44:00Z', stedi_payer={'id': 'QDTRP'},
        cpt_authorization={'state': 'indeterminate', 'pos': '11', 'network': 'in_network',
                           'patient_binding': 'synthetic-current-binding'},
        plan_details={'stedi': {'names': ['PREFERRED PROVIDER OPTION MEDICAL']}},
        selected_ids=['office'], codes=[{'id': 'office', 'code': '99203', 'units': 1, 'modifiers': []}],
        temporary_rate_reference={'complete': True, 'source': 'NMCT Clinical Library Blue Cross fee schedule',
            'lines': [{'id': 'office', 'code': '99203', 'units': 1, 'modifiers': [],
                       'unit_reference_cents': 12345, 'source_reference': 'library:synthetic-fee'}]})
    result['benefits'].update(service_date_matches=True, reported_options=[
        {'kind': 'deductible', 'service_type_code': '30', 'coverage_level': 'FAMILY',
         'network': 'IN_NETWORK', 'plan_association': 'medical', 'plan_index': 0,
         'time_period': 'REMAINING', 'amount_cents': 300000},
        {'kind': 'coinsurance', 'service_type_code': '98', 'coverage_level': 'INDIVIDUAL',
         'network': 'IN_NETWORK', 'plan_association': 'medical', 'plan_index': 0,
         'percent': '20.0', 'payer_note': 'BENEFITCLASS-SPECIALIST'},
        {'kind': 'out_of_pocket', 'service_type_code': '30', 'coverage_level': 'FAMILY',
         'network': 'IN_NETWORK', 'plan_association': 'medical', 'plan_index': 0,
         'time_period': 'REMAINING', 'amount_cents': 500000},
    ])
    result['price_range'].update(complete=False, patient_min_cents=None, patient_max_cents=None)
    line = result['price_range']['lines'][0]
    line.update(calculation=None, allowed_cents=None, modifiers=[],
        rate_resolution={'status': 'RATE_UNAVAILABLE'})
    line['benefits'].update(network_status='in_network', copay_cents=None,
        deductible_remaining_cents=None, oop_remaining_cents=None,
        coinsurance_percent='20.0', deductible_applies=None)
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 12345
    assert guidance['basis'] == 'bcbstx_refundable_advance'
    assert guidance['collection_rule']['mode'] == 'blue_ppo_family_deductible_quote'
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 12345
    assert collection_guidance.build(result, {'payments': {'reference': 'synthetic-receipt',
        'amount_cents': 2000}})['amount_cents'] == 10345
    similar = deepcopy(result)
    for row in [similar['codes'][0], similar['price_range']['lines'][0],
                similar['temporary_rate_reference']['lines'][0]]:
        row['code'] = '99204'
    assert collection_guidance.build(similar)['amount_cents'] == 12345
    partial = deepcopy(result)
    partial['benefits']['reported_options'][0]['amount_cents'] = 5000
    assert collection_guidance.build(partial)['amount_cents'] == 6469
    capped = deepcopy(result)
    capped['benefits']['reported_options'][2]['amount_cents'] = 6000
    assert collection_guidance.build(capped)['amount_cents'] == 6000
    deferred = deepcopy(result)
    deferred['collection_policy'] = {**ADVANCE_POLICY, 'mode': 'defer_to_claim'}
    assert collection_guidance.build(deferred)['amount_cents'] == 0
    for mutation in (
        lambda value: value['benefits'].update(has_secondary=True),
        lambda value: value['benefits'].update(service_date_matches=False),
        lambda value: value['price_range']['lines'][0]['benefits'].update(copay_cents=3500),
        lambda value: value['price_range']['lines'][0]['benefits'].update(deductible_applies=False),
        lambda value: value['temporary_rate_reference']['lines'][0].update(code='99205'),
        lambda value: value['cpt_authorization'].update(pos='02'),
        lambda value: value['cpt_authorization'].update(patient_binding='another-policy'),
        lambda value: value['benefits']['reported_options'].append({
            'kind': 'out_of_pocket', 'service_type_code': '30', 'coverage_level': 'INDIVIDUAL',
            'network': 'IN_NETWORK', 'plan_association': 'medical', 'plan_index': 0,
            'time_period': 'REMAINING', 'amount_cents': 0}),
    ):
        blocked = deepcopy(result)
        mutation(blocked)
        assert collection_guidance.build(blocked)['amount_cents'] is None


def test_blue_ppo_family_only_emg_quote_prices_every_selected_unit():
    result = scenario()
    result.pop('collection_policy')
    result.update(payer='Blue Cross Blue Shield Tx', service_date='2026-11-12',
        nmct_bcbstx_refundable_advance_enabled=True, stedi_payer={'id': 'QDTRP'},
        cpt_authorization={'state': 'complete', 'pos': '11', 'network': 'in_network',
                           'patient_binding': 'synthetic-current-binding'},
        plan_details={'stedi': {'names': ['PREFERRED PROVIDER OPTION MEDICAL']}},
        selected_ids=['ncs', 'emg'],
        codes=[{'id': 'ncs', 'code': '95908', 'units': 1, 'modifiers': []},
               {'id': 'emg', 'code': '95886', 'units': 2, 'modifiers': []}],
        temporary_rate_reference={'complete': True, 'lines': [
            {'id': 'ncs', 'code': '95908', 'units': 1, 'modifiers': [],
             'unit_reference_cents': 10511, 'source_reference': 'library:synthetic-ncs'},
            {'id': 'emg', 'code': '95886', 'units': 2, 'modifiers': [],
             'unit_reference_cents': 8918, 'source_reference': 'library:synthetic-emg'}]})
    options = [
        {'kind': 'deductible', 'service_type_code': '30', 'coverage_level': 'FAMILY',
         'network': 'IN_NETWORK', 'plan_association': 'medical', 'plan_index': 0,
         'time_period': 'REMAINING', 'amount_cents': 373975},
        {'kind': 'out_of_pocket', 'service_type_code': '30', 'coverage_level': 'FAMILY',
         'network': 'IN_NETWORK', 'plan_association': 'medical', 'plan_index': 0,
         'time_period': 'REMAINING', 'amount_cents': 658975},
        *[{'kind': 'coinsurance', 'service_type_code': '73', 'procedure_code': code,
           'coverage_level': 'INDIVIDUAL', 'network': 'IN_NETWORK',
           'plan_association': 'medical', 'plan_index': 0, 'percent': '20.0'}
          for code in ('95908', '95886')]]
    result['benefits'].update(service_date_matches=True, reported_options=options)
    result['price_range'].update(complete=False, patient_min_cents=None,
                                 patient_max_cents=None, lines=[])
    for code in result['codes']:
        result['price_range']['lines'].append({**code, 'calculation': None,
            'allowed_cents': None, 'rate_resolution': {'status': 'RATE_UNAVAILABLE'},
            'benefits': {'active': True, 'network_status': 'in_network',
                         'coinsurance_percent': '20.0', 'copay_cents': None,
                         'deductible_remaining_cents': None, 'oop_remaining_cents': None,
                         'deductible_applies': None, 'reported_options': options}})
    guidance = collection_guidance.build(result)
    assert guidance['collection_rule']['mode'] == 'blue_ppo_family_deductible_quote'
    assert guidance['amount_cents'] == 28347
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 28347
    assert collection_guidance.build(result, {'payments': {'reference': 'synthetic-receipt',
        'amount_cents': 2000}})['amount_cents'] == 26347
    no_inquiry = deepcopy(result)
    no_inquiry['cpt_authorization'] = {}
    no_inquiry['appointment_context'] = {'place_of_service': '11'}
    no_inquiry['benefits']['service_date_matches'] = None
    assert collection_guidance.build(no_inquiry)['amount_cents'] == 28347
    with_office = deepcopy(result)
    with_office['codes'].append({'id': 'office', 'code': '99203', 'units': 1, 'modifiers': []})
    with_office['selected_ids'].append('office')
    with_office['price_range']['lines'].append({
        **with_office['codes'][-1], 'calculation': None, 'allowed_cents': None,
        'rate_resolution': {'status': 'RATE_UNAVAILABLE'},
        'benefits': {**result['price_range']['lines'][0]['benefits']}})
    with_office['temporary_rate_reference']['lines'].append({
        'id': 'office', 'code': '99203', 'units': 1, 'modifiers': [],
        'unit_reference_cents': 10117, 'source_reference': 'library:synthetic-office'})
    with_office['benefits']['reported_options'].append({
        'kind': 'coinsurance', 'service_type_code': '98', 'coverage_level': 'INDIVIDUAL',
        'network': 'IN_NETWORK', 'plan_association': 'medical', 'plan_index': 0,
        'percent': '20.0', 'payer_note': 'BENEFITCLASS-SPECIALIST'})
    assert collection_guidance.build(with_office)['amount_cents'] == 38464
    for mutation in (
        lambda value: value['temporary_rate_reference']['lines'].pop(),
        lambda value: value['benefits']['reported_options'].append({
            'kind': 'out_of_pocket', 'service_type_code': '30', 'coverage_level': 'INDIVIDUAL',
            'network': 'IN_NETWORK', 'plan_association': 'medical', 'plan_index': 0,
            'time_period': 'REMAINING', 'amount_cents': 0}),
        lambda value: value['benefits']['reported_options'].append({
            'kind': 'copay', 'service_type_code': '73', 'procedure_code': '95886',
            'network': 'IN_NETWORK', 'plan_association': 'medical', 'plan_index': 0,
            'amount_cents': 2000}),
        lambda value: value['price_range']['lines'][1]['benefits'].update(
            coinsurance_percent='30.0'),
        lambda value: value['appointment_context'].update(place_of_service='02'),
    ):
        blocked = deepcopy(no_inquiry)
        mutation(blocked)
        assert collection_guidance.build(blocked)['amount_cents'] is None


def test_trs_hd_office_missing_accumulators_uses_refundable_fee_deposit():
    result = scenario()
    result.pop('collection_policy')
    result.update(payer='Blue Cross Blue Shield Tx', service_date='2026-11-11',
        insurance_details={'member_id': 'T2S000000000'},
        plan_details={'stedi': {'names': ['PREFERRED PROVIDER OPTION MEDICAL'],
                                'group_number': '385000'}})
    result['benefits'].update(service_date_matches=True, deductible_annual_cents=340000,
        oop_annual_cents=830000)
    result['price_range'].update(complete=False, patient_min_cents=None, patient_max_cents=None,
        allowed_min_cents=10117, allowed_max_cents=10117)
    result['price_range']['lines'][0].update(calculation=None, allowed_cents=10117,
        allowed_basis='clinic_contract', rate_resolution={'status': 'RESOLVED'})
    result['price_range']['lines'][0]['benefits'].update(copay_cents=None,
        deductible_applies=None, deductible_remaining_cents=None, coinsurance_percent='30')
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 10117
    assert guidance['basis'] == 'bcbstx_refundable_advance'
    assert guidance['collection_rule']['mode'] == 'trs_hd_office_refundable_deposit'
    assert guidance['services'][0]['patient_cents'] is None
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 10117
    assert 'not returned' in amount_explanation.build(result, guidance)['sentence']
    assert collection_guidance.build(result, {'payments': {'reference': 'synthetic-receipt',
        'amount_cents': 2000}})['amount_cents'] == 8117
    other_plan = deepcopy(result)
    other_plan['plan_details']['stedi']['names'] = ['UNRELATED PLAN']
    assert collection_guidance.build(other_plan)['amount_cents'] is None
    other_group = deepcopy(result)
    other_group['plan_details']['stedi']['group_number'] = 'other'
    assert collection_guidance.build(other_group)['amount_cents'] is None
    returned_copay = deepcopy(result)
    returned_copay['price_range']['lines'][0]['benefits']['copay_cents'] = 3000
    assert (collection_guidance.build(returned_copay).get('collection_rule') or {}).get('mode') != 'trs_hd_office_refundable_deposit'
    returned_balance = deepcopy(result)
    returned_balance['price_range']['lines'][0]['benefits']['oop_remaining_cents'] = 10000
    assert (collection_guidance.build(returned_balance).get('collection_rule') or {}).get('mode') != 'trs_hd_office_refundable_deposit'
    result['benefits']['active'] = False
    assert collection_guidance.build(result)['amount_cents'] is None


def test_blue_advantage_hmo_office_collects_capped_refundable_advance():
    result = scenario()
    result.pop('collection_policy')
    result.update(payer='Blue Cross Blue Shield Tx', stedi_payer={'id': 'QDTRP'},
        service_date='2026-11-18', checked_at='2026-11-17T12:00:00Z',
        nmct_bcbstx_refundable_advance_enabled=True,
        plan_details={'stedi': {'names': ['Blue Advantage HMO']}},
        appointment_context={'place_of_service': '11'},
        codes=[{'id': 'office', 'code': '99203', 'units': 1, 'modifiers': []}],
        selected_ids=['office'],
        temporary_rate_reference={'complete': True, 'source': 'BCBS Texas clinic schedule',
            'lines': [{'id': 'office', 'code': '99203', 'units': 1, 'modifiers': [],
                       'unit_reference_cents': 10117, 'source_reference': 'library:synthetic-blue'}]})
    result['benefits'].update(identity=result['identity'], network_source='clinic_group_agreement',
        service_date_matches=True, deductible_remaining_cents=0, oop_remaining_cents=2348,
        deductible_id='deductible-30', oop_id='oop-30', reported_options=[
            {'id': 'deductible-30', 'kind': 'deductible', 'service_type_code': '30',
             'coverage_level': 'INDIVIDUAL', 'network': 'IN_NETWORK',
             'time_period': 'REMAINING', 'amount_cents': 0, 'plan_association': 'medical', 'plan_index': 0},
            {'id': 'oop-30', 'kind': 'out_of_pocket', 'service_type_code': '30',
             'coverage_level': 'INDIVIDUAL', 'network': 'IN_NETWORK',
             'time_period': 'REMAINING', 'amount_cents': 2348, 'plan_association': 'medical', 'plan_index': 0},
            {'id': 'office-98', 'kind': 'coinsurance', 'service_type_code': '98',
             'coverage_level': 'INDIVIDUAL', 'network': 'IN_NETWORK',
             'percent': '50', 'plan_association': 'medical', 'plan_index': 0}])
    result['price_range'].update(complete=False, patient_min_cents=None, patient_max_cents=None)
    result['price_range']['lines'][0].update(calculation=None, modifiers=[], allowed_cents=None,
        rate_resolution={'status': 'RATE_UNAVAILABLE'})
    result['price_range']['lines'][0]['benefits'].update(network_status='in_network',
        service_date_matches=True, copay_cents=None, coinsurance_percent='50',
        coinsurance_id='office-98', deductible_remaining_cents=0, oop_remaining_cents=2348)
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 2348
    assert guidance['collection_rule']['mode'] == 'blue_advantage_hmo_oop_deposit'
    assert guidance['reference_total_cents'] == 2348
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 2348
    assert 'refundable Blue Advantage HMO office advance' in amount_explanation.build(result, guidance)['sentence']
    assert collection_guidance.build(result, {'payments': {'reference': 'synthetic-receipt',
        'amount_cents': 500}})['amount_cents'] == 1848
    raw = {'plans': [{'name': 'Blue Advantage HMO', 'benefits': {
        'statuses': [{'status': 'ACTIVE', 'service': {'system': 'STC', 'value': '30'}}],
        'deductible': [{'amount': '0', 'timePeriod': 'REMAINING', 'coverageLevel': 'INDIVIDUAL',
            'network': {'indicator': 'IN_NETWORK'}, 'service': {'system': 'STC', 'value': '30'}}],
        'outOfPocket': [{'amount': '23.48', 'timePeriod': 'REMAINING', 'coverageLevel': 'INDIVIDUAL',
            'network': {'indicator': 'IN_NETWORK'}, 'service': {'system': 'STC', 'value': '30'}}],
        'coInsurance': [{'percent': '0.5', 'coverageLevel': 'INDIVIDUAL',
            'network': {'indicator': 'IN_NETWORK'}, 'service': {'system': 'STC', 'value': '98'}}]}}]}
    normalized = commercial.normalize_stedi_271(raw, '98', True)
    from_stedi = deepcopy(result)
    from_stedi['benefits'].update(normalized, identity=result['identity'],
        network_source='clinic_group_agreement')
    from_stedi['price_range']['lines'][0]['benefits'].update(normalized)
    assert collection_guidance.build(from_stedi)['amount_cents'] == 2348
    for mutation in (
        lambda value: value['plan_details']['stedi'].update(names=['Blue Choice PPO']),
        lambda value: value['benefits'].update(oop_remaining_cents=None),
        lambda value: value['benefits'].update(oop_remaining_conflict_ids=['other-oop']),
        lambda value: value['benefits'].update(network_status='unknown'),
        lambda value: value['price_range']['lines'][0]['benefits'].update(coinsurance_percent='40'),
        lambda value: value['temporary_rate_reference']['lines'][0].update(unit_reference_cents=4000),
    ):
        blocked = deepcopy(result)
        mutation(blocked)
        assert collection_guidance.build(blocked)['amount_cents'] is None


def test_cigna_no_financial_terms_uses_refundable_bcbstx_reference_advance():
    result = scenario()
    result.pop('collection_policy')
    result.update(payer='Cigna', checked_at='2026-11-07T12:00:00Z',
        nmct_bcbstx_refundable_advance_enabled=True, service_selection_status='preview',
        codes=[{'id': 'office', 'code': '99213', 'units': 1, 'modifiers': []}],
        service_plan={'recommended_ids': ['office']},
        temporary_rate_reference={'complete': True, 'source': 'BCBS Texas clinic schedule',
            'lines': [{'id': 'office', 'code': '99213', 'units': 1, 'modifiers': [],
                       'unit_reference_cents': 7615, 'source_reference': 'library:synthetic-bcbstx'}]})
    result['benefits'].update(network_status='unknown', network_source=None)
    result['price_range'].update(complete=False, patient_min_cents=None, patient_max_cents=None)
    result['price_range']['lines'][0].update(code='99213', calculation=None,
        allowed_cents=None, rate_resolution={'status': 'RATE_UNAVAILABLE'})
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 7615
    assert guidance['basis'] == 'bcbstx_refundable_advance'
    assert 'refundable' in guidance['patient_message'].lower()
    summary = encounter_summary.build({**result, 'collection_guidance': guidance})
    assert summary['collect_today_cents'] == 7615
    assert summary['estimated_total_patient_min_cents'] is None
    assert collection_guidance.build(result, {'payments': {'reference': 'synthetic-receipt',
        'amount_cents': 2000}})['amount_cents'] == 5615
    result['benefits']['copay_cents'] = 0
    assert collection_guidance.build(result)['amount_cents'] is None
    result['benefits'].pop('copay_cents')
    result['card_check'] = {'cigna_card_reference': {'tier1_specialist_copay_cents': 3500}}
    assert collection_guidance.build(result)['amount_cents'] is None
    result.pop('card_check')
    for row in (result['codes'][0], result['price_range']['lines'][0],
                result['temporary_rate_reference']['lines'][0]):
        row['code'] = '99214'
    result['temporary_rate_reference']['lines'][0]['unit_reference_cents'] = 11156
    assert collection_guidance.build(result)['amount_cents'] == 11156
    result['benefits']['reported_options'] = [{'kind': 'copay', 'amount_cents': 3500}]
    assert collection_guidance.build(result)['basis'] != 'bcbstx_refundable_advance'
    result['benefits'].pop('reported_options')
    result['payment_mode'] = 'cash'
    assert collection_guidance.build(result)['basis'] != 'bcbstx_refundable_advance'
    result.pop('payment_mode')
    result['payer'] = 'Blue Cross Blue Shield Tx'
    assert collection_guidance.build(result)['basis'] != 'bcbstx_refundable_advance'


def test_cigna_office_copay_uses_approved_policy_without_estimate_document():
    result = scenario(4000)
    result['payer'] = 'Cigna'
    result['price_range']['lines'][0]['benefits'].update(
        copay_cents=4000, copay_period='VISIT', coinsurance_percent='0',
        deductible_applies=False, oop_remaining_cents=10000)
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 4000
    assert guidance['basis'] == 'office_copay'
    result.pop('collection_policy')
    assert collection_guidance.build(result)['amount_cents'] is None


def test_one_diagnostic_day_copay_is_a_partial_advance_when_full_share_is_unknown():
    result = scenario()
    result['price_range'] = {'complete': False, 'mode': 'services', 'lines': []}
    for code, allowed in (('95908', 10511), ('95886', 17836)):
        result['price_range']['lines'].append({
            'id': code, 'code': code, 'units': 1 if code == '95908' else 2,
            'allowed_cents': allowed, 'allowed_basis': 'clinic_contract',
            'rate_resolution': {'status': 'RESOLVED'},
            'benefits': {'active': True, 'network_status': 'in_network',
                'copay_cents': 2000, 'copay_period': 'DAY', 'copay_id': 'payer-row-1',
                'coinsurance_percent': '0', 'deductible_remaining_cents': None,
                'oop_remaining_cents': None,
                'reported_options': [{'id': 'payer-row-1', 'kind': 'copay',
                    'service_type_code': '98', 'amount_cents': 2000,
                    'payer_note': 'DIAGNOSTIC MEDICAL PROCEDURE - PROFESSIONAL'}],
                'requirements': {kind: {'required': 'unknown', 'cleared': False}
                    for kind in ('referral', 'authorization')}}})
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 2000
    assert guidance['basis'] == 'diagnostic_day_copay'
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['estimated_total_patient_min_cents'] is None
    nmct = deepcopy(result)
    nmct['price_range']['copay_application'] = 'nmct_visit'
    for line in nmct['price_range']['lines']:
        line['benefits']['copay_period'] = ''
    visit_guidance = collection_guidance.build(nmct)
    assert visit_guidance['amount_cents'] == 2000
    assert 'visit' in visit_guidance['assumptions'][-1]
    annual = deepcopy(nmct)
    for line in annual['price_range']['lines']:
        line['benefits']['copay_period'] = 'CALENDAR_YEAR'
    assert collection_guidance.build(annual)['amount_cents'] is None
    result.pop('collection_policy')
    pending = collection_guidance.build(result)
    assert pending['amount_cents'] is None
    assert pending['diagnostic_copay_reference_cents'] == 2000
    assert pending['positive_advance_policy_missing'] is True
    result['price_range']['lines'][1]['benefits']['copay_id'] = 'different-row'
    assert collection_guidance.build(result).get('diagnostic_copay_reference_cents') is None
    result['price_range']['lines'][1]['benefits']['copay_id'] = 'payer-row-1'
    result['price_range']['lines'][0]['benefits']['reported_options'][0]['payer_note'] = 'SLEEP STUDY - PROFESSIONAL'
    assert collection_guidance.build(result).get('diagnostic_copay_reference_cents') is None
    result['price_range']['lines'].append({'id': 'retired', 'code': '95900', 'units': 1,
        'allowed_cents': None, 'benefits': result['price_range']['lines'][1]['benefits']})
    assert collection_guidance.build(result).get('diagnostic_copay_reference_cents') is None


@pytest.mark.parametrize('result', [{}, {'eligibility_failure': {'title': 'Timeout'}},
    {'benefits': {'active': False}}, {'benefits': {'active': True, 'network_status': 'out_of_network'}},
    {'benefits': {'active': True}, 'price_range': {'lines': [], 'mode': 'options'}}])
def test_missing_evidence_requires_action_without_authorizing_deferred_billing(result):
    value = collection_guidance.build(result)
    assert value['amount_cents'] is None and value['status'] == 'action_required'
    assert value['basis'] == 'missing_collection_inputs'
    assert 'estimate is not available yet' in value['patient_message']
    assert 'No insurance advance is collected' not in value['patient_message']


def test_approved_clinic_policy_gives_zero_advance_without_zero_patient_liability():
    result = {'payer': 'United Healthcare', 'payment_mode': 'insurance',
              'collection_policy': {'mode': 'defer_to_claim', 'reference': 'clinic policy 2026',
                                    'approved_by': 'administrator', 'approved_at': '2026-10-15T12:00:00Z'},
              'benefits': {'active': True, 'network_status': 'unknown'},
              'recovery': {'reason_code': 'multiple_active_policies'},
              'price_range': {'complete': False, 'lines': [{'code': '99203', 'calculation': None,
                              'benefits': {'copay_cents': 0}}]}}
    value = collection_guidance.build(result)
    assert value['amount_cents'] == 0
    assert value['status'] == 'zero_advance' and value['basis'] == 'claim_after_service'
    assert value['services'][0]['patient_cents'] is None
    assert 'Submit the insurance claim' in value['patient_message']
    assert collection_guidance.build({**result, 'collection_policy': {}})['amount_cents'] is None


def test_unresolved_coverage_explains_the_actual_recovery_step():
    result = {'benefits': {}, 'price_range': {'lines': []},
              'eligibility_failure': {'kind': 'coverage_identity_missing', 'detail': 'eCW lacks policyholder details.'},
              'recovery': {'outcome': 'review_needed'}}
    value = collection_guidance.build(result)
    assert value['amount_cents'] is None
    assert 'policy selection' in value['reason']
    result.pop('recovery')
    assert 'eCW lacks policyholder details.' in collection_guidance.build(result)['reason']


def test_secondary_coverage_retains_provider_enrollment_blocker():
    result = {'benefits': {'has_secondary': True}, 'eligibility_failure': {'kind': 'provider_enrollment'}}
    value = collection_guidance.build(result)
    assert value['amount_cents'] is None
    assert 'coordinate benefits' in value['reason']
    assert 'provider enrollment' in value['reason']


def test_failed_enrollment_lookup_does_not_claim_missing_enrollment():
    result = {'payer': 'United Healthcare', 'benefits': {}, 'price_range': {'lines': []},
              'eligibility_failure': {'kind': 'provider_enrollment',
                                      'reason_code': 'enrollment_lookup_failed',
                                      'detail': 'The provider enrollment status could not be read. Retry the enrollment lookup before eligibility.'}}
    guidance = collection_guidance.build(result)
    assert 'could not read' in guidance['reason']
    assert 'not verified' not in guidance['reason']
    explanation = amount_explanation.build(result, guidance)
    assert 'could not read' in explanation['sentence']
    assert 'retry the Stedi enrollment lookup' in explanation['sentence']
    assert 'not enrolled' not in explanation['sentence']
    assert 'complete the required Stedi provider enrollment' not in explanation['sentence']


@pytest.mark.parametrize('reason_code,cause,action', [
    ('enrollment_missing', 'returned no eligibility enrollment', 'enroll this provider NPI'),
    ('enrollment_rejected', 'enrollment was rejected', 'review the rejection'),
    ('enrollment_pending', 'enrollment is pending', 'check the enrollment status'),
])
def test_enrollment_status_gives_its_own_action(reason_code, cause, action):
    result = {'payer': 'United Healthcare', 'benefits': {}, 'price_range': {'lines': []},
              'eligibility_failure': {'kind': 'provider_enrollment', 'reason_code': reason_code}}
    explanation = amount_explanation.build(result, collection_guidance.build(result))
    assert cause in explanation['sentence']
    assert action in explanation['sentence']
    assert 'not enrolled' not in explanation['sentence']


def test_family_only_accumulators_do_not_become_individual_collection():
    result = scenario()
    result['price_range']['complete'] = False
    result['benefits']['review_reasons'] = ['Confirm the remaining individual deductible that applies to this visit.']
    value = collection_guidance.build(result)
    assert value['amount_cents'] is None
    assert 'individual deductible' in value['reason']


def test_case_specific_amount_changes_and_payments_are_deducted_once():
    result = scenario()
    assert collection_guidance.build(result)['amount_cents'] == 3800
    assert collection_guidance.build(scenario(9123))['amount_cents'] == 9123
    assert collection_guidance.build(result, {'payments': {'reference': 'receipt', 'amount_cents': 800}})['amount_cents'] == 3000
    result['arrival_collection'] = {'amount_cents': 3000, 'payments_received_cents': 800}
    assert collection_guidance.build(result, {'payments': {'reference': 'receipt', 'amount_cents': 800}})['amount_cents'] == 3000


def test_unreadable_saved_payer_response_retains_terms_without_reusing_positive_collection():
    result = scenario()
    result['identity'] = {'status': 'matched', 'binding': 'synthetic-current-binding', 'match_version': 2}
    result['benefit_source'] = 'Stedi'
    result['benefits'] = saved_benefits_for_review(result['benefits'])
    assert result['benefits']['active'] is True
    assert result['benefits']['source_errors'][0]['kind'] == 'saved_raw_unavailable'
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] is None
    assert 'protected saved payer response could not be reopened' in guidance['reason']
    summary = encounter_summary.build({**result, 'collection_guidance': guidance})
    assert summary['collect_today_cents'] is None
    assert summary['estimated_total_patient_min_cents'] is None
    explanation = amount_explanation.build(result, guidance)
    assert explanation['reason_code'] == 'saved_payer_response_unavailable'
    assert 'rerun the payer check before collecting' in explanation['sentence']
    diagnosis = api._insurance_diagnosis({'previsit_context': {'source': {}}}, result, guidance)
    assert diagnosis['eligibilityStatus'] == 'PAYER_BENEFITS_RETURNED'
    assert 'SAVED_PAYER_RESPONSE_UNAVAILABLE' in diagnosis['reasonCodes']
    marker_only = deepcopy(result)
    marker_only['benefits']['source_errors'] = []
    marker_only['benefits']['review_reasons'] = []
    assert collection_guidance.build(marker_only)['amount_cents'] is None
    assert encounter_summary.build(marker_only)['estimated_total_patient_min_cents'] is None
    result['arrival_collection'] = {'amount_cents': 3800}
    assert collection_guidance.build(result)['amount_cents'] is None


def test_saved_collection_mismatch_is_not_returned_as_api_amount():
    result = scenario(2000)
    result['arrival_collection'] = {'amount_cents': 2500, 'payments_received_cents': 500}
    guidance = collection_guidance.build(result, {'payments': {'reference': 'synthetic-receipt',
                                                                'amount_cents': 500}})
    assert guidance['amount_cents'] is None
    assert guidance['basis'] == 'calculation_conflict'
    assert 'recorded payment' in guidance['reason']
    assert guidance['services'][0]['patient_cents'] is None
    summary = encounter_summary.build({**result, 'collection_guidance': guidance},
        {'payments': {'reference': 'synthetic-receipt', 'amount_cents': 500}})
    assert summary['collect_today_cents'] is None
    assert summary['integrity_error'] == 'collection_amount_mismatch'
    assert summary['estimated_total_patient_min_cents'] == 2000
    explanation = amount_explanation.build(result, guidance)
    assert explanation['reason_code'] == 'calculation_conflict'
    assert 'recorded payment' in explanation['sentence']

    result.pop('arrival_collection')
    result['price_range']['patient_min_cents'] = 3000
    result['price_range']['patient_max_cents'] = 3000
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] is None
    assert guidance['integrity_error'] == 'patient_total_mismatch'
    assert 'selected CPT calculations' in guidance['reason']


def test_incorrect_saved_coinsurance_formula_withholds_the_api_amount():
    result = scenario(3000)
    result['price_range']['lines'][0]['calculation'].update(
        copay_cents=0, deductible_cents=0, coinsurance_cents=3000,
        coinsurance_base_cents=10000, coinsurance_percent='20', oop_adjustment_cents=0)
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] is None
    assert guidance['status'] == 'action_required'
    assert guidance['basis'] == 'calculation_conflict'
    assert guidance['integrity_error'] == 'line_amount_mismatch'
    assert guidance['services'][0]['patient_cents'] is None


def test_missing_payer_identity_decision_cannot_reuse_a_positive_saved_amount():
    result = scenario()
    result.pop('identity')
    result['arrival_collection'] = {'amount_cents': 3800}
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] is None
    summary = encounter_summary.build({**result, 'collection_guidance': guidance})
    assert summary['collect_today_cents'] is None
    assert summary['estimated_total_patient_min_cents'] is None
    explanation = amount_explanation.build(result, guidance)
    assert explanation['reason_code'] == 'payer_identity_match_missing'
    assert 'compare the saved payer patient, subscriber and member ID with eCW' in explanation['sentence']


@pytest.mark.parametrize('status', ['matched', 'warning', 'reconciled'])
def test_legacy_name_decision_cannot_bind_member_money(status):
    result = scenario()
    result['identity'] = {'status': status, 'binding': 'legacy-binding'}
    assert collection_guidance.build(result)['amount_cents'] is None
    assert collection_guidance.build({**result, 'identity': {'status': status}})['amount_cents'] is None
    assert collection_guidance.build({**result, 'identity': {
        'status': status, 'binding': 'current-binding', 'match_version': 2}})['amount_cents'] == 3800


def test_only_current_ecw_patient_coverage_reference_can_match_without_hash():
    assert identity.patient_benefits_bound({'status': 'matched', 'match_version': 2,
        'binding': None, 'reconciliation_rule': 'ecw_patient_coverage_reference'})
    assert not identity.patient_benefits_bound({'status': 'matched', 'match_version': 2,
        'binding': None, 'reconciliation_rule': 'unknown'})


def test_legacy_weak_matched_decision_cannot_restore_saved_amount():
    result = scenario()
    result['identity'] = {'status': 'matched', 'binding': 'legacy-binding'}
    result['arrival_collection'] = {'amount_cents': 3800}
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] is None
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] is None
    result['identity']['match_version'] = 2
    assert collection_guidance.build(result)['amount_cents'] == 3800


def test_conditional_calculation_is_for_planning_and_does_not_authorize_collection():
    result = scenario()
    result['price_range']['conditional'] = True
    value = collection_guidance.build(result)
    assert value['amount_cents'] is None
    assert 'unresolved' in value['reason']


def test_conditional_total_can_preserve_independent_fixed_office_copay():
    result = scenario(9000)
    result['price_range']['conditional'] = True
    result['price_range']['lines'][0]['benefits'].update(
        copay_cents=3000, copay_period='DAY', deductible_applies=False,
        oop_remaining_cents=100000, coinsurance_percent=None)
    value = collection_guidance.build(result)
    assert value['basis'] == 'office_copay'
    assert value['amount_cents'] == 3000


def test_unassigned_zero_medical_oop_requires_review_before_office_copay_advance():
    result = scenario(5000)
    result['price_range'].update(complete=False, patient_min_cents=None, patient_max_cents=None)
    result['price_range']['lines'][0]['benefits'].update(
        copay_cents=5000, copay_period='VISIT', deductible_applicability='UNKNOWN',
        oop_remaining_cents=None, coinsurance_percent='0')
    result['benefits']['reported_options'] = [{
        'kind': 'out_of_pocket', 'service_type_code': '30',
        'coverage_level': 'INDIVIDUAL', 'time_period': 'REMAINING',
        'network': 'IN_NETWORK', 'plan_association': 'unassigned', 'amount_cents': 0}]
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] is None
    assert 'reports $0 remaining' in guidance['reason']
    assert 'confirm' in guidance['reason'].lower()
    assert 'reports $0 remaining' in amount_explanation.build(result, guidance)['sentence']


def test_verified_zero_individual_oop_explains_zero_office_collection():
    result = scenario(5000)
    result['price_range'].update(complete=False, patient_min_cents=None, patient_max_cents=None)
    result['benefits']['oop_remaining_cents'] = 0
    result['price_range']['lines'][0]['benefits'].update(
        copay_cents=5000, copay_period='VISIT', deductible_applicability='UNKNOWN',
        oop_remaining_cents=0, coinsurance_percent='0')
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 0
    assert guidance['basis'] == 'out_of_pocket_limit'
    assert 'out-of-pocket maximum' in amount_explanation.build(result, guidance)['sentence']


def test_choice_pos_emg_family_cap_gives_zero_check_in_with_unresolved_order():
    result = scenario()
    result.pop('collection_policy')
    result.update(payer='Aetna', service_date='2026-11-11',
                  plan_details={'stedi': {'names': ['Aetna Choice POS II']}},
                  recovery={'reason_code': 'multiple_active_policies'})
    result['benefits'].update(network_status='unknown', has_secondary=True,
        service_date_matches=True, reported_options=[{
            'kind': 'out_of_pocket', 'service_type_code': '30',
            'coverage_level': 'FAMILY', 'time_period': 'REMAINING',
            'network': 'IN_NETWORK', 'plan_association': 'medical', 'amount_cents': 0},
            {'kind': 'deductible', 'service_type_code': '30',
             'coverage_level': 'INDIVIDUAL', 'time_period': 'REMAINING',
             'network': 'IN_NETWORK', 'plan_association': 'medical', 'amount_cents': 0},
            {'kind': 'coinsurance', 'service_type_code': '73',
             'network': 'IN_NETWORK', 'percent': '0'}])
    result['price_range'].update(complete=False, patient_min_cents=None, patient_max_cents=None,
        lines=[{'id': code, 'code': code, 'units': 1, 'benefits': {'active': True}}
               for code in ('95908', '95886')])
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 0
    assert guidance['basis'] == 'claim_after_service'
    assert guidance['collection_rule']['mode'] == 'aetna_choice_family_oop_deferral'
    assert 'any applicable copay + $0 deductible + 0% × Aetna allowed amount' in guidance['reason']
    assert all(service['patient_cents'] is None for service in guidance['services'])
    explanation = amount_explanation.build(result, guidance)['sentence']
    assert 'Collect $0 at check-in' in explanation
    assert 'confirm payer order' not in explanation.lower()
    echoed_yesterday = deepcopy(result)
    echoed_yesterday['benefits'].update(service_date_matches=False,
        returned_service_dates={'start': '2026-11-10'})
    assert collection_guidance.build(echoed_yesterday)['amount_cents'] == 0
    for change in ({'service_date_matches': False}, {'active': False},
                   {'reported_options': []}, {'coverage_status_conflict': True}):
        altered = deepcopy(result)
        altered['benefits'].update(change)
        assert collection_guidance.build(altered)['amount_cents'] is None


def test_supported_copay_advance_does_not_promise_later_member_billing():
    result = scenario(3000)
    result['arrival_collection'] = {'amount_cents': 3000, 'status': 'copay_only'}
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 3000
    assert 'member protections' in guidance['reason']
    assert 'will be billed' not in guidance['reason']


@pytest.mark.parametrize('change', [{'active': False}, {'has_secondary': True}, {'service_date_matches': False},
                                  {'network_status': 'out_of_network'}, {'review_reasons': ['Eligibility evidence conflicts']}])
def test_contradictions_override_cached_numeric_amount(change):
    result = scenario()
    result['arrival_collection'] = {'amount_cents': 3800}
    result['benefits'].update(change)
    value = collection_guidance.build(result)
    assert value['amount_cents'] is None and value['status'] == 'action_required'


@pytest.mark.parametrize('kind', ['referral', 'authorization'])
@pytest.mark.parametrize('status', ['not_verified', 'pending'])
def test_unverified_requirement_stays_visible_without_hiding_collection(kind, status):
    result = scenario()
    result['price_range']['lines'][0]['benefits']['requirements'][kind] = {
        'required': 'required', 'status': status, 'cleared': False}
    value = collection_guidance.build(result)
    assert value['amount_cents'] == 3800
    assert value['requirements'][kind] == 'Required · status shown per CPT'
    assert not value['patient_actions']


@pytest.mark.parametrize('kind', ['referral', 'authorization'])
@pytest.mark.parametrize('status', ['denied', 'expired'])
def test_explicit_adverse_requirement_still_blocks_collection(kind, status):
    result = scenario()
    result['price_range']['lines'][0]['benefits']['requirements'][kind] = {
        'required': 'required', 'status': status, 'cleared': False}
    value = collection_guidance.build(result)
    assert value['amount_cents'] is None
    assert value['requirements'][kind] == 'Denied or expired · shown per CPT'
    assert value['patient_actions']


@pytest.mark.parametrize('kind', ['referral', 'authorization'])
def test_documented_required_decision_does_not_hide_priced_amount(kind):
    result = scenario()
    result['requirement_evidence'] = {kind: {'status': 'Required', 'approval_status': 'Not verified'}}
    value = collection_guidance.build(result)
    assert value['amount_cents'] == 3800
    assert value['requirements'][kind] == 'Required · status shown per CPT'


def test_documented_approved_authorization_keeps_supported_collection():
    result = scenario()
    result['requirement_evidence'] = {'authorization': {'status': 'Required', 'approval_status': 'Verified'}}
    result['price_range']['lines'][0]['benefits']['requirements']['authorization'] = {
        'required': 'required', 'status': 'valid', 'cleared': True,
        'reference': 'synthetic-approval', 'verified_at': '2026-10-15T12:00:00Z'}
    assert collection_guidance.build(result)['amount_cents'] == 3800


def test_unverified_cpt_approval_reference_is_informational():
    result = scenario()
    result['requirement_evidence'] = {
        'authorization': {'status': 'Required', 'approval_status': 'Verified'},
        'procedures': [{'id': result['price_range']['lines'][0]['id'], 'code': '99203',
                        'authorization': {'status': 'Required', 'approval_status': 'Not verified'}}],
    }
    approval = result['price_range']['lines'][0]['benefits']['requirements']['authorization']
    approval.update(required='required', status='valid', cleared=True,
                    reference='synthetic-approval', verified_at='2026-10-15T12:00:00Z')
    assert collection_guidance.build(result)['amount_cents'] == 3800


@pytest.mark.parametrize('kind', ['referral', 'authorization'])
def test_cpt_rule_conflict_remains_visible_without_hiding_amount(kind):
    result = scenario()
    result['requirement_evidence'] = {kind: {'status': 'Not required'}}
    result['price_range']['lines'][0]['benefits']['requirements'][kind] = {
        'required': 'required', 'status': 'valid', 'cleared': True,
        'reference': 'synthetic-reference', 'verified_at': '2026-10-15T12:00:00Z'}
    value = collection_guidance.build(result)
    assert value['amount_cents'] == 3800
    assert value['requirements'][kind] == 'Conflicting CPT rule · shown per CPT'


def test_payer_referral_signal_is_informational_for_visit_amount():
    result = scenario()
    result['benefits']['referral_signal'] = 'required'
    assert collection_guidance.build(result)['amount_cents'] == 3800


def test_selected_cpt_requirement_does_not_apply_to_another_cpt():
    result = scenario()
    result['service_plan'] = {'selected_codes': ['99203', '93000']}
    result['price_range']['lines'].append({'id': 'ecg', 'code': '93000', 'units': 1,
                                           'calculation': {'patient_cents': 0}, 'benefits': {}})
    result['requirement_evidence'] = {
        'authorization': {'status': 'Required', 'approval_status': 'Not verified'},
        'procedures': [{'code': '99203', 'authorization': {'status': 'Not required'}},
                       {'code': '93000', 'authorization': {'status': 'Required'}}]}
    value = collection_guidance.build(result)
    assert value['amount_cents'] == 3800
    assert value['requirements']['authorization'] == 'Required · status shown per CPT'


def test_missing_network_defers_positive_amount_even_with_a_pricing_assumption():
    result = scenario()
    result['benefits']['network_status'] = 'unknown'
    assert collection_guidance.build(result)['status'] == 'action_required'
    result['pricing_assumptions'] = ['Exact product participation is assumed for the scoped provider contract.']
    value = collection_guidance.build(result)
    assert value['amount_cents'] is None and value['network'] == 'Not reported'
    result['benefits']['network_status'] = 'in_network'  # Synthetic product/provider participation.
    value = collection_guidance.build(result)
    assert value['amount_cents'] == 3800
    assert value['requirements']['authorization'] == 'No requirement reported'


def test_saved_arrival_amount_cannot_bypass_current_network_evidence():
    result = scenario()
    result['benefits']['network_status'] = 'unknown'
    result['price_range']['complete'] = False
    result['arrival_collection'] = {'amount_cents': 3800, 'status': 'estimate'}
    assert collection_guidance.build(result)['amount_cents'] is None


def test_uhc_in_network_label_without_participation_source_cannot_authorize_collection():
    result = scenario()
    result['payer'] = 'United Healthcare'
    result['benefits'].pop('network_source')
    result['arrival_collection'] = {'amount_cents': 3800, 'status': 'estimate'}
    unsupported = collection_guidance.build(result)
    assert unsupported['amount_cents'] is None
    assert unsupported['network'] == 'Not reported'
    result['benefits']['network_source'] = 'clinic_library_contract'
    supported = collection_guidance.build(result)
    assert supported['amount_cents'] == 3800
    assert supported['network'] == 'In network'


def test_discovered_multiple_policies_block_collection_even_without_271_secondary_flag():
    result = scenario()
    result['benefits']['has_secondary'] = False
    result['recovery'] = {'reason_code': 'multiple_active_policies'}
    assert collection_guidance.build(result)['amount_cents'] is None


def test_multiple_active_commercial_policies_collect_only_sourced_office_copay():
    result = scenario(9000)
    result.update(payment_mode='insurance', payer='Example Commercial',
        checked_at='2026-12-03T12:00:00Z', service_date='2026-12-03',
        nmct_fixed_office_copay_advance_enabled=True,
        appointment_context={'place_of_service': '11'}, service_selection_status='approved',
        codes=[{'id': 'office', 'code': '99203', 'units': 1}], selected_ids=['office'],
        card_check={'status': 'not_found'},
        recovery={'reason_code': 'multiple_active_policies', 'active_policy_count': 2},
        collection_policy=COPAY_POLICY)
    result['benefits'].update(service_date_matches=True, has_secondary=True,
                              identity=result['identity'])
    result['price_range'].update(complete=False, patient_min_cents=None,
                                 patient_max_cents=None)
    result['price_range']['lines'][0].update(calculation=None, allowed_cents=None,
        benefits={'active': True, 'network_status': 'in_network', 'copay_cents': 4000,
                  'copay_period': 'VISIT', 'copay_id': 'payer-copay',
                  'oop_remaining_cents': 100000, 'reported_options': [{
                      'id': 'payer-copay', 'kind': 'copay', 'amount_cents': 4000,
                      'service_type_code': '98', 'network': 'IN_NETWORK',
                      'coverage_level': 'INDIVIDUAL', 'time_period': 'VISIT',
                      'payer_note': 'Specialist office visit'}]})
    for card in ({'status': 'not_found'},
                 {'status': 'matched', 'payer_response_match': True}):
        result['card_check'] = card
        guidance = arrival_zero_default.apply(result, collection_guidance.build(result))
        assert guidance['amount_cents'] == 4000
        assert guidance['basis'] == 'payer_reported_copay'
        assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 4000
    result['card_check'] = {'status': 'matched', 'payer_response_match': False}
    assert arrival_zero_default.apply(result, collection_guidance.build(result))['amount_cents'] == 0
    result['card_check'] = {'status': 'not_found'}
    result['price_range']['lines'][0]['benefits']['copay_id'] = None
    assert arrival_zero_default.apply(result, collection_guidance.build(result))['amount_cents'] == 0
    result['price_range']['lines'][0]['benefits']['copay_id'] = 'payer-copay'
    result['benefits']['medicare_part_b_secondary'] = {'status': 'reported'}
    assert arrival_zero_default.apply(result, collection_guidance.build(result))['amount_cents'] == 0
    result['benefits'].pop('medicare_part_b_secondary')
    result['benefits']['qmb_status'] = 'protected'
    assert arrival_zero_default.apply(result, collection_guidance.build(result))['amount_cents'] == 0
    result['benefits'].pop('qmb_status')
    result['plan_details'] = {'stedi': {'names': ['Dual Special Needs HMO']}}
    assert arrival_zero_default.apply(result, collection_guidance.build(result))['amount_cents'] == 0
    result['stedi_payer'] = {'id': 'synthetic-ma-route'}
    result['benefits']['primary_secondary_order'] = {'status': 'verified',
        'primary_payer_id': 'synthetic-ma-route', 'secondary_payer': 'Other Commercial'}
    result['billing_protection'] = {'status': 'not_qmb', 'reference': 'synthetic verification',
        'verified_at': '2026-12-03T12:00:00Z', 'identity_binding': result['identity']['binding']}
    assert arrival_zero_default.apply(result, collection_guidance.build(result))['amount_cents'] == 4000
    result['benefits'].pop('primary_secondary_order')
    result.pop('billing_protection')
    result.pop('stedi_payer')
    result.pop('plan_details')
    result['collection_policy'] = None
    assert arrival_zero_default.apply(result, collection_guidance.build(result))['amount_cents'] == 0
    result['collection_policy'] = COPAY_POLICY
    result['price_range']['lines'][0]['benefits']['reported_options'][0]['amount_cents'] = 5000
    assert arrival_zero_default.apply(result, collection_guidance.build(result))['amount_cents'] == 0
    result['price_range']['lines'][0]['benefits']['reported_options'][0]['amount_cents'] = 4000
    paid = {'payments': {'amount_cents': 1500, 'reference': 'synthetic-payment'}}
    assert arrival_zero_default.apply(result, collection_guidance.build(result, paid), paid)['amount_cents'] == 4000


def test_verified_primary_plan_can_collect_only_its_office_copay_with_non_medicare_secondary():
    result = scenario(4000)
    result['payer'] = 'Blue Cross and Blue Shield of Texas'
    result['collection_policy'] = COPAY_POLICY
    result['benefits'].update(has_secondary=True, primary_secondary_order={
        'status': 'verified', 'primary_payer_id': '84980', 'secondary_payer': 'Other Plan',
        'evidence_paths': ['plans[0].benefits.otherOrAdditionalPayer[0]']})
    result['recovery'] = {'reason_code': 'multiple_active_policies', 'active_policy_count': 2}
    result['price_range']['complete'] = False
    result['price_range']['lines'][0].update(code='99213', allowed_cents=None, benefits={
        'active': True, 'copay_cents': 4000, 'copay_period': 'DAY',
        'coinsurance_percent': '0', 'deductible_applies': None,
        'oop_remaining_cents': 100000,
        'requirements': {kind: {'required': 'unknown', 'cleared': False}
                         for kind in ('referral', 'authorization')}})
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 4000
    assert guidance['basis'] == 'office_copay'
    assert 'secondary' in guidance['reason'].lower()
    result['collection_policy'] = None
    assert collection_guidance.build(result)['amount_cents'] is None
    result['collection_policy'] = COPAY_POLICY
    result['benefits']['qmb_status'] = 'protected'
    assert collection_guidance.build(result)['amount_cents'] is None
    result['benefits'].pop('qmb_status')
    result['price_range']['lines'].append({**result['price_range']['lines'][0], 'code': '95909'})
    assert collection_guidance.build(result)['amount_cents'] is None
    result['price_range']['lines'].pop()
    result['benefits'].pop('primary_secondary_order')
    assert collection_guidance.build(result)['amount_cents'] is None


def test_medicare_secondary_copay_remains_visible_but_is_not_collected_at_arrival():
    result = scenario(4500)
    result['payer'] = 'Aetna'
    result['collection_policy'] = COPAY_POLICY
    result['benefits'].update(has_secondary=True, primary_secondary_order={
        'status': 'verified', 'primary_payer_id': '60054', 'secondary_payer': 'Medicare',
        'evidence_paths': ['plans[0].benefits.otherOrAdditionalPayer[0]']})
    result['recovery'] = {'reason_code': 'multiple_active_policies', 'active_policy_count': 2}
    result['price_range']['complete'] = False
    result['price_range']['lines'][0].update(code='99203', allowed_cents=None, benefits={
        'active': True, 'copay_cents': 4500, 'copay_period': 'VISIT',
        'coinsurance_percent': '0', 'deductible_applies': False,
        'oop_remaining_cents': 100000,
        'requirements': {kind: {'required': 'unknown', 'cleared': False}
                         for kind in ('referral', 'authorization')}})
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] is None
    assert 'medicare' in guidance['reason'].lower()
    result['benefits']['medicare_part_b_secondary'] = {
        'status': 'reported', 'payer': 'Original Medicare Part B',
        'evidence_paths': ['plans[0].benefits.otherOrAdditionalPayer[1]']}
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 0
    assert guidance['basis'] == 'claim_after_service'
    assert guidance['collection_rule']['mode'] == 'cms_msp_part_b_deferral'
    assert guidance['services'][0]['patient_cents'] is None
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 0
    explanation = amount_explanation.build(result, guidance)
    assert explanation['reason_code'] == 'collection_deferred'
    assert 'Collect $0.00' in explanation['sentence']
    assert result['price_range']['lines'][0]['benefits']['copay_cents'] == 4500
    result.pop('collection_policy')
    assert collection_guidance.build(result)['amount_cents'] == 0
    result['benefits']['coverage_status_conflict'] = True
    assert collection_guidance.build(result)['amount_cents'] is None


def test_oop_zero_is_case_evidence_not_a_universal_free_care_default():
    result = scenario(0)
    result['benefits']['network_status'] = 'unknown'
    result['price_range']['complete'] = False
    result['planning_estimate'] = {'basis': 'out_of_pocket_limit', 'amount_cents': 0, 'assumptions': ['Covered in-network services.']}
    value = collection_guidance.build(result)
    assert value['amount_cents'] is None
    result['benefits']['network_status'] = 'in_network'
    value = collection_guidance.build(result)
    assert value['amount_cents'] == 0 and value['basis'] == 'out_of_pocket_limit'
    assert value['services'][0]['patient_cents'] == 0
    result['identity']['status'] = 'review'
    assert collection_guidance.build(result)['status'] == 'action_required'


def test_unselected_priced_ncs_alternatives_share_one_zero_oop_collection_amount():
    result = scenario(0)
    result.update(payer='BCBSTX', service_selection_status='preview', codes=[], selected_ids=[])
    result['benefits'].update(network_source='clinic_group_agreement', oop_remaining_cents=0,
                              oop_annual_cents=250000, family_oop_remaining_cents=350000)
    result['price_range'] = {'mode': 'alternatives', 'complete': True, 'conditional': False,
        'patient_min_cents': 0, 'patient_max_cents': 0,
        'allowed_min_cents': 8440, 'allowed_max_cents': 10511,
        'lines': [{'id': code, 'code': code, 'units': 1, 'allowed_cents': allowed,
                   'allowed_basis': 'clinic_contract', 'rate_resolution': {'status': 'RESOLVED'},
                   'calculation': {'patient_cents': 0, 'plan_cents': allowed},
                   'benefits': {'active': True, 'network_status': 'in_network',
                                'oop_remaining_cents': 0, 'copay_cents': 5000,
                                'requirements': {kind: {'required': 'unknown', 'cleared': False}
                                                 for kind in ('referral', 'authorization')}}}
                  for code, allowed in [('95907', 8440), ('95908', 10511)]]}
    result['arrival_collection'] = {'amount_cents': 0, 'status': 'estimate'}
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 0
    assert guidance['basis'] == 'out_of_pocket_limit'
    assert 'individual' in guidance['reason'].lower()
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 0

    for change in ({'oop_remaining_cents': 5000}, {'has_secondary': True},
                   {'network_status': 'unknown'}, {'source_errors': [{'kind': 'invalid_benefit'}]}):
        altered = deepcopy(result)
        altered['benefits'].update(change)
        if 'oop_remaining_cents' in change:
            for line in altered['price_range']['lines']:
                line['benefits']['oop_remaining_cents'] = change['oop_remaining_cents']
        assert collection_guidance.build(altered)['amount_cents'] is None
    altered = deepcopy(result)
    altered['price_range']['lines'][0]['rate_resolution']['status'] = 'MISSING'
    assert collection_guidance.build(altered)['amount_cents'] is None
    altered = deepcopy(result)
    altered['price_range']['lines'][0]['benefits']['separate_copay_limit'] = True
    assert collection_guidance.build(altered)['amount_cents'] is None


def test_new_patient_alternatives_collect_the_lowest_estimate_and_explain_final_complexity():
    result = scenario()
    result['price_range'].update(mode='alternatives', patient_max_cents=12000)
    value = collection_guidance.build(result)
    assert value['amount_cents'] == 3800
    assert 'Final complexity' in ' '.join(value['assumptions'])


def office_payload():
    base = {'service': {'system': 'STC', 'value': '98'}, 'coverageLevel': 'INDIVIDUAL',
            'network': {'indicator': 'IN_NETWORK'}, 'timePeriod': 'DAY', 'priorAuthIndicator': 'U'}
    return {'plans': [{'benefits': {'statuses': [{'status': 'Active'}], 'coPayment': [
        {**base, 'amount': '40', 'placesOfService': [{'code': '11'}]},
        {**base, 'amount': '20', 'placesOfService': [{'code': '10'}]}]}}]}


def test_office_and_telehealth_benefits_are_scoped_to_actual_visit_location():
    payload = office_payload()
    args = {'procedure_code': '99203', 'service_date': '2026-09-29'}
    office = commercial.normalize_stedi_271(payload, '98', True, place_of_service='11', **args)
    remote = commercial.normalize_stedi_271(payload, '98', True, place_of_service='10', **args)
    assert office['copay_cents'] == 4000 and remote['copay_cents'] == 2000
    assert office['selected_benefit_ids'] == ['plans[0].benefits.coPayment[0]']
    assert commercial.normalize_stedi_271(payload, '98', True, **args)['copay_cents'] is None
    assert office['authorization_signal'] == 'unknown'  # Explicit U is not an absent indicator.
    del payload['plans'][0]['benefits']['coPayment'][0]['priorAuthIndicator']
    absent = commercial.normalize_stedi_271(payload, '98', True, place_of_service='11', **args)
    assert absent['authorization_signal'] == 'not_required'
    payload['plans'][0]['benefits']['coverageBasis'] = [{'service': {'system': 'CPT', 'value': '99203'}, 'priorAuthIndicator': 'REQUIRED'}]
    assert commercial.normalize_stedi_271(payload, '98', True, place_of_service='11', **args)['authorization_signal'] == 'required'


def test_product_mismatch_never_falls_back_to_another_contract():
    mismatch = HTTPException(409, 'The clinic fee schedule is not matched to the exact payer product.')
    with patch.object(api, '_practice_path', side_effect=mismatch) as path:
        with pytest.raises(HTTPException, match='exact payer product'):
            api._previsit_practice_path('clinic', {'place_of_service': '11'}, {'payer_plan_names': ['Product']})
        assert path.call_count == 1
        assert path.call_args.args[1] == {'place_of_service': '11'}
        assert path.call_args.args[2]['payer_plan_names'] == ['Product']
    with patch.object(api, '_practice_path', side_effect=HTTPException(409, 'Provider record missing')) as path:
        with pytest.raises(HTTPException):
            api._previsit_practice_path('clinic', {}, {})
        assert path.call_count == 1


def test_standalone_office_copay_is_one_per_visit_and_requires_unambiguous_terms():
    result = scenario()
    result['price_range'].update(complete=False, mode='alternatives')
    line = result['price_range']['lines'][0]
    line['benefits'].update(copay_cents=4700, copay_period='EPISODE', deductible_applies=False, oop_remaining_cents=100000)
    result['price_range']['lines'] = [{**deepcopy(line), 'code': str(code)} for code in range(99202, 99206)]
    value = collection_guidance.build(result)
    assert value['amount_cents'] == 4700 and value['basis'] == 'office_copay'
    assert value['office_visit_copay_advance']['amount_cents'] == 4700
    result['price_range']['lines'].append({'code': '95886', 'units': 1, 'benefits': {}, 'calculation': None})
    assert collection_guidance.build(result)['office_visit_copay_advance'] is None
    result['price_range']['lines'].pop()
    result['price_range']['lines'][0]['benefits']['copay_cents'] = 6200
    assert collection_guidance.build(result)['status'] == 'action_required'


@pytest.mark.parametrize('limited_index', [0, 3])
@pytest.mark.parametrize('limited_field', ['oop_remaining_cents', 'allowed_cents'])
def test_unselected_office_alternatives_use_the_full_common_copay(limited_index, limited_field):
    result = scenario()
    result['price_range'].update(complete=False, mode='alternatives')
    line = result['price_range']['lines'][0]
    line['benefits'].update(copay_cents=4700, copay_period='DAY', deductible_applies=False,
                            oop_remaining_cents=100000)
    result['price_range']['lines'] = [{**deepcopy(line), 'code': str(code)} for code in range(99202, 99206)]
    target = (result['price_range']['lines'][limited_index]['benefits'] if limited_field == 'oop_remaining_cents'
              else result['price_range']['lines'][limited_index])
    target[limited_field] = 2000
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 4700
    assert guidance['basis'] == 'office_copay'


def test_conflicting_annual_oop_maximum_does_not_erase_independent_office_copay():
    raw = synthetic_271()
    raw['benefitsInformation'][1]['benefitAmount'] = '0'
    raw['benefitsInformation'][3].update(code='B', benefitAmount='47', timeQualifierCode='27')
    annual = {'code': 'G', 'coverageLevelCode': 'IND', 'inPlanNetworkIndicatorCode': 'Y',
              'serviceTypeCodes': ['30'], 'timeQualifierCode': '23'}
    raw['benefitsInformation'].extend({**annual, 'benefitAmount': str(value)} for value in (1000, 1200))
    benefits = commercial.normalize_stedi_271(raw, '98', True, service_date=DAY, procedure_code='99203')
    benefits['network_source'] = 'clinic_library_contract'
    identity = {'status': 'matched', 'binding': 'synthetic-current-binding', 'match_version': 2}
    benefits['identity'] = identity
    codes = [{'id': 'office', 'code': '99203', 'units': 1}]
    price = visit_estimate.price_lines(codes, [], benefits, {'cost_share': 'payer_returned'},
                                       payload=raw, service_date=DAY)
    result = {'benefits': benefits, 'identity': identity, 'price_range': price,
              'codes': codes, 'payment_mode': 'insurance', 'collection_policy': COPAY_POLICY}
    assert benefits['oop_annual_cents'] is None and benefits['oop_annual_conflict_ids']
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 4700
    assert guidance['basis'] == 'office_copay'
    result['benefits'].pop('oop_remaining_cents')
    assert collection_guidance.build(result)['amount_cents'] is None


@pytest.mark.parametrize('field', ['coverage_status_conflict', 'coverage_dates_invalid'])
@pytest.mark.parametrize('scope', ['plan', 'cpt'])
def test_structured_coverage_conflict_blocks_a_cached_insured_amount(field, scope):
    result = scenario()
    target = result['benefits'] if scope == 'plan' else result['price_range']['lines'][0]['benefits']
    target[field] = True
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] is None
    explanation = amount_explanation.build(result, guidance)
    assert explanation['reason_code'] == ('coverage_status_conflict' if field == 'coverage_status_conflict'
                                          else 'coverage_date_invalid')
    assert 'rerun the insured estimate' in explanation['sentence']
    if scope == 'cpt':
        assert 'CPT 99203' in guidance['reason']
        assert 'CPT 99203' in explanation['sentence']


@pytest.mark.parametrize('line_change', [
    {'active': False}, {'service_date_matches': False}, {'network_conflict': True},
    {'has_secondary': True}, {'historical_only': True},
    {'identity': {'status': 'review'}},
    {'identity': {'status': 'matched', 'binding': 'another-member', 'match_version': 2}},
    {'network_status': 'out_of_network'},
])
def test_explicit_selected_cpt_benefit_conflict_blocks_saved_advance(line_change):
    result = scenario()
    result['price_range']['lines'][0]['benefits'].update(line_change)
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] is None
    assert 'CPT 99203' in guidance['reason']
    explanation = amount_explanation.build(result, guidance)
    assert 'CPT 99203' in explanation['sentence']
    assert 'so ' in explanation['sentence'] and ';' not in explanation['sentence']


def test_unknown_network_does_not_collect_a_tier_specific_office_copay():
    terms = {'active': True, 'copay_cents': 3000, 'copay_period': 'VISIT',
             'deductible_applies': False, 'coinsurance_percent': None,
             'network_independent': False}
    result = {'payment_mode': 'insurance', 'identity': {'status': 'matched', 'binding': 'synthetic-current-binding', 'match_version': 2},
              'benefits': {'active': True, 'network_status': 'unknown'},
              'collection_policy': COPAY_POLICY,
              'price_range': {'complete': False, 'mode': 'services', 'lines': [
                  {'code': '99203', 'units': 1, 'benefits': terms, 'calculation': None}]}}
    assert collection_guidance.build(result)['amount_cents'] is None
    assert collection_guidance.build(result)['office_visit_copay_advance'] is None
    terms['network_independent'] = True
    assert collection_guidance.build(result)['amount_cents'] == 3000


def test_unmapped_service_cannot_inherit_office_zero_cost_benefit():
    payload = office_payload()
    payload['plans'][0]['benefits']['outOfPocket'] = [{'service': {'system': 'STC', 'value': '30'},
        'coverageLevel': 'INDIVIDUAL', 'network': {'indicator': 'IN_NETWORK'}, 'timePeriod': 'REMAINING', 'amount': '0'}]
    benefits = commercial.normalize_stedi_271(payload, '98', True)
    priced = visit_estimate.price_lines([{'id': 'unknown', 'code': '99999', 'units': 1}], [], benefits,
        {'place_of_service': '11'}, payload=payload, service_date='2026-09-29')
    assert 'needs mapping' in priced['lines'][0]['benefit_basis']
    assert visit_estimate.planning_estimate(priced, benefits, {}) is None
    value = collection_guidance.build({'benefits': benefits, 'price_range': priced})
    assert value['services'][0]['copay_cents'] is None
    assert value['services'][0]['selected_benefit_ids'] == []


def test_plain_office_description_is_not_a_visit_count_restriction():
    payload = office_payload()
    row = payload['plans'][0]['benefits']['coPayment'][0]
    row['messages'] = ['DIAGNOSTIC MEDICAL PROCEDURE - PROFESSIONAL;OFFICE VISIT - PROFESSIONAL']
    def normalized():
        return commercial.normalize_stedi_271(payload, '98', True, procedure_code='99203', place_of_service='11')
    assert not any('conditional benefit' in r for r in normalized()['review_reasons'])
    row['messages'] = ['OFFICE VISIT - PROFESSIONAL;FIRST 10 VISITS ONLY']
    assert any('conditional benefit' in r for r in normalized()['review_reasons'])


def test_specialist_office_copay_description_is_not_a_visit_limit():
    payload = office_payload()
    row = payload['plans'][0]['benefits']['coPayment'][0]
    row['messages'] = ['In network office', 'Office visit copay applies in office',
                       'Specialist Visit or Evaluation copay applies in office']
    def normalized():
        return commercial.normalize_stedi_271(payload, '98', True,
            procedure_code='99213', place_of_service='11')
    assert not any('conditional benefit' in reason for reason in normalized()['review_reasons'])
    row['messages'].append('Three visits remaining')
    assert any('conditional benefit' in reason for reason in normalized()['review_reasons'])


def office_coinsurance_payload():
    common = {'service': {'system': 'STC', 'value': '98'}, 'coverageLevel': 'INDIVIDUAL',
              'network': {'indicator': 'IN_NETWORK'}}
    return {'subscriber': {'dates': {'service': {'start': '2026-10-07'}}}, 'plans': [{'benefits': {
        'statuses': [{'status': 'Active Coverage'}],
        'coPayment': [{**common, 'amount': '0', 'messages': ['Specialist Visit or Evaluation', 'Walk In Clinic Visit']}],
        'coInsurance': [{**common, 'percent': '0.20', 'messages': ['All Other In-Network Providers',
            'Specialist Visit or Evaluation,COINS APPLIES TO OUT OF POCKET',
            'Walk In Clinic Visit,COINS APPLIES TO OUT OF POCKET',
            'Telemedicine General Medicine Visit,COINS APPLIES TO OUT OF POCKET',
            'Telemedicine Specialist Visit,COINS APPLIES TO OUT OF POCKET']}],
        'deductible': [{**common, 'amount': '0', 'timePeriod': 'REMAINING'}],
        'outOfPocket': [{**common, 'amount': '1500', 'timePeriod': 'REMAINING'}],
        'limitations': [{**common, 'messages': [
            "Our records indicate the provider ID you entered is participating in this patient's network."]}]}}]}


def test_cross_network_accumulator_note_does_not_negate_provider_participation():
    payload = office_coinsurance_payload()
    payload['plans'][0]['benefits']['deductible'][0]['messages'] = [
        'Out of network amounts apply to in-network AND This plan has only family accumulators']
    benefits = commercial.normalize_stedi_271(payload, '98', False,
        service_date='2026-10-07', procedure_code='99203', provider_npi='1234567890')
    assert benefits['network_status'] == 'in_network'
    assert benefits['network_source'] == 'payer_participation_message'
    payload['plans'][0]['benefits']['deductible'][0]['messages'][0] += '; The provider is out-of-network.'
    conflicting = commercial.normalize_stedi_271(payload, '98', False,
        service_date='2026-10-07', procedure_code='99203', provider_npi='1234567890')
    assert conflicting['network_status'] == 'unknown'


def test_provider_participation_message_without_benefit_network_indicator():
    payload = office_coinsurance_payload()
    message = payload['plans'][0]['benefits']['limitations'][0]
    message['service'] = {'system': 'STC', 'value': '30'}
    message.pop('network')

    for service_type, code in [('98', '99203'), ('73', '95908')]:
        benefits = commercial.normalize_stedi_271(
            payload, service_type, False, procedure_code=code,
            service_date='2026-10-07', provider_npi='1234567890',
        )
        assert benefits['network_status'] == 'in_network'
        assert benefits['network_source'] == 'payer_participation_message'
        assert benefits['network_evidence_ids'] == ['plans[0].benefits.limitations[0]']


def test_visit_date_zero_oop_supports_zero_collection_without_clinic_allowed_rate():
    payload = office_coinsurance_payload()
    payload['provider'] = {'npi': '1234567890'}
    payload['subscriber']['dates']['service']['start'] = '2026-11-05'
    terms = payload['plans'][0]['benefits']
    terms['statuses'][0]['service'] = {'system': 'STC', 'value': '30'}
    for kind in ('coPayment', 'coInsurance', 'deductible', 'outOfPocket'):
        for row in terms[kind]:
            row['network'] = {'indicator': 'IN_AND_OUT_OF_NETWORK'}
    for kind in ('deductible', 'outOfPocket'):
        terms[kind][0].update(service={'system': 'STC', 'value': '30'}, amount='0')

    def estimate():
        benefits = commercial.normalize_stedi_271(
            payload, '98', False, service_date='2026-11-05', provider_npi='1234567890',
            place_of_service='11')
        binding = {'status': 'matched', 'binding': 'synthetic-current-binding', 'match_version': 2}
        result = {'identity': binding, 'benefits': benefits, 'issues': [],
                  'codes': [{'id': 'office', 'code': '99203', 'units': 1}],
                  'service_selection_status': 'preview', 'service_plan': {'recommended_ids': ['office']}}
        with patch.object(api.commercial_store, 'list_connections', return_value=[]):
            api._attach_previsit_pricing(result, 'synthetic-clinic',
                {'service_date': '2026-11-05', 'place_of_service': '11'},
                {'rendering_provider': {'npi': '1234567890', 'first_name': 'Synthetic',
                                        'last_name': 'Clinician'}}, 'synthetic-payer', benefits, payload=payload)
        result['planning_estimate'] = visit_estimate.planning_estimate(result['price_range'], benefits, binding)
        return result, collection_guidance.build(result)

    result, guidance = estimate()
    assert result['price_range']['complete'] is False
    assert result['price_range']['lines'][0]['allowed_cents'] is None
    assert result['benefits']['network_source'] == 'payer_participation_message'
    assert result['benefits']['oop_remaining_cents'] == 0
    assert guidance['amount_cents'] == 0
    assert guidance['basis'] == 'out_of_pocket_limit'

    payload['subscriber']['dates']['service']['start'] = '2026-11-04'
    _, wrong_date_guidance = estimate()
    assert wrong_date_guidance['amount_cents'] is None


@pytest.mark.parametrize(('copay', 'coinsurance', 'fee', 'deductible', 'expected'), [
    ('0', '0.20', 25000, '0', None), ('0', '0.20', 17321, '0', None),
    ('0', '0.20', 17321, '20', None), ('0', '0', 25000, '0', 0),
    ('50', '0', 25000, '0', 5000), ('60', '0', 25000, '0', 6000)])
def test_office_collection_uses_actual_cost_share_and_active_schedule(copay, coinsurance, fee, deductible, expected):
    payload = office_coinsurance_payload()
    terms = payload['plans'][0]['benefits']
    terms['coPayment'][0]['amount'] = copay
    terms['coInsurance'][0]['percent'] = coinsurance
    terms['deductible'][0]['amount'] = deductible
    benefits = commercial.normalize_stedi_271(payload, '98', False, service_date='2026-10-07',
                                              provider_npi='1234567890')
    result = {'identity': {'status': 'matched', 'binding': 'synthetic-current-binding', 'match_version': 2}, 'benefits': benefits, 'issues': [],
              'codes': [{'id': 'office', 'code': '99203', 'units': 1}], 'collection_policy': COPAY_POLICY}
    with patch.object(api.commercial_store, 'list_connections', return_value=[]):
        api._attach_previsit_pricing(result, 'synthetic-clinic', {'service_date': '2026-10-07', 'place_of_service': '11'},
            {'rendering_provider': {'npi': '1234567890', 'first_name': 'Synthetic',
                                    'last_name': 'Clinician'}}, 'synthetic-payer', benefits, payload=payload)
    result['available_codes'] = result['codes']
    api.practice_prices.apply(result, {'id': 'active-version', 'filename': 'approved.csv', 'effective_from': '2026-01-01',
        'rows': [{'code': '99203', 'cash_cents': fee}]})
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == expected
    assert guidance['network_source'] == 'Payer statement about the requesting provider'
    assert all(line['allowed_cents'] is None for line in result['price_range']['lines'])
    assert result['price_range']['lines'][0]['benefits']['network_source'] == 'payer_participation_message'
    if coinsurance == '0.20':
        assert guidance['basis'] == 'missing_collection_inputs'
        assert guidance.get('range_max_cents') is None


@pytest.mark.parametrize('change', ['absent', 'generic', 'negated', 'contradictory', 'out_of_network_conflict', 'date', 'inactive', 'conditional'])
def test_payer_participation_and_cost_share_guards_remain(change):
    payload = office_coinsurance_payload()
    terms = payload['plans'][0]['benefits']
    if change == 'absent': terms['limitations'] = []
    if change == 'generic': terms['limitations'][0]['messages'] = ['In-network specialist office benefit.']
    if change == 'negated': terms['limitations'][0]['messages'] = ["Our records indicate the provider ID you entered is not participating in this patient's network."]
    if change == 'contradictory': terms['limitations'][0]['messages'].append('The provider is out-of-network.')
    if change == 'out_of_network_conflict':
        terms['limitations'].append({**terms['limitations'][0], 'network': {'indicator': 'OUT_OF_NETWORK'},
            'messages': ["Our records indicate the provider ID you entered is not participating in this patient's network."]})
    if change == 'date': payload['subscriber']['dates']['service']['start'] = '2026-10-06'
    if change == 'inactive': terms['statuses'][0]['status'] = 'Inactive Coverage'
    if change == 'conditional': terms['coInsurance'][0]['messages'].append('FIRST 10 VISITS ONLY')
    benefits = commercial.normalize_stedi_271(payload, '98', False, service_date='2026-10-07',
                                               procedure_code='99203', provider_npi='1234567890')
    if change == 'conditional':
        assert any('conditional benefit' in reason for reason in benefits['review_reasons'])
    elif change == 'negated':
        assert benefits['network_status'] == 'out_of_network'
        assert benefits['network_evidence_ids']
    else:
        assert benefits['network_status'] == 'unknown'
        assert benefits['network_evidence_ids'] == []
    if change in {'contradictory', 'out_of_network_conflict'}:
        assert benefits['network_conflict'] is True


@pytest.mark.parametrize('participating', [True, False])
def test_provider_message_needs_the_rendering_npi_bound_to_the_payer_request(participating):
    payload = office_coinsurance_payload()
    if not participating:
        payload['plans'][0]['benefits']['limitations'][0]['messages'] = [
            "Our records indicate the provider ID you entered is not participating in this patient's network."]
    missing = commercial.normalize_stedi_271(payload, '98', False, service_date='2026-10-07')
    assert missing['network_status'] == 'unknown'
    assert missing['network_evidence_ids'] == []
    assert missing['network_provider_npi'] is None
    payload['provider'] = {'npi': '9999999999'}
    wrong = commercial.normalize_stedi_271(payload, '98', False, service_date='2026-10-07',
                                            provider_npi='1234567890')
    assert wrong['network_status'] == 'unknown'
    assert wrong['network_evidence_ids'] == []
    assert wrong['network_provider_npi'] is None
    payload['provider']['npi'] = '1234567890'
    matched = commercial.normalize_stedi_271(payload, '98', False, service_date='2026-10-07',
                                              provider_npi='1234567890')
    assert matched['network_status'] == ('in_network' if participating else 'out_of_network')
    assert matched['network_source'] == 'payer_participation_message'
    assert matched['network_evidence_ids']
    assert matched['network_provider_npi'] == '1234567890'


def test_legacy_collection_policy_cannot_supply_a_zero_without_benefits():
    result = {'collection_policy': 'defer_original_medicare_secondary', 'benefits': {'has_secondary': True},
              'eligibility_failure': {'kind': 'provider_enrollment'}}
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] is None
    assert 'provider enrollment' in guidance['reason']


def test_ppo_label_does_not_invent_a_member_referral_requirement():
    result = scenario()
    result['plan_details'] = {'stedi': {'names': ['PREFERRED PROVIDER OPTION MEDICAL']}}
    assert collection_guidance.build(result)['requirements']['referral'] == 'No requirement reported'
    result['price_range']['lines'][0]['benefits']['requirements']['referral']['required'] = 'required'
    assert collection_guidance.build(result)['amount_cents'] == 3800


def test_source_statuses_are_not_replaced_with_calculation_assumptions():
    result = scenario()
    result['benefits']['network_status'] = 'unknown'
    result['pricing_assumptions'] = ['Use the scoped clinic contract for this estimate.']
    result['network_evidence'] = {'network_name': 'Blue Choice PPO', 'product_assumed': True}
    result['price_range']['lines'][0]['benefits']['authorization_basis'] = 'Payer indicator'
    value = collection_guidance.build(result)
    assert value['network'] == 'No provider-plan network match'
    assert value['network_source'] == 'No exact product and rendering-provider link in the Blue Choice PPO agreement'
    assert value['requirements']['authorization'] == 'Unknown in payer response'
    assert value['requirements']['referral'] == 'No requirement reported'
    assert 'assumed' not in ' '.join([value['network'], *value['requirements'].values()])
    result['referral_evidence'] = [{'reference': 'ServiceRequest/example'}]
    assert collection_guidance.build(result)['requirements']['referral'] == 'Referral record on file'


def test_unmatched_patient_product_displays_scoped_contract_candidate_without_network_claim():
    result = scenario()
    result['benefits']['network_status'] = 'unknown'
    result['mapping_candidate'] = {'network': 'Blue Choice PPO', 'products': ['Preferred Provider Option Plus Medical']}
    value = collection_guidance.build(result)
    assert value['network'] == 'No provider-plan network match'
    assert value['network_source'] == 'No exact product and rendering-provider link to the Blue Choice PPO agreement'


def test_out_of_network_benefit_row_does_not_establish_provider_tier():
    result = scenario()
    result['benefits'].update(network_status='out_of_network', network_source=None)
    terms_only = collection_guidance.build(result)
    assert terms_only['network'] == 'Not reported'
    assert terms_only['network_source'] == 'The plan returned out-of-network benefit terms without establishing this provider tier'
    result['benefits']['network_source'] = 'payer_participation_message'
    provider_specific = collection_guidance.build(result)
    assert provider_specific['network'] == 'Out of network'
    assert provider_specific['network_source'] == 'Payer statement about the requesting provider'
    result['benefits']['network_source'] = 'clinic_nonparticipation_rule'
    clinic_rule = collection_guidance.build(result)
    assert clinic_rule['network'] == 'Out of network'
    assert clinic_rule['network_source'] == 'Current scoped clinic nonparticipation rule'
    assert clinic_rule['amount_cents'] is None
    result['network_evidence'] = {'source': 'clinic_admin_attestation'}
    attested = collection_guidance.build(result)
    assert attested['network_source'].startswith('Clinic administrator attestation')


def test_missing_deductible_can_use_the_actual_copay_as_partial_advance_with_explanation():
    result = scenario()
    result['price_range'].update(complete=False)
    terms = result['price_range']['lines'][0]['benefits']
    terms.update(copay_cents=6300, copay_period='DAY', coinsurance_percent='0', oop_remaining_cents=100000)
    value = collection_guidance.build(result)
    assert value['amount_cents'] == 6300 and value['basis'] == 'office_copay'
    assert any('did not establish whether the deductible applies' in text for text in value['assumptions'])
    terms['copay_cents'] = 2900
    assert collection_guidance.build(result)['amount_cents'] == 2900
    result['price_range']['lines'][0]['allowed_cents'] = 2100
    assert collection_guidance.build(result)['amount_cents'] == 2900
    terms['deductible_applies'] = True
    assert collection_guidance.build(result)['basis'] == 'missing_collection_inputs'


@pytest.mark.parametrize('legacy_cash_fallback', [False, True])
def test_saved_collection_rechecks_new_library_requirement_before_display(legacy_cash_fallback):
    result = scenario()
    result.update(payer='UnitedHealthcare', service_date='2026-10-15',
                  codes=[{'id': 'office', 'code': '99203', 'units': 1}],
                  plan_details={'stedi': {'names': ['Choice Plus']}},
                  insurance_details={'member_id': 'synthetic-member'}, requirement_sources=[])
    if legacy_cash_fallback:
        result.update(payment_mode='cash', cash_fallback={'reason': 'older automatic choice'})
    case = {'previsit_context': {'result': result, 'payer_id': 'synthetic-payer',
                                 'inputs': {'service_date': '2026-10-15'}, 'source': {}}}
    document = {'id': 'new-matrix', 'kind': 'plan_matrix', 'sha256': 'synthetic-hash',
                'extraction_summary': {'status': 'usable'}}
    decision = {'referral': {'status': 'Required'},
                'authorization': {'status': 'Not required'},
                'procedures': [{'code': '99203', 'referral': {'status': 'Required'}}]}
    with patch('app.api.routers.commercial_flow.commercial_previsit_status._recheck_saved_clinic_pricing'), \
         patch.object(api.staff_store, 'list_library', return_value=[document]), \
         patch.object(api.staff_store, 'get_library', return_value=document), \
         patch.object(api.commercial_store, 'list_connections', return_value=[
             {'stedi_payer_id': 'synthetic-payer', 'rules': {'collection_policy': ADVANCE_POLICY}}]), \
             patch.object(api.commercial_store, 'list_cpt_requirements', return_value=[]), \
         patch.object(api.contract_requirements, 'evaluate', return_value=decision) as evaluate, \
         patch.object(api, '_requirement_candidates', return_value=[]):
        reopened = api._previsit_result(case, 'clinic')
    assert evaluate.called
    assert reopened.get('payment_mode') != 'cash'
    assert reopened['benefits']['active'] is True
    assert reopened['collection_guidance']['amount_cents'] == 3800
    assert reopened['requirement_evidence']['referral']['status'] == 'Required'
    assert 'requirement_evidence' not in result


def test_saved_legacy_default_zero_is_rebuilt_from_evidence():
    result = {'benefits': {}, 'collection_guidance': {'amount_cents': 0, 'status': 'deferred'}}
    value = api._previsit_result({'previsit_context': {'result': result}})
    assert value['collection_guidance']['amount_cents'] is None
    assert value['collection_guidance']['basis'] == 'missing_collection_inputs'


def test_saved_active_blue_cross_fallback_reopens_as_insurance():
    result = scenario()
    result.update(payer='Blue Cross Blue Shield TX', payment_mode='cash',
                  cash_fallback={'reason': 'old automatic fallback'},
                  service_date='2026-10-20')
    case = {'previsit': {'request_state': 'complete'},
            'previsit_context': {'result': result, 'payer_id': 'blue-route',
                                 'inputs': {'service_date': '2026-10-20'}, 'source': {}}}
    with patch.object(api.commercial_store, 'list_connections', return_value=[]):
        reopened = api._previsit_result(case, 'clinic')
    assert reopened['payment_mode'] == 'insurance'
    assert 'cash_fallback' not in reopened
    assert reopened['benefits']['active'] is True
    case['visit_review'] = {'payment_mode': 'cash'}
    with patch.object(api.commercial_store, 'list_connections', return_value=[]):
        assert api._previsit_result(case, 'clinic')['payment_mode'] == 'cash'
    case.pop('visit_review')
    result['benefits']['active'] = False
    with patch.object(api.commercial_store, 'list_connections', return_value=[]):
        assert api._previsit_result(case, 'clinic')['payment_mode'] == 'cash'


def test_preview_office_copay_can_collect_once_across_em_alternatives():
    result = scenario()
    result['payer'] = 'Blue Cross Blue Shield TX'
    result['collection_policy'] = COPAY_POLICY
    result['service_selection_status'] = 'preview'
    result['price_range'] = {'mode': 'alternatives', 'complete': False,
        'lines': [{'id': str(code), 'code': str(code), 'units': 1,
                   'benefits': {'active': True, 'network_status': 'in_network',
                                'copay_cents': 2500, 'copay_period': 'VISIT',
                                'coinsurance_percent': '0', 'oop_remaining_cents': 130439}}
                  for code in range(99202, 99206)]}
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 2500
    assert guidance['basis'] == 'office_copay'


def test_aetna_common_specialist_copay_collects_without_selected_new_patient_level():
    result = scenario(3000)
    result.update(payer='Aetna', payment_mode='insurance', collection_policy=None,
                  nmct_fixed_office_copay_advance_enabled=True,
                  service_selection_status='preview', selected_ids=[],
                  plan_details={'stedi': {'names': ['Aetna Choice POS II']}},
                  appointment_context={'place_of_service': '11'})
    source = {'id': 'office-copay', 'kind': 'copay', 'amount_cents': 3000,
              'service_type_code': '98', 'network': 'IN_NETWORK',
              'coverage_level': 'EMPLOYEE_ONLY', 'places_of_service': ['11'],
              'payer_note': 'Specialist Visit or Evaluation'}
    line = result['price_range']['lines'][0]
    line.update(allowed_cents=9325, allowed_basis='aetna_fee_schedule',
                rate_resolution={'status': 'RESOLVED'}, modifiers=[])
    line['benefits'].update(copay_cents=3000, copay_id='office-copay',
                            reported_options=[source], copay_period='VISIT',
                            deductible_applies=False, coinsurance_percent='0',
                            oop_remaining_cents=535110)
    result['price_range'].update(mode='alternatives', lines=[
        {**deepcopy(line), 'id': str(code), 'code': str(code)}
        for code in (99203, 99204, 99205)])
    result['benefits']['service_date_matches'] = True
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 3000
    assert guidance['collection_rule']['mode'] == 'aetna_common_office_copay_advance'
    assert guidance['payer_reported_office_copay_cents'] == 3000
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 3000
    assert collection_guidance.build(result, {'payments': {
        'reference': 'synthetic-receipt', 'amount_cents': 500}})['amount_cents'] == 3000
    assert collection_guidance.build(result, {'payments': {
        'reference': 'synthetic-paid-in-full', 'amount_cents': 3500}})['amount_cents'] == 3000
    for change in ('other_copay', 'other_source', 'missing_fee', 'telemedicine',
                   'other_payer', 'wrong_date', 'card_conflict'):
        changed = deepcopy(result)
        if change == 'other_copay':
            changed['price_range']['lines'][0]['benefits']['copay_cents'] = 2500
        elif change == 'other_source':
            changed['price_range']['lines'][0]['benefits']['copay_id'] = 'different'
        elif change == 'missing_fee':
            changed['price_range']['lines'][0]['rate_resolution']['status'] = 'RATE_UNAVAILABLE'
        elif change == 'telemedicine':
            changed['appointment_context']['place_of_service'] = '10'
        elif change == 'other_payer':
            changed['benefits']['has_secondary'] = True
        elif change == 'wrong_date':
            changed['benefits']['service_date_matches'] = False
        else:
            changed['card_check'] = {'status': 'conflict', 'conflicts': ['member_id']}
        assert collection_guidance.build(changed)['amount_cents'] is None, change


@pytest.mark.parametrize('change', ['unchanged', 'contract_removed', 'rate_replaced', 'rate_amount_changed', 'profile_changed'])
def test_reopening_saved_estimate_rechecks_current_clinic_pricing(change):
    result = scenario(4800)
    result.update(payer='United Healthcare', payment_mode='insurance', service_date='2026-10-15',
                  calculated_at='2026-10-15T12:00:00+00:00',
                  codes=[{'id': 'office', 'code': '99203', 'units': 1}],
                  plan_details={'stedi': {'names': ['Choice Plus'], 'network_names': ['Choice Plus']}},
                  network_evidence={'document_id': 'original-contract'})
    result['price_range']['lines'][0].update(allowed_basis='clinic_contract', allowed_cents=10000,
                                            unit_allowed_cents=10000, rate_version='original-rate')
    context = {'result': result, 'payer_id': 'uhc-route',
               'inputs': {'service_date': '2026-10-15'}, 'source': {}}
    connection = {'id': 'clinic-uhc', 'stedi_payer_id': 'uhc-route',
                  'status': 'staff_guidance_enabled', 'rules': {'collection_policy': ADVANCE_POLICY}}
    contract_id = 'replacement-contract' if change == 'contract_removed' else 'original-contract'
    rate_id = 'replacement-rate' if change == 'rate_replaced' else 'original-rate'
    rate_cents = 12000 if change == 'rate_amount_changed' else 10000
    with patch.object(api.commercial_store, 'list_connections', return_value=[connection]), \
         patch.object(api, '_previsit_practice_path', return_value=({}, {}, {
             'updated_at': '2026-10-16T12:00:00+00:00' if change == 'profile_changed'
                           else '2026-10-14T12:00:00+00:00'})) as path, \
         patch.object(api, '_network_contract_evidence', return_value={'document_id': contract_id}), \
         patch.object(api.commercial_store, 'matching_rates', return_value=[
                 {'code': '99203', 'modifier': '', 'allowed_cents': rate_cents, 'version_id': rate_id}]):
        reopened = api._previsit_result({'previsit_context': context}, 'clinic')
    assert path.call_args.args[2]['payer_plan_names'] == ['Choice Plus']
    if change in {'unchanged', 'rate_replaced', 'profile_changed'}:
        assert reopened['collection_guidance']['amount_cents'] == 4800
        assert reopened['encounter_summary']['estimated_total_patient_min_cents'] == 4800
    else:
        assert reopened['collection_guidance']['amount_cents'] is None
        assert reopened['benefits']['active'] is True
        assert reopened['encounter_summary']['estimated_total_patient_min_cents'] is None
        assert reopened['price_range']['collection']['amount_cents'] is None
        assert 'rerun' in reopened['payment_explanation']['sentence'].lower()


def test_saved_uhc_fee_schedule_reprices_instead_of_reporting_old_clinic_rate():
    from app.api.routers.commercial_flow.commercial_previsit_status import _recheck_saved_clinic_pricing

    result = scenario(5000)
    result.update(payer='United Healthcare', service_date='2026-11-14',
                  plan_details={'stedi': {'names': ['Choice Plus']}},
                  network_evidence={'document_id': 'synthetic-contract'})
    result['price_range']['lines'][0].update(allowed_basis='clinic_contract',
                                             allowed_cents=10000, unit_allowed_cents=10000,
                                             rate_version='old-clinic-rate')
    case = {'previsit_context': {'result': result, 'payer_id': 'synthetic-route',
            'inputs': {'service_date': '2026-11-14'}, 'source': {}},
            'previsit_raw_object_key': 'x',
            'previsit_raw_sha256': 'x'}
    with patch('app.insurance.payer_fees.schedule_for_result',
               return_value=('uhc', 'commercial')), \
         patch.object(api.commercial_store, 'list_connections', return_value=[]):
        _recheck_saved_clinic_pricing(result, case, 'synthetic-practice')
    assert not result.get('issues')
    assert result['benefits']['network_source'] == 'clinic_library_contract'


def test_saved_rate_change_keeps_current_network_for_fixed_office_copay():
    from app.api.routers.commercial_flow.commercial_previsit_status import _recheck_saved_clinic_pricing

    result = scenario(5000)
    result.update(payer='United Healthcare', service_date='2026-11-14',
                  service_selection_status='preview', service_plan={'recommended_ids': ['office']},
                  codes=[{'id': 'office', 'code': '99213', 'units': 1}],
                  network_evidence={'document_id': 'synthetic-contract'})
    result['identity'] = {'status': 'matched', 'binding': 'synthetic-binding', 'match_version': 2}
    result['benefits'].update(identity=result['identity'], service_date_matches=True,
        copay_cents=5000, copay_period='VISIT', deductible_applies=False,
        coinsurance_percent='0', oop_remaining_cents=337064)
    result['price_range']['lines'][0].update(code='99213', allowed_basis='clinic_contract',
        allowed_cents=10000, unit_allowed_cents=10000, rate_version='old-rate',
        benefits=dict(result['benefits']), rate_resolution={'status': 'RESOLVED'})
    case = {'previsit_context': {'result': result, 'payer_id': 'synthetic-route',
            'inputs': {'service_date': '2026-11-14'}, 'source': {}}}
    connection = {'id': 'synthetic-connection', 'stedi_payer_id': 'synthetic-route',
                  'status': 'staff_guidance_enabled'}
    with patch('app.insurance.payer_fees.schedule_for_result', return_value=None), \
         patch.object(api.commercial_store, 'list_connections', return_value=[connection]), \
         patch.object(api, '_previsit_practice_path', return_value=({}, {}, {})), \
         patch.object(api, '_network_contract_evidence',
                      return_value={'document_id': 'synthetic-contract'}), \
         patch.object(api.commercial_store, 'matching_rates', return_value=[{
             'code': '99213', 'modifier': '', 'allowed_cents': 12000,
             'version_id': 'new-rate'}]):
        _recheck_saved_clinic_pricing(result, case, 'synthetic-practice')
    assert result['price_range']['lines'][0]['allowed_cents'] is None
    assert result['benefits']['network_source'] == 'clinic_library_contract'
    assert collection_guidance.build(result)['amount_cents'] == 5000


def test_saved_config_timestamp_alone_does_not_invalidate_matching_contract_and_rate():
    from app.api.routers.commercial_flow.commercial_previsit_status import _recheck_saved_clinic_pricing

    result = scenario(5000)
    result.update(calculated_at='2026-12-01T10:00:00Z',
                  network_evidence={'document_id': 'synthetic-contract'})
    result['price_range']['lines'][0].update(code='99203', allowed_basis='clinic_contract',
        allowed_cents=10117, unit_allowed_cents=10117, rate_resolution={'status': 'RESOLVED'})
    case = {'previsit_context': {'result': result, 'payer_id': 'synthetic-route',
            'inputs': {'service_date': '2026-12-02'}, 'source': {}}}
    connection = {'id': 'synthetic-connection', 'stedi_payer_id': 'synthetic-route',
                  'status': 'staff_guidance_enabled'}
    current = {'updated_at': '2026-12-01T11:00:00Z'}
    with patch('app.insurance.payer_fees.schedule_for_result', return_value=None), \
         patch.object(api.commercial_store, 'list_connections', return_value=[connection]), \
         patch.object(api, '_previsit_practice_path', return_value=({}, current, current)), \
         patch.object(api, '_network_contract_evidence',
                      return_value={'document_id': 'synthetic-contract'}), \
         patch.object(api.commercial_store, 'matching_rates', return_value=[{
             'code': '99203', 'modifier': '', 'allowed_cents': 10117}]):
        _recheck_saved_clinic_pricing(result, case, 'synthetic-practice')
    assert result['price_range']['lines'][0]['allowed_cents'] == 10117
    assert not result.get('issues')


def test_saved_unpriced_visit_does_not_claim_its_old_rate_changed():
    from app.api.routers.commercial_flow.commercial_previsit_status import _recheck_saved_clinic_pricing

    result = scenario(5000)
    result['price_range']['lines'][0].update(allowed_basis='clinic_contract',
        allowed_cents=None, unit_allowed_cents=None, calculation=None,
        rate_resolution={'status': 'RATE_UNAVAILABLE'})
    case = {'previsit_context': {'result': result, 'payer_id': 'synthetic-route',
            'inputs': {'service_date': '2026-12-02'}, 'source': {}}}
    with patch.object(api.commercial_store, 'list_connections', return_value=[]):
        _recheck_saved_clinic_pricing(result, case, 'synthetic-practice')
    assert result['benefits']['network_source'] == 'clinic_library_contract'
    assert not result.get('issues')


def test_saved_contract_recheck_uses_the_same_patient_bound_payer_product_as_initial_pricing():
    result = scenario(4800)
    result['benefits']['service_date_matches'] = True
    result.update(payer='United Healthcare', payment_mode='insurance',
                  calculated_at='2026-10-15T12:00:00+00:00',
                  codes=[{'id': 'office', 'code': '99203', 'units': 1}],
                  plan_details={'stedi': {'names': ['UHC Complete Regional PPO Medicare Advantage']}},
                  network_evidence={'document_id': 'regional-contract'},
                  billing_protection={'status': 'not_qmb', 'reference': 'synthetic member verification',
                      'verified_at': '2026-10-15T11:00:00Z', 'identity_binding': 'synthetic-current-binding'})
    result['price_range']['lines'][0].update(allowed_basis='clinic_contract', allowed_cents=10000,
                                            unit_allowed_cents=10000, rate_version='regional-rate')
    case = {'previsit_context': {'result': result, 'payer_id': 'uhc-route',
            'inputs': {'service_date': '2026-10-15'},
            'source': {'plan': 'United Healthcare'}}}
    connection = {'id': 'clinic-uhc', 'stedi_payer_id': 'uhc-route',
                  'status': 'staff_guidance_enabled', 'rules': {'collection_policy': ADVANCE_POLICY}}
    with patch.object(api.commercial_store, 'list_connections', return_value=[connection]), \
         patch.object(api, '_previsit_practice_path', return_value=({}, {}, {})) as path, \
         patch.object(api, '_network_contract_evidence', return_value={'document_id': 'regional-contract'}), \
         patch.object(api.commercial_store, 'matching_rates', return_value=[
             {'code': '99203', 'modifier': '', 'allowed_cents': 10000, 'version_id': 'regional-rate'}]):
        reopened = api._previsit_result(case, 'clinic')
    assert path.call_args.args[2]['plan'] == 'UHC Complete Regional PPO Medicare Advantage'
    assert reopened['collection_guidance']['amount_cents'] == 4800


def test_saved_emg_cost_is_withheld_when_old_calculation_or_new_payer_order_invalidates_it():
    result = scenario(5000)
    result['emg_option'] = {'requested': True, 'included': False, 'total_min_cents': 0,
                            'total_max_cents': 0, 'additional_min_cents': 0, 'additional_max_cents': 0,
                            'scenario_count': 1, 'message': 'Old collection-based testing total.'}
    reopened = api._previsit_result({'previsit_context': {'result': result}})
    assert reopened['emg_option']['requested'] is True
    assert reopened['emg_option']['total_min_cents'] is None
    result['emg_option']['calculation_version'] = 2
    result['recovery'] = {'reason_code': 'multiple_active_policies'}
    reopened = api._previsit_result({'previsit_context': {'result': result}})
    assert reopened['emg_option']['total_min_cents'] is None
    result.pop('recovery')
    result['emg_option']['total_min_cents'] = 7000
    result['emg_option']['total_max_cents'] = 7000
    reopened = api._previsit_result({'previsit_context': {'result': result}})
    assert reopened['emg_option']['total_min_cents'] == 7000


def test_surname_warning_does_not_hide_returned_benefits_or_block_amount():
    result = scenario(4800)
    result['identity'] = {'status': 'warning', 'binding': 'synthetic-current-binding', 'match_version': 2,
                          'message': 'Payer surname differs; first name, date of birth and member ID match.'}
    assert collection_guidance.build(result)['amount_cents'] == 4800
    assert result['benefits']['active'] is True


def test_emg_comparison_uses_shared_balances_and_never_adds_a_second_visit_copay():
    from test_visit_estimate import payload, DAY
    from app.insurance import cpt_rules
    raw = payload()
    codes = [{'id': 'office', 'code': '99203', 'units': 1}]
    rates = [{'code': code, 'allowed_cents': 10000} for code in ['99203', *cpt_rules.NCS_CODES, '95885', '95886']]
    result = {'codes': codes, 'benefits': commercial.normalize_stedi_271(raw, '98', True),
              'identity': {'status': 'warning', 'binding': 'synthetic-current-binding', 'match_version': 2},
              'collection_policy': ADVANCE_POLICY}
    result['benefits']['network_source'] = 'clinic_library_contract'
    result['price_range'] = visit_estimate.price_lines(codes, rates, result['benefits'], {}, payload=raw, service_date=DAY)
    option = collection_guidance.emg_option(result, rates, {'cost_share': 'payer_returned'}, raw, DAY, {'emg_required': True})
    assert option['scenario_count'] == 56
    assert option['additional_min_cents'] == option['additional_max_cents'] == 2000
    assert option['total_min_cents'] == option['total_max_cents'] == 8000
    assert not option['included']
    with_payment = collection_guidance.emg_option(result, rates, {'cost_share': 'payer_returned'}, raw, DAY,
        {'emg_required': True, 'payments': {'reference': 'synthetic-receipt', 'amount_cents': 1500}})
    assert with_payment['additional_min_cents'] == 2000
    assert with_payment['total_min_cents'] == 8000
    assert collection_guidance.emg_option(result, [], {'cost_share': 'payer_returned'}, raw, DAY, {})['scenario_count'] == 0
    assert collection_guidance.emg_option(result, [], {'cost_share': 'payer_returned'}, raw, DAY, {'emg_required': True})['total_min_cents'] is None
    # Explicit testing is priced once, with its actual quantity.
    result['codes'] += [{'id': code, 'code': code, 'units': 1} for code in ['95907', '95886']]
    exact = collection_guidance.emg_option(result, rates, {'cost_share': 'payer_returned'}, raw, DAY, {})
    assert exact['included'] and exact['scenario_count'] == 1 and exact['total_max_cents'] == 8000
    # Zero is allowed only when the payer actually reports an exhausted balance.
    raw['benefitsInformation'][2]['benefitAmount'] = '0'
    result['benefits'] = commercial.normalize_stedi_271(raw, '98', True)
    result['benefits']['network_source'] = 'clinic_library_contract'
    zero = collection_guidance.emg_option(result, rates, {'cost_share': 'payer_returned'}, raw, DAY, {})
    assert zero['additional_max_cents'] == zero['total_max_cents'] == 0


def test_emg_scenario_does_not_treat_deferred_checkin_as_zero_patient_cost():
    from test_visit_estimate import payload, DAY
    from app.insurance import cpt_rules
    raw = payload()
    codes = [{'id': 'office', 'code': '99203', 'units': 1}]
    rates = [{'code': code, 'allowed_cents': 10000} for code in ['99203', *cpt_rules.NCS_CODES, '95885', '95886']]
    benefits = commercial.normalize_stedi_271(raw, '98', True)
    result = {'codes': codes, 'benefits': benefits, 'identity': {'status': 'matched', 'binding': 'synthetic-current-binding', 'match_version': 2},
              'recovery': {'reason_code': 'multiple_active_policies'},
              'collection_policy': {'mode': 'defer_to_claim', 'approved_by': 'clinic-admin',
                                    'approved_at': '2026-10-01T12:00:00Z', 'reference': 'policy-1'}}
    result['price_range'] = visit_estimate.price_lines(codes, rates, benefits, {}, payload=raw, service_date=DAY)
    option = collection_guidance.emg_option(result, rates, {'cost_share': 'payer_returned'}, raw, DAY,
                                            {'emg_required': True})
    assert option['total_min_cents'] is None
    assert option['additional_min_cents'] is None
    result.pop('collection_policy')
    result['recovery'] = {}
    result['billing_note'] = {'kind': 'no_collection'}
    note_option = collection_guidance.emg_option(result, rates, {'cost_share': 'payer_returned'}, raw, DAY,
                                                 {'emg_required': True})
    assert note_option['total_min_cents'] is None

def test_saved_config_timestamp_alone_does_not_invalidate_matching_contract_and_rate():
    from app.api.routers.commercial_flow.commercial_previsit_status import _recheck_saved_clinic_pricing

    result = scenario(5000)
    result.update(calculated_at='2026-12-01T10:00:00Z',
                  network_evidence={'document_id': 'synthetic-contract'})
    result['price_range']['lines'][0].update(code='99203', allowed_basis='clinic_contract',
        allowed_cents=10117, unit_allowed_cents=10117, rate_resolution={'status': 'RESOLVED'})
    case = {'previsit_context': {'result': result, 'payer_id': 'synthetic-route',
            'inputs': {'service_date': '2026-12-02'}, 'source': {}}}
    connection = {'id': 'synthetic-connection', 'stedi_payer_id': 'synthetic-route',
                  'status': 'staff_guidance_enabled'}
    current = {'updated_at': '2026-12-01T11:00:00Z'}
    with patch('app.insurance.payer_fees.schedule_for_result', return_value=None), \
         patch.object(api.commercial_store, 'list_connections', return_value=[connection]), \
         patch.object(api, '_previsit_practice_path', return_value=({}, current, current)), \
         patch.object(api, '_network_contract_evidence',
                      return_value={'document_id': 'synthetic-contract'}), \
         patch.object(api.commercial_store, 'matching_rates', return_value=[{
             'code': '99203', 'modifier': '', 'allowed_cents': 10117}]):
        _recheck_saved_clinic_pricing(result, case, 'synthetic-practice')
    assert result['price_range']['lines'][0]['allowed_cents'] == 10117
    assert not result.get('issues')

def test_saved_unpriced_visit_does_not_claim_its_old_rate_changed():
    from app.api.routers.commercial_flow.commercial_previsit_status import _recheck_saved_clinic_pricing

    result = scenario(5000)
    result['price_range']['lines'][0].update(allowed_basis='clinic_contract',
        allowed_cents=None, unit_allowed_cents=None, calculation=None,
        rate_resolution={'status': 'RATE_UNAVAILABLE'})
    case = {'previsit_context': {'result': result, 'payer_id': 'synthetic-route',
            'inputs': {'service_date': '2026-12-02'}, 'source': {}}}
    with patch.object(api.commercial_store, 'list_connections', return_value=[]):
        _recheck_saved_clinic_pricing(result, case, 'synthetic-practice')
    assert result['benefits']['network_source'] == 'clinic_library_contract'
    assert not result.get('issues')


def test_bcbstx_uncoded_botox_injection_uses_only_sourced_refundable_copay():
    result = scenario()
    result.update(payment_mode='insurance', payer='Blue Cross Blue Shield Tx',
        stedi_payer={'id': 'QDTRP'}, service_date='2026-12-02', checked_at='2026-12-02T05:30:00Z',
        requested_service_types=['98', '1', '2'],
        appointment_context={'place_of_service': '11', 'appointment_type': 'Botox Injection'},
        plan_details={'stedi': {'names': ['PREFERRED PROVIDER OPTION MEDICAL']}},
        service_plan={'kind': 'botox', 'recommended_ids': []}, service_selection_status='preview',
        codes=[], selected_ids=[], botox_review={}, separate_em_planned=False)
    result['benefits'].update(identity=result['identity'], network_source='clinic_group_agreement',
        service_date_matches=True, has_secondary=False, reported_options=[
            {'id': 'injection-copay', 'kind': 'copay', 'service_type_code': 'BY',
             'coverage_level': 'INDIVIDUAL', 'network': 'IN_NETWORK', 'places_of_service': ['11'],
             'plan_association': 'medical', 'plan_index': 0, 'time_period': 'DAY',
             'payer_note': 'INJECTIONS - PROFESSIONAL', 'amount_cents': 5000},
            {'id': 'injection-coinsurance', 'kind': 'coinsurance', 'service_type_code': 'BY',
             'coverage_level': 'INDIVIDUAL', 'network': 'IN_NETWORK', 'places_of_service': ['11'],
             'plan_association': 'medical', 'plan_index': 0,
             'payer_note': 'INJECTIONS - PROFESSIONAL', 'percent': '0'},
            {'id': 'surgery-coinsurance', 'kind': 'coinsurance', 'service_type_code': '2',
             'coverage_level': 'INDIVIDUAL', 'network': 'IN_NETWORK', 'places_of_service': ['11'],
             'plan_association': 'medical', 'plan_index': 0,
             'payer_note': 'SURGERY - PROFESSIONAL', 'percent': '10'},
            {'id': 'individual-oop', 'kind': 'out_of_pocket', 'service_type_code': '30',
             'coverage_level': 'INDIVIDUAL', 'network': 'IN_NETWORK', 'time_period': 'REMAINING',
             'plan_association': 'medical', 'plan_index': 0, 'amount_cents': 278512},
            {'id': 'family-oop', 'kind': 'out_of_pocket', 'service_type_code': '30',
             'coverage_level': 'FAMILY', 'network': 'IN_NETWORK', 'time_period': 'REMAINING',
             'plan_association': 'medical', 'plan_index': 0, 'amount_cents': 423686}])
    result['price_range'].update(complete=False, patient_min_cents=None, patient_max_cents=None,
                                 lines=[], service_issues=['No billable CPT is selected.'])
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 5000
    assert guidance['basis'] == 'injection_copay_advance'
    assert guidance['collection_rule']['mode'] == 'bcbstx_botox_injection_copay_advance'
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 5000
    assert 'refundable' in amount_explanation.build(result, guidance)['sentence'].lower()
    assert collection_guidance.build(result, {'payments': {'amount_cents': 1000, 'reference': 'synthetic-ledger'}})['amount_cents'] == 5000
    for index, mutation in enumerate((
        lambda value: value['benefits']['reported_options'][0].update(amount_cents=None),
        lambda value: value['benefits']['reported_options'][0].update(payer_note='OFFICE VISIT - PROFESSIONAL'),
        lambda value: value['benefits']['reported_options'].append({
            'kind': 'copay', 'service_type_code': 'BY', 'coverage_level': 'INDIVIDUAL',
            'network': 'IN_NETWORK', 'places_of_service': ['11'], 'plan_association': 'medical',
            'plan_index': 0, 'payer_note': 'OTHER INJECTION', 'amount_cents': 5500}),
        lambda value: value['benefits']['reported_options'][1].update(percent='10'),
        lambda value: value['benefits']['reported_options'][3].update(amount_cents=0),
        lambda value: value['benefits']['reported_options'][4].update(plan_index=1),
        lambda value: value['benefits'].update(has_secondary=True),
        lambda value: value['benefits'].update(network_conflict=True),
        lambda value: value['benefits'].update(service_date_matches=False),
        lambda value: value['benefits'].update(source_errors=[{'kind': 'invalid_source'}]),
        lambda value: value['plan_details']['stedi'].update(names=['OTHER PRODUCT']),
        lambda value: value['appointment_context'].update(appointment_type='Botox follow-up'),
        lambda value: value.update(codes=[{'id': 'procedure', 'code': '64612', 'units': 1}]),
        lambda value: value.update(separate_em_planned=True),
        lambda value: value.update(reference_benefits={'active': True}),
        lambda value: value.update(eligibility_request_state='pending'),
    )):
        blocked = deepcopy(result)
        mutation(blocked)
        assert collection_guidance.build(blocked)['amount_cents'] is None, index
    deferred = deepcopy(result)
    deferred['collection_policy']['mode'] = 'defer_to_claim'
    assert collection_guidance.build(deferred)['amount_cents'] == 0


@pytest.mark.parametrize('code', ['99203', '99204'])
def test_nmct_choice_plus_specialist_visit_copay_without_allowance(code):
    result = scenario()
    result.pop('collection_policy')
    result.update(payer='United Healthcare', payment_mode='insurance', service_date='2026-12-10',
        appointment_context={'place_of_service': '11'}, nmct_fixed_office_copay_advance_enabled=True,
        plan_details={'stedi': {'names': [], 'network_names': ['UNITEDHEALTHCARE CHOICE PLUS'],
                                'group_number': 'synthetic'}})
    result['benefits'].update(coverage_evidence={'status': 'ACTIVE', 'start': '2026-01-01', 'end': '2026-12-31'})
    price = result['price_range']
    price.update(complete=False, patient_min_cents=None, patient_max_cents=None)
    line = price['lines'][0]
    line.update(code=code, calculation=None, allowed_cents=None, rate_resolution={'status': 'RATE_UNAVAILABLE'})
    line['benefits'].update(copay_cents=4000, coinsurance_percent='0', deductible_applies=False,
        oop_remaining_cents=120000, copay_period='VISIT', copay_id='specialist',
        reported_options=[{'id': 'specialist', 'kind': 'copay', 'service_type_code': '98',
            'amount_cents': 4000, 'network': 'IN_NETWORK', 'time_period': 'VISIT',
            'coverage_level': 'INDIVIDUAL', 'payer_note': 'PHY VISIT - SPECIALIST'}])
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 4000
    assert guidance['copay_type'] == 'Specialist office visit'
    paid = {'payments': {'reference': 'receipt', 'amount_cents': 4500}}
    assert collection_guidance.build(result, paid)['amount_cents'] == 4000
    result['benefits']['coverage_evidence']['end'] = '2026-12-01'
    assert collection_guidance.build(result)['amount_cents'] in {None, 0}



@pytest.mark.parametrize('copay,remaining,paid,expected,label', [
    ('35', '1500', 0, 3500, 'Specialist office visit'),
    ('0', '1500', 0, 3600, None),
    (None, '1500', 0, 3600, None),
    ('35', '0', 0, 0, None),
])
def test_nmct_booked_stedi_cost_share_priority(copay, remaining, paid, expected, label):
    payload = office_coinsurance_payload()
    rows = payload['plans'][0]['benefits']
    if copay is None:
        rows.pop('coPayment')
    else:
        rows['coPayment'][0]['amount'] = copay
    rows['deductible'][0]['amount'] = '20'
    rows['outOfPocket'][0]['amount'] = remaining
    day = '2026-10-07'
    benefits = commercial.normalize_stedi_271(payload, '98', False, service_date=day, provider_npi='1234567890')
    codes = [{'code': '99213', 'id': 'office', 'units': 1}]
    price = visit_estimate.price_lines(codes, [{'code': '99213', 'allowed_cents': 10000}], benefits,
        {'cost_share': 'payer_returned', 'nmct_visit_copay': True, 'provider_npi': '1234567890',
         'place_of_service': '11'}, payload=payload, service_date=day)
    result = {**scenario(), 'codes': codes, 'payment_mode': 'insurance', 'benefits': benefits,
              'price_range': price, 'nmct_fixed_office_copay_advance_enabled': True,
              'service_selection_status': 'approved'}
    review = {'payments': {'reference': 'synthetic', 'amount_cents': paid}}
    guidance = collection_guidance.build(result, review)
    assert guidance['amount_cents'] == expected
    assert guidance.get('copay_type') == label
    assert encounter_summary.build({**result, 'collection_guidance': guidance}, review)['collect_today_cents'] == expected
    assert guidance['requirements'] == {'referral': 'Not required', 'authorization': 'Not required'}



def test_booked_visit_copay_type_from_encounter_row_without_selected_office_cpt():
    result = scenario()
    result.update(payment_mode='insurance', appointment_id='booked', eligibility_request_state='complete',
                  service_date='2026-12-10', appointment_context={'place_of_service': '11'},
                  nmct_fixed_office_copay_advance_enabled=True, plan_details={'stedi': {'names': ['Example PPO']}})
    result['price_range'] = {'mode': 'services', 'lines': []}
    result['benefits'].update(oop_remaining_cents=80000, reported_options=[
        {'id': 'office', 'kind': 'copay', 'service_type_code': '98', 'amount_cents': 3500,
         'network': 'IN_NETWORK', 'time_period': 'VISIT', 'coverage_level': 'INDIVIDUAL',
         'payer_note': 'Office visit primary care'}])
    guidance = collection_guidance.build(result)
    assert guidance['basis'] == 'visit_copay_advance'
    assert guidance['amount_cents'] == 3500
    assert guidance['copay_type'] == 'Primary care office visit'


@pytest.mark.parametrize('balance, prior_day, expected', [(0, True, 0), (0, False, 0), (8000, False, 3500)])
def test_booked_aetna_specialist_benefit_and_member_limit(balance, prior_day, expected):
    result = scenario()
    result.update(payer='Aetna', payment_mode='insurance', appointment_id='booked',
        eligibility_request_state='complete', service_date='2026-12-10',
        appointment_context={'place_of_service': '11'}, nmct_fixed_office_copay_advance_enabled=True,
        plan_details={'stedi': {'names': ['Aetna Choice POS II']}})
    result['benefits'].update(oop_remaining_cents=balance, oop_id='individual', family_oop_remaining_cents=7500,
        service_date_matches=not prior_day, returned_service_dates={'start': '2026-12-09' if prior_day else '2026-12-10'},
        reported_options=[{'id': 'specialist', 'kind': 'copay', 'service_type_code': '98', 'amount_cents': 3500,
            'network': 'IN_NETWORK', 'coverage_level': 'FAMILY', 'places_of_service': ['11'], 'time_period': '',
            'payer_note': 'GYN Visit,COPAY INCLUDED IN OOP Specialist Visit or Evaluation,COPAY INCLUDED IN OOP'},
            {'id': 'lab', 'kind': 'copay', 'service_type_code': '73', 'amount_cents': 0,
             'network': 'IN_NETWORK', 'coverage_level': 'FAMILY', 'payer_note': 'Outpatient Xray'}])
    result['price_range'] = {'mode': 'services', 'lines': [
        {'code': code, 'id': code, 'units': 1, 'benefits': {'active': True, 'service_date_matches': not prior_day,
            'oop_remaining_cents': balance}} for code in ('95908', '95885')]}
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == expected
    assert guidance['payer_reported_office_copay_cents'] == 3500
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == expected
    if expected:
        assert guidance['visit_copay_evidence']['evidence_ids'] == ['specialist']
    else:
        assert guidance['collection_rule']['mode'] == 'individual_oop_zero_deferral'


@pytest.mark.parametrize('balance, protected, expected', [
    (12000, False, 3500), (0, False, 0), (12000, True, 0),
])
def test_booked_video_copay_is_independent_of_pricing_errors(balance, protected, expected):
    result = scenario()
    result.update(payment_mode='insurance', appointment_id='booked', eligibility_request_state='complete',
                  service_date='2026-12-10', appointment_context={'place_of_service': '10'},
                  nmct_fixed_office_copay_advance_enabled=True, plan_details={'stedi': {'names': ['Example PPO']}})
    result['benefits'].update(oop_remaining_cents=balance, oop_id='member-limit',
                              qmb_status='protected' if protected else 'unknown')
    row = {'id': 'specialist', 'kind': 'copay', 'service_type_code': '98', 'amount_cents': 3500,
           'network': 'IN_NETWORK', 'time_period': '', 'coverage_level': 'INDIVIDUAL', 'payer_note': 'SPECIALIST'}
    line = result['price_range']['lines'][0]
    line.update(code='99213', calculation=None, issues=['Rate unavailable'], conditions=['Unpriced service'])
    line['benefits'].update(copay_cents=3500, copay_id='specialist', oop_remaining_cents=balance,
                            reported_options=[row], unresolved_limit_ids=['unrelated-limit'])
    result['price_range'].update(complete=False, service_issues=['Missing rate'])
    guidance = arrival_zero_default.apply_booked(result, collection_guidance.build(result))
    assert guidance['amount_cents'] == expected
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == expected
    if expected:
        assert guidance['visit_copay_evidence']['evidence_ids'] == ['specialist']
        assert guidance['copay_type'] == 'Telehealth'
