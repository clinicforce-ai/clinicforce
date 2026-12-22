"""A booked visit can have a numeric check-in decision before final CPT selection."""
from copy import deepcopy

import pytest

from app.insurance import amount_explanation, arrival_zero_default, collection_guidance, encounter_summary


def booked_visit():
    identity = {'status': 'matched', 'binding': 'synthetic-member', 'match_version': 2}
    return {
        'appointment_id': 'synthetic-appointment', 'service_date': '2026-12-19',
        'checked_at': '2026-12-18T15:00:00Z', 'eligibility_request_state': 'complete',
        'payer': 'United Healthcare', 'reason': 'DBS', 'payment_mode': 'insurance',
        'nmct_fixed_office_copay_advance_enabled': True, 'identity': identity,
        'appointment_context': {'place_of_service': '11'}, 'card_check': {'status': 'filled_missing'},
        'benefits': {'active': True, 'identity': identity, 'network_status': 'in_network',
                     'network_source': 'clinic_library_contract', 'service_date_matches': None,
                     'coverage_evidence': {'status': 'ACTIVE', 'start': '2026-01-01', 'end': '2026-12-31'},
                     'family_oop_remaining_cents': 0, 'family_oop_zero_applies': True,
                     'family_deductible_remaining_cents': 0, 'oop_remaining_cents': None},
        'plan_details': {'stedi': {'names': ['POS CHOICE PLUS']}},
        'codes': [], 'selected_ids': [], 'service_selection_status': 'preview',
        'available_codes': [{'id': 'programming', 'code': '95983'}, {'id': 'analysis', 'code': '95970'}],
        'service_plan': {'recommended_ids': []},
        'price_range': {'mode': 'services', 'complete': False, 'lines': [], 'service_issues': []},
    }


def check_in(result):
    return arrival_zero_default.apply(result, collection_guidance.build(result))


def test_met_family_cap_does_not_require_a_final_cpt_for_arrival():
    result = booked_visit()
    guidance = check_in(result)
    assert guidance['amount_cents'] == 0
    assert guidance['basis'] == 'claim_after_service'
    assert 'family' in guidance['reason'].lower()
    summary = encounter_summary.build({**result, 'collection_guidance': guidance})
    assert summary['collect_today_cents'] == 0
    assert summary['estimated_total_patient_min_cents'] is None
    assert not summary['integrity_error']
    assert amount_explanation.build(result, guidance)['reason_code'] == 'collection_deferred'
    assert result['codes'] == [] and result['selected_ids'] == []


def test_other_uncoded_booked_visit_with_no_supported_advance_defers_to_claim():
    result = booked_visit()
    result.update(payer='Other insurer', reason='Procedure follow-up')
    result['benefits'].update(family_oop_zero_applies=False, family_oop_remaining_cents=40000)
    guidance = check_in(result)
    assert guidance['amount_cents'] == 0
    assert 'family' not in guidance['reason'].lower()
    assert guidance['basis'] == 'claim_after_service'


@pytest.mark.parametrize('change', [
    lambda r: r.update(appointment_id=None),
    lambda r: r.update(nmct_fixed_office_copay_advance_enabled=False),
    lambda r: r.update(eligibility_request_state='pending'),
    lambda r: r.update(identity={'status': 'review'}),
    lambda r: r['benefits'].update(active=False),
    lambda r: r['benefits'].update(coverage_evidence={'status': 'EXPIRED', 'end': '2026-12-01'}),
    lambda r: r['benefits'].update(network_status='unknown'),
    lambda r: r['benefits'].update(has_secondary=True),
    lambda r: r['benefits'].update(source_errors=[{'kind': 'invalid_calculation'}]),
    lambda r: r.update(refresh_requires_selection=True),
    lambda r: r.update(requirement_evidence={'authorization': {'pa_approval': 'DENIED'}}),
    lambda r: r.update(codes=[{'id': 'analysis', 'code': '95970', 'units': 1}], selected_ids=['analysis']),
])
def test_uncoded_deferral_does_not_override_other_collection_gates(change):
    result = deepcopy(booked_visit())
    change(result)
    guidance = check_in(result)
    assert (guidance.get('collection_rule') or {}).get('reference') != 'NMCT booked visit provisional CPT no-advance rule'


def test_uncoded_visit_policy_is_described_in_both_openapi_operations():
    from app.api.application import app

    paths = app.openapi()['paths']
    prefix = '/api/doctor/insurance/commercial'
    for path, method in [('/appointments/previsit', 'post'), ('/cases/{case_id}/previsit', 'get')]:
        assert 'no selected or priced CPT' in paths[prefix + path][method]['description']


def test_terminal_booked_estimate_always_has_a_nonnegative_arrival_decision():
    result = booked_visit()
    result.update(codes=[{'id': 'office', 'code': '99213', 'units': 1}],
                  selected_ids=['office'], service_plan={'recommended_ids': ['office']})
    result['price_range']['lines'] = [{'id': 'office', 'code': '99213', 'units': 1,
        'allowed_cents': None, 'benefits': {'active': True}}]
    result['benefits'].update(family_oop_zero_applies=False, family_oop_remaining_cents=40000,
                              network_status='unknown')
    guidance = arrival_zero_default.apply_booked(result, collection_guidance.build(result))
    assert guidance['amount_cents'] == 0
    assert guidance['basis'] == 'claim_after_service'
    assert guidance['collection_rule']['reference'] == 'NMCT booked visit claim-first default'
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 0
    assert amount_explanation.build(result, guidance)['reason_code'] == 'collection_deferred'

    result['eligibility_request_state'] = 'pending'
    pending = arrival_zero_default.apply_booked(result, collection_guidance.build(result))
    assert pending['amount_cents'] is None


def test_booked_fallback_does_not_override_supported_amount():
    result = booked_visit()
    guidance = arrival_zero_default.apply_booked(result, collection_guidance.build(result))
    assert guidance['collection_rule']['reference'] == 'NMCT booked visit provisional CPT no-advance rule'
