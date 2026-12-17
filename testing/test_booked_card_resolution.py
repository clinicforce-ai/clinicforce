from copy import deepcopy
import hashlib
import json

import pytest

from app.api.routers import commercial_estimator as api
from app.api.routers.commercial_flow.commercial_previsit_card_resolution import (
    confirm_booked_ecw_policy, refresh_saved_booked_ecw_policy,
)
from app.insurance import arrival_zero_default, encounter_summary
from app.insurance.stedi_benefits.selection import select_benefit_rows


@pytest.fixture
def booked():
    day = '2026-11-01'
    inputs = {'service_date': day, 'relationship': '18', 'member_id': 'EXAMPLE01',
              'patient': {'patient_first_name': 'Sample', 'patient_last_name': 'Member',
                          'patient_birth_date': '1980-01-01'}}
    source = {'appointment_id': 'booked', '_patient_id': 'patient', 'coverage_id': 'policy',
              'active_coverages': 1, 'billing_provider': {'npi': '1234567893'}}
    result = {'appointment_id': 'booked', 'service_date': day, 'payment_mode': 'insurance',
              'card_check': {'status': 'conflict', 'conflicts': ['member_id'], 'differences': []},
              'benefits': {'active': True, 'service_date_matches': True,
                           'identity': {'status': 'matched', 'match_version': 2, 'binding': 'sample'}}}
    payload = {'payerId': '84980', 'provider': {'npi': '1234567893'},
               'subscriber': {'firstName': 'Sample', 'lastName': 'Member', 'memberId': 'EXAMPLE01',
                              'dateOfBirth': '19800101'}}
    return result, payload, inputs, source


def test_complete_saved_271_resolves_card_conflict_without_changing_the_ecw_policy(booked, monkeypatch):
    result, payload, inputs, source = booked
    raw = json.dumps(payload).encode()
    case = {'previsit': {'request_state': 'complete'},
            'previsit_context': {'inputs': inputs, 'source': source, 'payer_id': 'QDTRP'},
            'previsit_raw_object_key': 'synthetic-key', 'previsit_raw_sha256': hashlib.sha256(raw).hexdigest()}
    monkeypatch.setattr(api.object_store, 'get_object_bytes', lambda _: raw)
    copy = deepcopy(booked)
    assert not refresh_saved_booked_ecw_policy(result, {**case, 'previsit_raw_sha256': 'bad-hash'})
    assert refresh_saved_booked_ecw_policy(result, case)
    assert result['card_check'] == {'status': 'payer_verified', 'conflicts': [], 'differences': [],
                                    'resolved_conflicts': ['member_id'], 'verified_policy_source': 'ecw'}
    assert (payload, inputs, source) == copy[1:]


@pytest.mark.parametrize('change', [
    lambda r, p, i, s: p['subscriber'].update(memberId='EXAMPLE'),
    lambda r, p, i, s: p['subscriber'].update(firstName='Different'),
    lambda r, p, i, s: p['subscriber'].update(dateOfBirth='19910101'),
    lambda r, p, i, s: p['provider'].update(npi='9876543210'),
    lambda r, p, i, s: p.update(payerId='OTHER'),
    lambda r, p, i, s: s.update(active_coverages=2),
    lambda r, p, i, s: i.update(service_date='2026-11-02'),
    lambda r, p, i, s: r['card_check'].update(alternative_supported=True),
    lambda r, p, i, s: r['benefits'].update(has_secondary=True),
])
def test_unverified_booked_card_keeps_evidence_and_holds_check_in_at_zero(booked, change):
    result, payload, inputs, source = booked
    change(result, payload, inputs, source)
    assert not confirm_booked_ecw_policy(result, payload, inputs, source, 'QDTRP')
    assert result['card_check']['status'] == 'conflict'
    result['eligibility_request_state'] = 'pending'
    guidance = {'amount_cents': None, 'status': 'action_required'}
    result['collection_guidance'] = arrival_zero_default.apply(result, guidance)
    summary = encounter_summary.build(result)
    assert result['collection_guidance']['basis'] == 'claim_after_service'
    assert summary['collect_today_cents'] == 0
    assert summary['estimated_total_patient_max_cents'] is None


def test_walmart_product_keeps_only_specialist_office_row_with_shared_vendor_note():
    note = 'DOCTOR ON DEMAND BY INCLUDED HEALTH TELEHEALTH VISITS ARE PAID AT 100%.'
    def office(amount, messages):
        return {'service': {'value': '98', 'system': 'STC'}, 'network': {'indicator': 'IN_NETWORK'}, 'amount': amount,
                'timePeriod': 'DAY', 'messages': messages}
    rows = [office('0', [note]), office('75', ['SPECIALIST', note]),
            office('5', ['SPECIALIST', 'TELEMEDICINE Specialist visits'])]
    payload = {'payerId': '84980', 'plans': [{
        'name': 'WALMART NATIONAL OFFERINGS PREMIER PPO PLAN FAMILY', 'benefits': {'coPayment': rows}}]}
    def selected(day='2026-11-01', pos='11'):
        return select_benefit_rows(payload, '98', True, procedure_code='99213', service_date=day,
                                   selected_ids=None, office_service_types=None, place_of_service=pos,
                                   visit_context=None, provider_npi=None, provider_specialties=['Neurology'])
    assert [row['benefitAmount'] for row in selected().entries if row['code'] == 'B'] == ['75']
    assert not [row for row in selected('2027-01-01').entries if row['code'] == 'B']
    assert rows[1]['messages'] == ['SPECIALIST', note]
