"""The fee-based MRI share is visible only as a conditional estimate."""

from copy import deepcopy

from app.insurance.bluecard_mri_planning import estimate
from app.insurance import amount_explanation, collection_guidance, encounter_summary


def _result():
    binding = 'synthetic-bound-member'
    identity = {'match_version': 2, 'status': 'matched', 'binding': binding}
    benefits = {
        'active': True, 'network_status': 'in_network',
        'network_source': 'clinic_product_roster',
        'deductible_remaining_cents': 0, 'oop_remaining_cents': 163917,
        'identity': identity,
    }
    lines = []
    refs = []
    codes = []
    for code, fee, service_type, percent, source in (
        ('99203', 10117, '98', '20.0', 'library:synthetic-clinic-upload'),
        ('72195', 18964, '62', None, 'https://www.bcbstx.com/synthetic-fee-schedule'),
    ):
        line_id = f'synthetic-{code}'
        terms = {**benefits, 'resolved_service_type': service_type,
                 'coinsurance_percent': percent, 'copay_cents': None}
        lines.append({'id': line_id, 'code': code, 'units': 1, 'modifiers': [],
                      'benefits': terms})
        refs.append({'id': line_id, 'code': code, 'units': 1, 'modifiers': [],
                     'unit_reference_cents': fee, 'source_reference': source})
        codes.append({'id': line_id, 'code': code, 'units': 1, 'modifiers': []})
    return {
        'payer': 'Blue Cross Blue Shield Tx', 'stedi_payer': {'id': 'QDTRP'},
        'plan_details': {'stedi': {'names': ['SYNTHETIC BLUE PPO']}},
        'identity': identity, 'benefits': benefits,
        'price_range': {'mode': 'services', 'lines': lines},
        'temporary_rate_reference': {'complete': True, 'lines': refs},
        'codes': codes, 'selected_ids': [row['id'] for row in codes],
        'cpt_authorization': {'state': 'complete', 'network': 'in_network',
                              'pos': '11', 'service_date': '2026-12-02',
                              'patient_binding': binding},
    }


def test_office_plus_mri_planning_share_is_positive_and_conditional():
    result = estimate(_result(), '2026-12-02')
    assert result['patient_share_cents'] == 5816
    assert result['reference_total_cents'] == 29081
    assert [row['coinsurance_cents'] for row in result['lines']] == [2023, 3793]
    assert 'MRI coinsurance was not returned' in result['message']
    assert 'approved refundable clinic deposit rule' in result['message']


def test_separate_approved_policy_collects_refundable_share_less_verified_payment():
    result = _result()
    result['service_date'] = '2026-12-02'
    result['fee_proxy_estimate'] = estimate(result, result['service_date'])
    policy = {'mode': 'collect_supported_advance',
              'allow_bluecard_mri_refundable_deposit': True,
              'bluecard_mri_approval_reference': 'Synthetic scoped BlueCard MRI deposit approval',
              'bluecard_mri_approved_at': '2026-12-01T12:00:00Z',
              'approved_by': 'synthetic-admin', 'approved_at': '2026-12-01T12:00:00Z',
              'reference': 'Synthetic scoped BlueCard MRI deposit approval'}
    result['collection_policy'] = policy
    review = {'payments': {'amount_cents': 1000, 'reference': 'synthetic payment'}}
    guidance = collection_guidance.build(result, review)
    assert guidance['amount_cents'] == 4816
    assert guidance['collection_rule']['mode'] == 'bluecard_mri_refundable_deposit'
    assert encounter_summary.build({**result, 'collection_guidance': guidance}, review)['collect_today_cents'] == 4816
    assert 'refund any excess' in guidance['reason']
    assert 'office plus MRI deposit' in amount_explanation.build(result, guidance)['sentence']
    for mutation in ('no_flag', 'secondary', 'different_cpt', 'wrong_patient', 'no_approval', 'no_reference'):
        blocked = deepcopy(result)
        if mutation == 'no_flag':
            blocked['collection_policy']['allow_bluecard_mri_refundable_deposit'] = False
        elif mutation == 'secondary':
            blocked['benefits']['has_secondary'] = True
        elif mutation == 'different_cpt':
            blocked['codes'][1]['code'] = '72196'
            blocked['fee_proxy_estimate'] = estimate(blocked, blocked['service_date'])
        elif mutation == 'wrong_patient':
            blocked['identity']['status'] = 'review'
        elif mutation == 'no_approval':
            blocked['collection_policy']['approved_by'] = ''
        else:
            blocked['collection_policy']['bluecard_mri_approval_reference'] = ''
        if mutation != 'different_cpt':
            blocked['fee_proxy_estimate'] = estimate(blocked, blocked['service_date'])
        assert collection_guidance.build(blocked, review)['amount_cents'] is None, mutation


def test_mri_planning_rejects_misclassified_or_unmatched_evidence():
    for mutation in ('office_mri', 'wrong_patient', 'other_mri', 'secondary', 'deductible'):
        result = deepcopy(_result())
        if mutation == 'office_mri':
            result['price_range']['lines'][1]['benefits']['resolved_service_type'] = '98'
        elif mutation == 'wrong_patient':
            result['cpt_authorization']['patient_binding'] = 'other-member'
        elif mutation == 'other_mri':
            result['codes'][1]['code'] = '72196'
        elif mutation == 'secondary':
            result['benefits']['has_secondary'] = True
        else:
            result['benefits']['deductible_remaining_cents'] = 5000
        assert estimate(result, '2026-12-02') is None, mutation
