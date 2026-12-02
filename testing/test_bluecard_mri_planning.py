"""The fee-based MRI share is visible only as a conditional estimate."""

from copy import deepcopy

from app.insurance.bluecard_mri_planning import estimate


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


def test_office_plus_mri_planning_share_is_positive_but_not_collectable():
    result = estimate(_result(), '2026-12-02')
    assert result['patient_share_cents'] == 5816
    assert result['reference_total_cents'] == 29081
    assert [row['coinsurance_cents'] for row in result['lines']] == [2023, 3793]
    assert 'MRI coinsurance was not returned' in result['message']
    assert 'before collecting' in result['message']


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
