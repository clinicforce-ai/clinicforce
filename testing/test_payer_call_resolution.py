"""Synthetic, payer-neutral last-resort call guidance."""

from app.insurance.payer_call_resolution import build
from app.insurance.v1_sources import card_fields
from app.api.routers.commercial_estimator import _compare_card_hints


def _result(payer='Aetna'):
    return {
        'payer': payer, 'payment_mode': 'insurance',
        'appointment_context': {'place_of_service': '10'},
        'codes': [{'code': '99213', 'units': 1}],
        'collection_guidance': {'amount_cents': None},
        'benefits': {'active': True, 'network_status': 'unknown'},
        'price_range': {'complete': False},
        'service_selection_status': 'provisional',
    }


def test_non_cigna_uses_patient_linked_card_provider_number():
    fields, evidence = card_fields([(1, 'Provider Services: 1-888-555-1234')])
    assert fields['provider_service_phone'] == '888-555-1234'
    assert evidence['provider_service_phone']['page'] == 1
    result = _result()
    result['card_check'] = {'status': 'matched', 'provider_service_phone': fields['provider_service_phone']}
    call = build(result)
    assert call['contact']['source'] == 'patient_card'
    assert call['contact']['phone'] == '888-555-1234'
    assert call['planned_cpts'] == ['99213']
    assert 'applicable clinic or payer CPT allowance' in call['missing']


def test_other_payer_uses_scoped_clinic_contact_research_when_card_missing():
    result = _result('Blue Cross Blue Shield of Texas')
    result['requirement_evidence'] = {'referral': {
        'contact': 'Provider Phone: 800-555-4321',
        'sources': [{'source_type': 'clinical_library_research'}]}}
    call = build(result)
    assert call['contact']['phone'] == '800-555-4321'
    assert call['contact']['source'] == 'clinic_payer_contact_research'
    assert 'verify' in call['contact']['source_label'].lower()


def test_cigna_official_fallback_and_missing_number_are_explicit():
    assert build(_result('Cigna'))['contact']['phone'] == '800-882-4462'
    unknown = _result('Synthetic Health')
    unknown['card_check'] = {'status': 'conflict', 'provider_service_phone': '888-555-1234'}
    assert build(unknown)['contact']['phone'] is None
    unknown['collection_guidance']['amount_cents'] = 0
    assert build(unknown) is None


def test_invalid_or_conflicting_card_phone_is_not_extracted():
    assert 'provider_service_phone' not in card_fields([(1, 'Provider Services: 1234')])[0]
    assert 'provider_service_phone' not in card_fields([(1, 'Provider Services: 800-555-1111\n'
                                                          'Provider Services: 800-555-2222')])[0]


def test_card_phone_requires_matching_patient_and_policy():
    card = {'status': 'read', 'count': 1, 'fields': {'payer': 'Aetna',
            'member_name': 'Test Patient', 'member_id': 'ABC123', 'group_number': 'GRP123',
            'provider_service_phone': '888-555-1234'}}
    inputs = {'member_id': 'ABC123', 'group_number': 'GRP123',
              'patient': {'patient_first_name': 'Test', 'patient_last_name': 'Patient'},
              'subscriber': {}}
    source = {'payer': 'Aetna', '_patient_id': 'patient-1', 'coverage_id': 'policy-1',
              'active_coverages': 1}
    assert _compare_card_hints(card, inputs.copy(), source)['provider_service_phone'] == '888-555-1234'
    other = {**card, 'fields': {**card['fields'], 'member_name': 'Another Person'}}
    assert 'provider_service_phone' not in _compare_card_hints(other, inputs.copy(), source)
    assert 'provider_service_phone' not in _compare_card_hints(card, inputs.copy(),
                                                                {**source, 'active_coverages': 2})
