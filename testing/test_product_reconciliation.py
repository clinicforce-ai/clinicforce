"""Synthetic product and network evidence must not invent participation."""

import pytest
import asyncio
from contextlib import nullcontext
import hashlib
import json
import re
from types import SimpleNamespace
from unittest.mock import patch

from app.api.routers import commercial_estimator as api
from app.api.routers.commercial_flow import commercial_previsit_pricing as pricing
from app.api.routers.commercial_flow import commercial_previsit_requirements as requirements
from app.api.routers.commercial_flow.commercial_previsit_network_guard import apply_nmct_cigna_ppo_attestation, apply_nmct_contract_absence, recheck_saved_network_evidence, scoped_admin_nonparticipation
from app.api.routers.commercial_flow.commercial_previsit_saved_pricing import _reprice_saved_new_network
from app.insurance import amount_explanation
from app.insurance import collection_guidance
from app.insurance import contract_requirements
from app.insurance import group_contract_support
from app.insurance import network_participation
from app.insurance.identity import patient_plan_applies


DAY = '2026-10-21'


@pytest.fixture(autouse=True)
def empty_library_unless_test_supplies_contract(monkeypatch):
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: [])


@pytest.mark.parametrize('practice_id', [
    network_participation.NMCT_PRACTICE_ID,
    network_participation.NMCT_REGISTERED_PRACTICE_ID,
])
@pytest.mark.parametrize('payer,plan', [
    ('Cigna', 'HMO'), ('Blue Cross', 'PPO'), ('Aetna', 'HMO'),
    ('UnitedHealthcare', 'Regional Medicare Advantage PPO'), ('Other insurer', 'Other product'),
    ('Wellcare', 'Medicare Advantage HMO'),
])
def test_nmct_keeps_unbound_plan_unresolved_without_clinic_contract(monkeypatch, practice_id, payer, plan):
    monkeypatch.setattr(api.commercial_store, 'list_connections', lambda *_: [])
    monkeypatch.setattr(pricing.library_network_exclusions, 'applicable_exclusion',
                        lambda *_: None)
    monkeypatch.setattr(pricing.inventory_certification, 'applicable',
                        lambda *_: None)
    monkeypatch.setattr(pricing, '_attach_temporary_uhc_rates', lambda *_: None)
    monkeypatch.setattr(api.visit_estimate, 'price_lines', lambda *_args, **_kwargs: {'complete': False})
    result = {'payer': payer, 'codes': [], 'issues': []}
    benefits = {'active': True, 'network_status': 'unknown'}
    api._attach_previsit_pricing(result, practice_id, {'service_date': DAY},
                                 {'plan': plan}, 'route', benefits)
    assert benefits['network_status'] == 'unknown'
    assert not network_participation.verified_in_network(benefits)
    assert network_participation.outcome(benefits, result.get('network_evidence') or {}) == 'UNRESOLVED'
    assert result['price_range']['complete'] is False


@pytest.mark.parametrize('payer,documents', [
    ('Wellcare', [{'id': 'synthetic-aetna', 'kind': 'contract', 'payer': 'Aetna'}]),
    ('Other insurer', []),
])
def test_nmct_payer_without_current_contract_is_out_of_network(monkeypatch, payer, documents):
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: documents)
    monkeypatch.setattr(api.commercial_store, 'list_connections', lambda *_: [])
    monkeypatch.setattr(pricing.library_network_exclusions, 'applicable_exclusion', lambda *_: None)
    monkeypatch.setattr(pricing.inventory_certification, 'applicable', lambda *_: None)
    monkeypatch.setattr(api, '_previsit_range', lambda *_args, **_kwargs: ({'complete': False}, []))
    result = {'payer': payer, 'codes': [], 'issues': []}
    benefits = {'active': True, 'service_date_matches': True, 'network_status': 'unknown'}
    api._attach_previsit_pricing(result, 'primary', {'service_date': DAY},
                                 {'payer_plan_bound': True, 'plan': 'Medicare Advantage HMO'}, 'route', benefits)
    assert benefits['network_status'] == 'out_of_network'
    assert benefits['network_source'] == 'clinic_no_insurer_contract'
    assert network_participation.verified_out_of_network(benefits)
    assert network_participation.outcome(benefits, result['network_evidence']) == 'OUT_OF_NETWORK_VERIFIED'
    assert result['network_evidence']['decision'] == 'out_of_network_by_clinic_contract_record'


@pytest.mark.parametrize('previous_source,previous_status', [
    (None, 'unknown'), ('clinic_no_insurer_contract', 'out_of_network'),
])
def test_cigna_clinic_roster_without_plan_contract_does_not_assert_nonparticipation(previous_source, previous_status):
    result = {'payer': 'Cigna'}
    benefits = {'active': True, 'service_date_matches': True,
                'network_status': previous_status, 'network_source': previous_source}
    assert apply_nmct_contract_absence(result, benefits, 'Cigna', None, '2026-11-07', True)
    assert benefits['network_status'] == 'unknown'
    assert not network_participation.verified_out_of_network(benefits)
    assert result['network_evidence']['decision'] == 'lacking_applicable_network_evidence'


def test_cigna_payer_specific_nonparticipation_is_not_overridden_by_roster():
    result = {'payer': 'Cigna'}
    benefits = {'active': True, 'service_date_matches': True,
                'network_status': 'out_of_network', 'network_source': 'payer_participation_message'}
    assert not apply_nmct_contract_absence(result, benefits, 'Cigna', None, '2026-11-07', True)
    assert network_participation.verified_out_of_network(benefits)


def test_nmct_cigna_ppo_clinic_attestation_reprojects_saved_office_provider(monkeypatch):
    from app.api.routers.commercial_flow import commercial_previsit_network_guard as guard
    npi = '1234567890'
    inputs = {'service_date': '2026-11-12', 'place_of_service': '11',
              'rendering_provider': {'npi': npi}}
    source = {'rendering_provider': {'npi': npi}}
    payload = {'provider': {'npi': npi}}
    identity = {'status': 'matched', 'match_version': 2, 'binding': 'synthetic-binding'}
    result = {'payer': 'Cigna', 'plan_details': {'stedi': {'names': ['PPO']}},
              'identity': identity, 'benefits': {'active': True, 'service_date_matches': True,
                  'network_status': 'unknown', 'identity': identity},
              'price_range': {'complete': False, 'lines': []}}
    assert apply_nmct_cigna_ppo_attestation(result, result['benefits'], 'primary',
                                            'Cigna', payload, inputs, source)
    assert result['benefits']['network_source'] == 'clinic_attested_cigna_ppo'
    assert network_participation.verified_in_network(result['benefits'])
    assert result['network_evidence']['source'] == 'clinic_attested_cigna_ppo'
    raw = json.dumps(payload).encode()
    case = {'previsit_context': {'inputs': inputs, 'source': source},
            'previsit_raw_object_key': 'synthetic-protected-response',
            'previsit_raw_sha256': hashlib.sha256(raw).hexdigest()}
    monkeypatch.setattr(guard.object_store, 'get_object_bytes', lambda *_: raw)
    recheck_saved_network_evidence(result, case, 'primary', None)
    assert result['benefits']['network_source'] == 'clinic_attested_cigna_ppo'
    assert result['benefits']['network_status'] == 'in_network'


@pytest.mark.parametrize('change', ['product', 'provider', 'payer_statement', 'date', 'place', 'identity'])
def test_nmct_cigna_ppo_attestation_requires_bound_scope(change):
    npi = '1234567890'
    inputs = {'service_date': '2026-11-12', 'place_of_service': '11',
              'rendering_provider': {'npi': npi}}
    source = {'rendering_provider': {'npi': npi}}
    payload = {'provider': {'npi': npi}}
    identity = {'status': 'matched', 'match_version': 2, 'binding': 'synthetic-binding'}
    result = {'plan_details': {'stedi': {'names': ['PPO']}}, 'identity': identity}
    benefits = {'active': True, 'service_date_matches': True,
                'network_status': 'unknown', 'identity': identity}
    if change == 'product': result['plan_details']['stedi']['names'] = ['Open Access Plus']
    if change == 'provider': payload['provider']['npi'] = '9999999999'
    if change == 'payer_statement': benefits['network_source'] = 'payer_participation_message'
    if change == 'date': inputs['service_date'] = '2026-11-11'
    if change == 'place': inputs['place_of_service'] = '02'
    if change == 'identity': benefits['identity'] = result['identity'] = {}
    assert not apply_nmct_cigna_ppo_attestation(result, benefits, 'primary', 'Cigna',
                                                payload, inputs, source)
    assert benefits['network_status'] == 'unknown'


def test_nmct_connected_payer_without_current_contract_is_out_of_network(monkeypatch):
    monkeypatch.setattr(api.commercial_store, 'list_connections', lambda *_: [
        {'id': 'wellcare-route', 'display_name': 'Wellcare', 'status': 'staff_guidance_enabled',
         'stedi_payer_id': 'route'}])
    monkeypatch.setattr(pricing.library_network_exclusions, 'applicable_exclusion', lambda *_: None)
    monkeypatch.setattr(pricing.inventory_certification, 'applicable', lambda *_: None)
    monkeypatch.setattr(api, '_previsit_practice_path', lambda *_: (_ for _ in ()).throw(
        api.HTTPException(409, 'No exact Wellcare contract path.')))
    monkeypatch.setattr(api, '_previsit_range', lambda *_args, **_kwargs: ({'complete': False}, []))
    result = {'payer': 'Wellcare', 'codes': [], 'issues': []}
    benefits = {'active': True, 'service_date_matches': True, 'network_status': 'unknown'}
    api._attach_previsit_pricing(result, 'primary', {'service_date': DAY},
                                 {'payer_plan_bound': True, 'plan': 'Medicare Advantage HMO'}, 'route', benefits)
    assert benefits['network_status'] == 'out_of_network'
    assert benefits['network_source'] == 'clinic_no_insurer_contract'


@pytest.mark.parametrize('payer,library_payer', [
    ('Blue Cross and Blue Shield of Texas', 'BCBS TX'),
    ('Wellpoint', 'Wellpoint'), ('HealthSmart', 'HealthSmart'),
    ('Cigna', 'Cigna'), ('Humana', 'Humana'), ('MultiPlan', 'MultiPlan'),
    ('United Healthcare', 'UnitedHealthcare'), ('Aetna', 'Aetna'),
    ('Wellcare Health Plans', 'Wellcare'),
    ('Medicare of Texas', 'Medicare of Texas'),
])
@pytest.mark.parametrize('product', ['HMO', 'PPO', 'Medicare Advantage HMO', 'Medicare Advantage PPO'])
def test_nmct_insurer_contract_covers_all_product_families(monkeypatch, payer, library_payer, product):
    document = {'id': 'synthetic-contract', 'kind': 'contract', 'payer': library_payer,
                'label': 'Synthetic insurer agreement', 'effective_from': '2026-01-01'}
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: [document])
    monkeypatch.setattr(api.commercial_store, 'list_connections', lambda *_: [])
    monkeypatch.setattr(pricing.library_network_exclusions, 'applicable_exclusion', lambda *_: None)
    monkeypatch.setattr(pricing.inventory_certification, 'applicable', lambda *_: None)
    monkeypatch.setattr(api.visit_estimate, 'price_lines', lambda *_args, **_kwargs: {'complete': False})
    result = {'payer': payer, 'codes': [], 'issues': []}
    benefits = {'active': True, 'network_status': 'unknown'}
    api._attach_previsit_pricing(result, 'primary', {'service_date': DAY},
                                 {'plan': product}, 'route', benefits)
    assert benefits['network_status'] == 'in_network'
    assert benefits['network_source'] == 'clinic_library_contract'
    assert result['network_evidence']['document_id'] == document['id']
    assert result['price_range']['complete'] is False


def test_nmct_cigna_contract_label_without_payer():
    document = {'id': 'contract', 'kind': 'contract', 'payer': '', 'label': 'cigna contract'}
    assert network_participation.nmct_library_contract([document], 'Cigna', DAY) == document
    for change in ({'kind': 'fee_schedule'}, {'payer': 'Aetna'}, {'label': 'Cigna contract draft'},
                   {'effective_to': '2025-12-31'}):
        assert network_participation.nmct_library_contract([{**document, **change}], 'Cigna', DAY) is None


def test_nmct_expired_contract_does_not_establish_network():
    document = {'id': 'old-contract', 'kind': 'contract', 'payer': 'Cigna',
                'effective_to': '2026-10-20'}
    assert network_participation.nmct_library_contract([document], 'Cigna', DAY) is None


def test_nmct_ambiguous_insurer_name_does_not_select_a_library_contract():
    documents = [{'id': 'synthetic-humana', 'kind': 'contract', 'payer': 'Humana'}]
    assert network_participation.nmct_library_contract(documents, 'Aetna / Humana', DAY) is None


def test_hpi_card_network_label_does_not_replace_nmct_insurer_contract():
    multiplan = {'id': 'synthetic-multiplan', 'kind': 'contract', 'payer': 'MultiPlan'}
    hpi = {'id': 'synthetic-hpi', 'kind': 'contract', 'payer': 'Health Plans Incorporated'}
    assert network_participation.nmct_library_contract([multiplan], 'Health Plans Incorporated', DAY) is None
    assert network_participation.nmct_library_contract([hpi], 'Health Plans Incorporated', DAY) == hpi


def test_matching_hpi_phcs_card_uses_dated_clinic_attestation_without_overriding_payer_conflict():
    card = {'status': 'filled_missing', 'fields_added': ['payer'],
            'network_label': 'PHCS Extended PPO', 'conflicts': []}
    result = {'payer': 'Health Plans Incorporated', 'card_check': card}
    benefits = {'active': True, 'service_date_matches': True, 'network_status': 'unknown'}
    assert apply_nmct_contract_absence(result, benefits, result['payer'], None, '2026-10-30', True)
    assert benefits['network_source'] == 'clinic_attested_phcs_roster'
    assert network_participation.verified_in_network(benefits)
    for change in ({'network_source': 'payer_participation_message'}, {'network_conflict': True}):
        blocked = {**benefits, 'network_status': 'unknown', **change}
        assert not apply_nmct_contract_absence(result, blocked, result['payer'], None, '2026-10-30', True)
        assert blocked['network_source'] != 'clinic_attested_phcs_roster' or change.get('network_conflict')
    old = {'active': True, 'service_date_matches': True, 'network_status': 'unknown'}
    assert apply_nmct_contract_absence(result, old, result['payer'], None, '2026-10-29', True)
    assert old['network_source'] == 'clinic_no_insurer_contract'


def test_saved_hpi_phcs_visit_reprojects_clinic_attested_tier(monkeypatch):
    from app.api.routers.commercial_flow import commercial_previsit_network_guard as guard
    monkeypatch.setattr(guard, 'patient_plan_applies', lambda *_: True)
    result = {'payer': 'Health Plans Incorporated',
              'card_check': {'status': 'filled_missing', 'fields_added': ['payer'],
                             'network_label': 'PHCS', 'conflicts': []},
              'benefits': {'active': True, 'service_date_matches': True,
                           'network_status': 'out_of_network',
                           'network_source': 'clinic_no_insurer_contract'},
              'price_range': {'lines': []}}
    case = {'previsit_context': {'inputs': {'service_date': '2026-10-30'},
                                'source': {}, 'payer_id': ''}}
    recheck_saved_network_evidence(result, case, 'primary', None)
    assert result['benefits']['network_status'] == 'in_network'
    assert result['benefits']['network_source'] == 'clinic_attested_phcs_roster'


def test_nmct_v2_bridge_does_not_infer_participation_from_plan_name():
    from app.api.routers.insurance_v2 import stedi_network
    result = stedi_network({'inputs': {'service_date': DAY}}, {},
                           {'plans': [{'name': 'Synthetic PPO'}]}, practice_id='primary')
    assert result['provider_network_status'] == 'unconfirmed'


def test_nmct_v2_bridge_uses_library_insurer_contract(monkeypatch):
    from app.api.routers import insurance_v2
    monkeypatch.setattr(insurance_v2.staff_store, 'list_library', lambda *_: [
        {'id': 'synthetic-aetna', 'kind': 'contract', 'payer': 'Aetna'}])
    result = insurance_v2.stedi_network(
        {'inputs': {'service_date': DAY, 'payer_id': 'route'}},
        {'payer_aliases': {'Aetna': 'route'}},
        {'plans': [{'name': 'Medicare Advantage PPO'}]}, practice_id='primary')
    assert result['provider_network_status'] == 'in_network'


@pytest.mark.parametrize('payer', ['Wellcare', 'Other insurer'])
def test_nmct_v2_bridge_marks_payer_without_contract_out_of_network(payer):
    from app.api.routers.insurance_v2 import stedi_network
    result = stedi_network(
        {'inputs': {'service_date': DAY, 'payer_id': 'route'}},
        {'payer_aliases': {payer: 'route'}},
        {'plans': [{'name': 'Medicare Advantage HMO'}]}, practice_id='primary')
    assert result['provider_network_status'] == 'out_of_network'


def test_saved_nmct_all_plan_amount_is_cleared_without_contract():
    result = {'benefits': {'network_status': 'in_network', 'network_source': 'clinic_nmct_policy'},
              'price_range': {'complete': True, 'patient_min_cents': 4000,
                              'lines': [{'allowed_cents': 10000}]},
              'arrival_collection': {'amount_cents': 4000}}
    case = {'previsit_context': {'inputs': {'service_date': DAY}, 'source': {}, 'payer_id': ''}}
    recheck_saved_network_evidence(result, case, 'primary', None)
    assert result['benefits']['network_status'] == 'unknown'
    assert result['price_range']['patient_min_cents'] is None
    assert result['price_range']['lines'][0]['allowed_cents'] is None
    assert 'arrival_collection' not in result


def test_saved_nmct_payer_without_contract_clears_amount_and_marks_out_of_network():
    result = {'payer': 'Wellcare',
              'identity': {'status': 'matched', 'match_version': 2, 'binding': 'synthetic-binding'},
              'benefits': {'active': True, 'service_date_matches': True,
                           'network_status': 'in_network', 'network_source': 'clinic_library_contract'},
              'price_range': {'complete': True, 'patient_min_cents': 4000,
                              'lines': [{'allowed_cents': 10000}]},
              'arrival_collection': {'amount_cents': 4000}}
    case = {'previsit_context': {'inputs': {'service_date': DAY}, 'source': {}, 'payer_id': ''}}
    recheck_saved_network_evidence(result, case, 'primary', None)
    assert result['benefits']['network_status'] == 'out_of_network'
    assert result['benefits']['network_source'] == 'clinic_no_insurer_contract'
    assert result['price_range']['patient_min_cents'] is None
    assert 'arrival_collection' not in result


def test_saved_cigna_policy_clears_stale_out_of_network_amount():
    result = {'payer': 'Cigna',
              'identity': {'status': 'matched', 'match_version': 2, 'binding': 'synthetic-binding'},
              'benefits': {'active': True, 'service_date_matches': True,
                           'network_status': 'out_of_network', 'network_source': 'clinic_no_insurer_contract'},
              'price_range': {'complete': True, 'patient_min_cents': 4000,
                              'lines': [{'allowed_cents': 10000}]},
              'arrival_collection': {'amount_cents': 4000}}
    case = {'previsit_context': {'inputs': {'service_date': '2026-11-07'}, 'source': {}, 'payer_id': ''}}
    recheck_saved_network_evidence(result, case, 'primary', None)
    assert result['benefits']['network_status'] == 'in_network'
    assert result['network_evidence']['source'] == 'clinic_nmct_insurer_policy'
    assert result['price_range']['patient_min_cents'] is None
    assert result['price_range']['lines'][0]['allowed_cents'] is None
    assert 'arrival_collection' not in result


def test_saved_nmct_visit_uses_current_insurer_contract(monkeypatch):
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: [
        {'id': 'synthetic-humana', 'kind': 'contract', 'payer': 'Humana'}])
    result = {'payer': 'Humana', 'benefits': {'network_status': 'unknown'},
              'price_range': {'lines': []}}
    case = {'previsit_context': {'inputs': {'service_date': DAY}, 'source': {}, 'payer_id': ''}}
    recheck_saved_network_evidence(result, case, 'primary', None)
    assert result['benefits']['network_status'] == 'in_network'
    assert result['network_evidence']['document_id'] == 'synthetic-humana'


def test_saved_nmct_contract_overrides_clinic_nonparticipation_attestation(monkeypatch):
    from app.api.routers.commercial_flow import commercial_previsit_network_guard as guard
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: [
        {'id': 'synthetic-uhc', 'kind': 'contract', 'payer': 'UnitedHealthcare'}])
    monkeypatch.setattr(guard, 'scoped_admin_nonparticipation', lambda *_: {
        'evidence_reference': 'clinic-admin-attestation: synthetic'})
    result = {'payer': 'UnitedHealthcare', 'benefits': {'network_status': 'unknown'},
              'price_range': {'patient_min_cents': 5000, 'lines': []},
              'arrival_collection': {'amount_cents': 5000}}
    case = {'previsit_context': {'inputs': {'service_date': DAY}, 'source': {}, 'payer_id': ''}}
    recheck_saved_network_evidence(result, case, 'primary', None)
    assert result['benefits']['network_status'] == 'in_network'
    assert result['network_evidence']['document_id'] == 'synthetic-uhc'
    assert result['price_range']['patient_min_cents'] is None
    assert 'arrival_collection' not in result


def test_nmct_policy_preserves_explicit_payer_nonparticipation(monkeypatch):
    monkeypatch.setattr(api.commercial_store, 'list_connections', lambda *_: [])
    monkeypatch.setattr(pricing, '_attach_temporary_uhc_rates', lambda *_: None)
    monkeypatch.setattr(api, '_previsit_range', lambda *_args, **_kwargs: ({'complete': False}, []))
    result = {'payer': 'Cigna', 'codes': [], 'issues': []}
    benefits = {'active': True, 'network_status': 'out_of_network',
                'network_source': 'payer_participation_message', 'network_evidence_ids': ['synthetic-row']}
    api._attach_previsit_pricing(result, 'primary', {'service_date': DAY}, {}, 'route', benefits)
    assert benefits['network_status'] == 'out_of_network'
    assert result['network_evidence']['decision'] == 'out_of_network_confirmed_by_payer'


def test_nmct_contract_and_opposing_payer_statement_require_review(monkeypatch):
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: [
        {'id': 'synthetic-cigna', 'kind': 'contract', 'payer': 'Cigna'}])
    monkeypatch.setattr(api.commercial_store, 'list_connections', lambda *_: [])
    monkeypatch.setattr(pricing.library_network_exclusions, 'applicable_exclusion', lambda *_: None)
    monkeypatch.setattr(api, '_previsit_range', lambda *_args, **_kwargs: ({'complete': False}, []))
    result = {'payer': 'Cigna', 'codes': [], 'issues': []}
    benefits = {'active': True, 'network_status': 'out_of_network',
                'network_source': 'payer_participation_message'}
    api._attach_previsit_pricing(result, 'primary', {'service_date': DAY}, {}, 'route', benefits)
    assert benefits['network_status'] == 'in_network'
    assert benefits['network_conflict'] is True
    assert not network_participation.verified_in_network(benefits)
    assert result['network_evidence']['decision'] == 'conflicting_network_evidence'


def test_nmct_respects_scoped_clinic_nonparticipation(monkeypatch):
    _, _, _, inputs, source = setup_path(monkeypatch)
    monkeypatch.setattr(pricing.library_network_exclusions, 'applicable_exclusion', lambda *_: None)
    monkeypatch.setattr(pricing.inventory_certification, 'applicable', lambda *_: None)
    monkeypatch.setattr(api, '_previsit_practice_path', lambda *_: (_ for _ in ()).throw(
        api.HTTPException(409, 'A sourced nonparticipation rule applies to this provider, product, location and date.')))
    monkeypatch.setattr(api, '_previsit_range', lambda *_args, **_kwargs: ({'complete': False}, []))
    result = {'payer': 'Example Blue', 'codes': [], 'issues': []}
    benefits = {'active': True, 'network_status': 'unknown'}
    api._attach_previsit_pricing(result, 'primary', inputs, source, 'payer-route', benefits)
    assert benefits['network_status'] == 'out_of_network'
    assert benefits['network_source'] == 'clinic_nonparticipation_rule'
    assert result['network_evidence']['decision'] == 'out_of_network_confirmed_by_scoped_nonparticipation_record'


def test_group_ppo_admin_attestation_is_bound_to_product_group_provider_and_date(monkeypatch):
    from app.api.routers.commercial_flow import commercial_previsit_network_guard as guard
    row = {'id': 'attestation-1', 'payer_connection_id': 'payer-1', 'status': 'nonparticipating',
           'evidence_reference': 'clinic-admin-attestation: synthetic clinic determination',
           'billing_npi': '1111111111', 'rendering_npi': '2222222222', 'tin': '123456789',
           'location_id': 'office-1', 'place_of_service': '11',
           'plan_matcher': 'GROUP MEDICARE ADVANTAGE PPO', 'plan_group_number': '13705',
           'effective_from': '2026-01-01', 'effective_to': '2026-12-31'}
    monkeypatch.setattr(guard.commercial_store, 'list_networks', lambda *_: [row])
    inputs = {'service_date': DAY, 'rendering_provider': {'npi': '2222222222'}, 'place_of_service': '11'}
    source = {'payer_plan_bound': True, 'billing_provider': {'npi': '1111111111', 'tin': '123456789'},
              'location_id': 'office-1'}
    find = lambda **changes: scoped_admin_nonparticipation('primary', {'id': 'payer-1'},
        {**inputs, **changes.get('inputs', {})}, {**source, **changes.get('source', {})},
        changes.get('names', ['GROUP MEDICARE ADVANTAGE PPO']), changes.get('group', '13705'))
    assert find() == row
    assert find(group='99999') is None
    assert find(names=['LOCAL MEDICARE ADVANTAGE PPO']) is None
    assert find(inputs={'rendering_provider': {'npi': '3333333333'}}) is None
    assert find(inputs={'service_date': '2027-01-01'}) is None
    assert find(source={'payer_plan_bound': False}) is None
    sparse = {**row, 'billing_npi': '', 'tin': '', 'location_id': '', 'place_of_service': ''}
    monkeypatch.setattr(guard.commercial_store, 'list_networks', lambda *_: [sparse])
    sparse_source = {'payer_plan_bound': True, 'billing_provider': {}, 'location_id': ''}
    sparse_inputs = {'service_date': DAY, 'rendering_provider': {'npi': '2222222222'},
                     'place_of_service': ''}
    assert scoped_admin_nonparticipation('primary', {'id': 'payer-1'}, sparse_inputs,
        sparse_source, ['GROUP MEDICARE ADVANTAGE PPO'], '13705') == sparse
    assert scoped_admin_nonparticipation('primary', {'id': 'payer-1'}, sparse_inputs,
        {**sparse_source, 'billing_provider': {'npi': '1111111111'}},
        ['GROUP MEDICARE ADVANTAGE PPO'], '13705') is None
    monkeypatch.setattr(guard.commercial_store, 'list_networks',
                        lambda *_: (_ for _ in ()).throw(AssertionError('unrelated payer must not query network rules')))
    assert scoped_admin_nonparticipation('primary', {'id': 'payer-1'}, sparse_inputs,
        sparse_source, ['FEP Blue Basic PSHB'], '13705') is None


def test_saved_nmct_visit_uses_current_admin_attestation(monkeypatch):
    from app.api.routers.commercial_flow import commercial_previsit_network_guard as guard
    row = {'id': 'attestation-1', 'evidence_reference': 'clinic-admin-attestation: synthetic clinic determination'}
    monkeypatch.setattr(guard, 'scoped_admin_nonparticipation', lambda *_: row)
    result = {'benefits': {'active': True, 'network_status': 'in_network',
                          'network_source': 'clinic_nmct_policy'},
              'identity': {'status': 'matched', 'binding': 'synthetic'},
              'plan_details': {'stedi': {'names': ['GROUP MEDICARE ADVANTAGE PPO'],
                                        'group_number': '13705'}}, 'price_range': {'lines': []}}
    case = {'previsit_context': {'inputs': {'service_date': DAY}, 'source': {}}}
    monkeypatch.setattr(guard, 'patient_plan_applies', lambda *_: True)
    recheck_saved_network_evidence(result, case, 'primary', {'id': 'payer-1'})
    assert result['benefits']['network_status'] == 'out_of_network'
    assert result['benefits']['network_source'] == 'clinic_nonparticipation_rule'
    assert result['network_evidence']['source'] == 'clinic_admin_attestation'
    monkeypatch.setattr(guard, 'scoped_admin_nonparticipation', lambda *_: None)
    recheck_saved_network_evidence(result, case, 'primary', {'id': 'payer-1'})
    assert result['benefits']['network_status'] == 'unknown'
    assert result['benefits'].get('network_source') is None


def test_draft_uhc_route_uses_nmct_insurer_policy_for_initial_pricing(monkeypatch):
    row = {'id': 'rule-1', 'payer_connection_id': 'payer-1', 'status': 'nonparticipating',
           'evidence_reference': 'clinic-admin-attestation: synthetic clinic determination',
           'billing_npi': '1111111111', 'rendering_npi': '2222222222', 'tin': '123456789',
           'location_id': 'office-1', 'place_of_service': '11',
           'plan_matcher': 'GROUP MEDICARE ADVANTAGE PPO', 'plan_group_number': '13705',
           'effective_from': '2026-01-01', 'effective_to': '2026-12-31'}
    monkeypatch.setattr(api.commercial_store, 'list_connections', lambda *_: [
        {'id': 'payer-1', 'stedi_payer_id': 'uhc-route', 'status': 'draft', 'display_name': 'UnitedHealthcare'}])
    monkeypatch.setattr(api.commercial_store, 'list_networks', lambda *_: [row])
    monkeypatch.setattr(pricing.library_network_exclusions, 'applicable_exclusion', lambda *_: None)
    monkeypatch.setattr(pricing.inventory_certification, 'applicable', lambda *_: None)
    monkeypatch.setattr(pricing, '_attach_temporary_uhc_rates', lambda *_: None)
    observed = []
    monkeypatch.setattr(api, '_previsit_range', lambda _p, _i, _s, _payer, _codes, terms, **_kw:
        (observed.append((terms['network_status'], terms['network_source'])) or {'complete': False}, []))
    result = {'payer': 'UnitedHealthcare', 'codes': [], 'issues': []}
    benefits = {'active': True, 'network_status': 'unknown'}
    api._attach_previsit_pricing(result, 'primary',
        {'service_date': DAY, 'place_of_service': '11', 'rendering_provider': {'npi': '2222222222'}},
        {'payer_plan_bound': True, 'payer_plan_names': ['GROUP MEDICARE ADVANTAGE PPO'],
         'payer_plan_scope': {'group_number': '13705'},
         'billing_provider': {'npi': '1111111111', 'tin': '123456789'}, 'location_id': 'office-1'},
        'uhc-route', benefits)
    assert observed == []
    assert benefits['network_status'] == 'in_network'
    assert result['network_evidence']['source'] == 'clinic_nmct_insurer_policy'


def test_sparse_admin_attestation_store_keeps_missing_fields_empty(monkeypatch):
    from app.insurance import commercial_store
    class FakeDb:
        def __init__(self): self.params = None
        def execute(self, query, params):
            if query.startswith('INSERT'):
                self.params = params
                assert query.count('%s') == len(params)
            return self
        def fetchone(self): return {'id': 'rule-1', 'status': 'nonparticipating'}
    db = FakeDb()
    monkeypatch.setattr(commercial_store, '_connection', lambda: nullcontext(db))
    monkeypatch.setattr(commercial_store, 'connection', lambda *_: {'id': 'payer-1'})
    row = commercial_store.create_network('primary', {
        'payer_connection_id': 'payer-1', 'rendering_npi': '2222222222',
        'plan_matcher': 'GROUP MEDICARE ADVANTAGE PPO', 'plan_group_number': '13705',
        'network_name': 'UHC Group Medicare Advantage PPO', 'effective_from': DAY,
        'status': 'nonparticipating', 'evidence_reference': 'clinic-admin-attestation: synthetic determination'})
    assert row['status'] == 'nonparticipating'
    assert db.params[3] == db.params[6] == db.params[7] == db.params[8] == ''


def test_admin_attestation_route_derives_scope_from_saved_visit(monkeypatch):
    from app.api.routers.commercial_flow import commercial_configuration_routes as routes
    from app.api.schemas.commercial import NetworkAttestationInput
    case = {'source_mode': 'commercial_previsit', 'previsit_context': {
        'payer_id': 'uhc-route', 'inputs': {'service_date': DAY, 'place_of_service': '11',
            'rendering_provider': {'npi': '2222222222'}},
        'source': {'billing_provider': {'npi': '1111111111', 'tin': '123456789'},
                   'location_id': 'office-1'}}}
    result = {'payer': 'UnitedHealthcare', 'benefits': {'active': True},
              'identity': {'status': 'matched', 'binding': 'synthetic'},
              'plan_details': {'stedi': {'names': ['GROUP MEDICARE ADVANTAGE PPO'],
                                        'group_number': '13705'}}}
    session = {'staff': {'role': 'admin'}, 'practice_id': 'primary',
               'patient_id': 'synthetic', 'share_manifest_id': 'synthetic'}
    async def session_stub(_): return session
    saved = []
    monkeypatch.setattr(api, '_session', session_stub)
    monkeypatch.setattr(api, '_scope', lambda _: {})
    monkeypatch.setattr(api.store, 'get_case', lambda *_args, **_kwargs: case)
    monkeypatch.setattr(api, '_previsit_result', lambda *_: result)
    monkeypatch.setattr(routes, 'patient_plan_applies', lambda *_: True)
    monkeypatch.setattr(routes, 'patient_benefits_bound', lambda *_: True)
    monkeypatch.setattr(api.commercial, 'is_united_healthcare_payer', lambda *_: True)
    monkeypatch.setattr(api.commercial_store, 'list_connections', lambda *_: [
        {'id': 'payer-1', 'stedi_payer_id': 'uhc-route', 'status': 'draft'}])
    monkeypatch.setattr(routes, 'scoped_admin_nonparticipation', lambda *_: None)
    monkeypatch.setattr(api.commercial_store, 'create_network',
        lambda _practice, row: saved.append(row) or {'id': 'rule-1', **row})
    response = asyncio.run(routes.attest_saved_group_ppo_network('case-1',
        NetworkAttestationInput(reference='Administrator determination', effective_to='2026-12-31'), None))
    assert response == {'id': 'rule-1', 'status': 'nonparticipating',
                        'source': 'clinic_admin_attestation'}
    assert saved[0]['plan_group_number'] == '13705'
    assert saved[0]['rendering_npi'] == '2222222222'
    assert saved[0]['effective_to'] == '2026-12-31'
    result['plan_details']['stedi']['group_number'] = '99999'
    with pytest.raises(api.HTTPException) as error:
        asyncio.run(routes.attest_saved_group_ppo_network('case-1',
            NetworkAttestationInput(reference='Administrator determination', effective_to='2026-12-31'), None))
    assert error.value.status_code == 409
    result['plan_details']['stedi']['group_number'] = '13705'
    case['previsit_context']['source']['billing_provider'] = {}
    case['previsit_context']['source']['location_id'] = ''
    case['previsit_context']['inputs']['place_of_service'] = ''
    sparse_response = asyncio.run(routes.attest_saved_group_ppo_network('case-1',
        NetworkAttestationInput(reference='Administrator determination', effective_to='2026-12-31'), None))
    assert sparse_response['status'] == 'nonparticipating'
    assert saved[-1]['billing_npi'] == saved[-1]['tin'] == saved[-1]['location_id'] == saved[-1]['place_of_service'] == ''


def test_nmct_saved_inventory_out_of_network_result_requires_repricing():
    result = {'benefits': {'network_status': 'out_of_network',
                           'network_source': 'clinic_contract_inventory'},
              'network_evidence': {'decision': 'out_of_network_by_clinic_contract_inventory'},
              'agreement_exclusion': {'status': 'excluded_under_available_agreement'},
              'price_range': {'complete': True, 'patient_min_cents': 9000,
                              'patient_max_cents': 9000, 'lines': []},
              'issues': []}
    recheck_saved_network_evidence(result, {}, 'primary', None)
    assert result['benefits']['network_status'] == 'unknown'
    assert result['agreement_exclusion']['status'] == 'excluded_under_available_agreement'
    assert result['price_range']['complete'] is False
    assert result['price_range']['patient_max_cents'] is None


def test_saved_requirements_refresh_when_network_projection_changes(monkeypatch):
    """A saved PPO decision must follow the newly supported signed network."""
    called = []
    monkeypatch.setattr(requirements, 'attach_requirements', lambda *args: called.append(args))
    api_stub = SimpleNamespace(staff_store=SimpleNamespace(list_library=lambda *_: []),
                               commercial_store=SimpleNamespace(list_connections=lambda *_: [],
                                                                list_cpt_requirements=lambda *_: []))
    saved = {'benefits': {'network_status': 'unknown', 'network_source': None},
             'network_evidence': {'decision': 'lacking_applicable_network_evidence'}}
    result = {'requirement_sources': [],
              'benefits': {'network_status': 'in_network', 'network_source': 'clinic_group_agreement'},
              'network_evidence': {'network_name': 'Blue Choice PPO'}}
    case = {'previsit_context': {'result': saved, 'inputs': {}, 'source': {}, 'payer_id': ''}}
    requirements.refresh_saved_requirements(api_stub, result, case, 'synthetic-practice')
    assert len(called) == 1


def test_saved_requirements_refresh_after_published_rule_update(monkeypatch):
    """A saved office decision cannot keep an older rule with unchanged Library files."""
    called = []
    monkeypatch.setattr(requirements, 'attach_requirements', lambda *args: called.append(args))
    api_stub = SimpleNamespace(staff_store=SimpleNamespace(list_library=lambda *_: []),
                               commercial_store=SimpleNamespace(list_connections=lambda *_: [],
                                                                list_cpt_requirements=lambda *_: []))
    benefits = {'network_status': 'in_network', 'network_source': 'clinic_group_agreement'}
    network = {'network_name': 'Blue Choice PPO'}
    saved = {'requirement_sources': [], 'benefits': benefits, 'network_evidence': network,
             'requirement_evidence': {'referral': {'status': 'Verification required'}}}
    result = {'requirement_sources': [], 'benefits': benefits, 'network_evidence': network,
              'requirement_evidence': saved['requirement_evidence']}
    case = {'previsit_context': {'result': saved, 'inputs': {}, 'source': {}, 'payer_id': ''}}
    requirements.refresh_saved_requirements(api_stub, result, case, 'synthetic-practice')
    assert len(called) == 1


def test_saved_requirements_refresh_without_library_sources_when_rule_changes(monkeypatch):
    called = []
    monkeypatch.setattr(requirements, 'attach_requirements', lambda *args: called.append(args))
    api_stub = SimpleNamespace(staff_store=SimpleNamespace(list_library=lambda *_: []),
                               commercial_store=SimpleNamespace(list_connections=lambda *_: [],
                                                                list_cpt_requirements=lambda *_: []))
    saved = {'published_requirements_version': 'older-rule-version',
             'benefits': {'network_status': 'in_network'}}
    result = dict(saved)
    case = {'previsit_context': {'result': saved, 'inputs': {}, 'source': {}, 'payer_id': ''}}
    requirements.refresh_saved_requirements(api_stub, result, case, 'synthetic-practice')
    assert len(called) == 1


def setup_path(monkeypatch, mappings=None):
    payer = {'id': 'payer', 'display_name': 'Example Blue', 'category': 'commercial_medical',
             'status': 'staff_guidance_enabled', 'stedi_payer_id': 'payer-route'}
    network = {'id': 'network', 'payer_connection_id': 'payer', 'status': 'verified',
               'network_name': 'Blue Choice PPO', 'billing_npi': '1111111111',
               'rendering_npi': '2222222222', 'location_id': 'office', 'place_of_service': '11',
               'tin': '123456789', 'plan_matcher': 'CI', 'effective_from': '2026-01-01',
               'evidence_reference': 'library:synthetic-contract'}
    profile = {'id': 'profile', 'payer_connection_id': 'payer', 'provider_network_id': 'network',
               'status': 'staff_guidance_enabled', 'plan_matcher': 'CI',
               'rules': {'plan_product_names': ['Blue Choice PPO Basic'],
                         'library_source': {'document_id': 'synthetic-contract',
                                            'reference': 'library:synthetic-contract'},
                         'product_mappings': mappings or []}}
    monkeypatch.setattr(api.commercial_store, 'connection', lambda *_: payer)
    monkeypatch.setattr(api.commercial_store, 'list_connections', lambda *_: [payer])
    monkeypatch.setattr(api.commercial_store, 'list_networks', lambda *_: [network])
    monkeypatch.setattr(api.commercial_store, 'list_profiles', lambda *_: [profile])
    inputs = {'payer_id': 'payer', 'service_date': DAY, 'rendering_provider': {'npi': '2222222222'},
              'place_of_service': '11'}
    scope = {'plan_number': None, 'group_number': 'SYNTHETIC-GROUP'}
    source = {'billing_provider': {'npi': '1111111111', 'tin': '123456789'},
              'location_id': 'office', 'plan': 'CI', 'payer_plan_names': ['BASIC'],
              'payer_plan_bound': True, 'payer_plan_scope': scope}
    return payer, network, profile, inputs, source


def approved_mapping(**changes):
    return {'products': ['BASIC'], 'contract_product': 'Blue Choice PPO Basic',
            'rate_plan_matcher': 'CI', 'network_identifiers': ['BCA'],
            'reference': 'Synthetic payer and contract confirmation', 'actor_id': 'synthetic-admin',
            'valid_from': '2026-01-01', 'valid_to': '2026-12-31',
            'network_id': 'network', 'network_reference': 'library:synthetic-contract',
            'plan_scope': {'plan_number': None, 'group_number': 'SYNTHETIC-GROUP'},
            **changes}


def test_unmapped_basic_keeps_coverage_without_false_participation_conflict(monkeypatch):
    _, _, _, inputs, source = setup_path(monkeypatch)
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: [])
    monkeypatch.setattr(pricing.library_network_exclusions, 'applicable_exclusion', lambda *_: None)
    monkeypatch.setattr(pricing.inventory_certification, 'applicable', lambda *_: None)
    monkeypatch.setattr(api, '_previsit_range', lambda *_args, **_kwargs: ({'lines': [], 'complete': False}, []))
    result = {'payer': 'BCBS Texas', 'codes': [], 'issues': [], 'service_selection_status': 'preview',
              'identity': {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}}
    benefits = {'active': True, 'service_date_matches': True, 'network_status': 'unknown',
                'network_conflict': False}
    api._attach_previsit_pricing(result, 'clinic', inputs, source, 'payer-route', benefits)
    assert benefits['active'] is True
    assert benefits['network_conflict'] is False
    assert benefits['network_status'] == 'unknown'
    assert result['network_evidence']['decision'] == 'lacking_applicable_network_evidence'
    assert result['network_evidence']['reason_code'] == 'product_link_missing'
    result['benefits'] = benefits
    explanation = amount_explanation.build(result, {'amount_cents': None, 'basis': 'missing_collection_inputs'})
    assert explanation['reason_code'] == 'clinic_product_mismatch'
    assert explanation['sentence'] == (
        "BCBS Texas coverage is active, but ClinicForce has not yet linked this member's exact plan to "
        "NMCT's verified provider network. The insurance amount cannot be finalized until the "
        'plan/network match and applicable service benefits are established.')


@pytest.mark.parametrize('payer_name', ['BCBS Texas', 'BCBSTX'])
def test_blue_plan_without_registered_contract_uses_out_of_network_tier(monkeypatch, payer_name):
    payer, _, _, inputs, source = setup_path(monkeypatch)
    payer['display_name'] = payer_name
    source['payer_plan_names'] = ['Blue Medicare Advantage PPO']
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: [])
    monkeypatch.setattr(pricing.library_network_exclusions, 'applicable_exclusion', lambda *_: None)
    monkeypatch.setattr(pricing.inventory_certification, 'applicable', lambda *_: None)
    monkeypatch.setattr(api, '_previsit_range', lambda *_args, **_kwargs: ({'lines': [], 'complete': False}, []))
    result = {'payer': payer['display_name'], 'plan_details': {'stedi': {'names': source['payer_plan_names']}},
              'codes': [], 'issues': [],
              'identity': {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}}
    benefits = {'active': True, 'service_date_matches': True, 'network_status': 'unknown'}
    api._attach_previsit_pricing(result, 'clinic', inputs, source, 'payer-route', benefits)
    assert benefits['network_status'] == 'out_of_network'
    assert benefits['network_source'] == 'clinic_no_blue_contract'
    assert result['network_evidence']['decision'] == 'out_of_network_by_clinic_contract_record'
    assert network_participation.verified_out_of_network(benefits)


def test_undated_blue_contract_record_is_unresolved_not_absent(monkeypatch):
    payer, _, _, inputs, _ = setup_path(monkeypatch)
    payer['display_name'] = 'BCBSTX'
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: [
        {'kind': 'contract', 'content_type': 'application/pdf', 'payer': 'BCBSTX'}])
    assert not group_contract_support.no_blue_contract('clinic', payer, inputs['service_date'])


@pytest.mark.parametrize('product', [
    'Blue Choice PPO', 'Blue Essentials HMO', 'FEP Blue Basic PSHB',
    'Blue Medicare Advantage PPO',
])
def test_current_signed_blue_agreement_covers_blue_medical_products(monkeypatch, product):
    payer, _, _, inputs, source = setup_path(monkeypatch)
    payer['display_name'] = 'BCBS Texas'
    source['payer_plan_names'] = [product]
    document = {'id': 'blue-agreement', 'kind': 'contract', 'content_type': 'application/pdf',
                'payer': 'BCBS Texas', 'effective_from': '2026-01-01', 'sha256': 'digest'}
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: [document])
    monkeypatch.setattr(api.staff_store, 'get_library', lambda *_: {**document, 'extraction': {
        'sha256': 'digest', 'pages': [{'text': 'Signed agreement. Attachment A: Blue Choice PPO network.'}]}})
    result = {'plan_details': {'stedi': {'names': [product]}}}
    benefits = {'active': True, 'service_date_matches': True, 'network_status': 'unknown'}
    supported = group_contract_support.resolve('clinic', payer, inputs, source, result, benefits)
    assert supported['decision'] == 'in_network_contract_supported'
    assert supported['product'] == product
    assert supported['document_id'] == 'blue-agreement'


def test_saved_blue_out_of_network_result_tracks_new_clinic_contract(monkeypatch):
    payer, _, _, inputs, source = setup_path(monkeypatch)
    payer['display_name'] = 'BCBS Texas'
    source['payer_plan_names'] = ['Blue Essentials HMO']
    document = {'id': 'blue-agreement', 'kind': 'contract', 'content_type': 'application/pdf',
                'payer': 'BCBS Texas', 'effective_from': '2026-01-01', 'sha256': 'digest'}
    documents = []
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: documents)
    monkeypatch.setattr(api.staff_store, 'get_library', lambda *_: {**document, 'extraction': {
        'sha256': 'digest', 'pages': [{'text': 'Signed agreement. Attachment A: Blue Choice PPO network.'}]}})
    result = {'plan_details': {'stedi': {'names': source['payer_plan_names']}},
              'identity': {'status': 'matched', 'binding': 'synthetic', 'match_version': 2},
              'benefits': {'active': True, 'service_date_matches': True,
                           'network_status': 'out_of_network', 'network_source': 'clinic_no_blue_contract'},
              'network_evidence': {'decision': 'out_of_network_by_clinic_contract_record'},
              'issues': []}
    case = {'previsit_context': {'payer_id': 'payer-route', 'inputs': inputs, 'source': source}}
    recheck_saved_network_evidence(result, case, 'clinic', payer)
    assert result['benefits']['network_status'] == 'out_of_network'
    documents.append(document)
    recheck_saved_network_evidence(result, case, 'clinic', payer)
    assert result['benefits']['network_status'] == 'in_network'
    assert result['network_evidence']['document_id'] == 'blue-agreement'
    result['price_range'] = {'complete': True, 'patient_min_cents': 4000,
                             'patient_max_cents': 4000, 'lines': [{'allowed_cents': 10000}]}
    result['arrival_collection'] = {'amount_cents': 4000}
    documents.clear()
    recheck_saved_network_evidence(result, case, 'clinic', payer)
    assert result['benefits']['network_status'] == 'out_of_network'
    assert result['price_range']['patient_min_cents'] is None
    assert result['price_range']['lines'][0]['allowed_cents'] is None
    assert 'arrival_collection' not in result


def test_unbound_member_cannot_use_matching_clinic_contract(monkeypatch):
    payer, network, profile, inputs, source = setup_path(monkeypatch)
    source.update(payer_plan_bound=False, payer_plan_names=['Blue Choice PPO Basic'])
    profile['rules']['library_source']['sha256'] = 'digest'
    document = {'id': 'synthetic-contract', 'kind': 'contract', 'content_type': 'application/pdf',
                'label': 'Signed example agreement', 'sha256': 'digest'}
    monkeypatch.setattr(api.staff_store, 'get_library', lambda *_: document)
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: [document])
    monkeypatch.setattr(pricing.library_network_exclusions, 'applicable_exclusion', lambda *_: None)
    monkeypatch.setattr(pricing.inventory_certification, 'applicable', lambda *_: None)
    monkeypatch.setattr(api, '_previsit_range', lambda *_args, **_kwargs: ({'lines': [], 'complete': False}, []))
    result = {'payer': payer['display_name'], 'codes': [], 'issues': []}
    benefits = {'active': True, 'network_status': 'unknown'}
    api._attach_previsit_pricing(result, 'clinic', inputs, source, 'payer-route', benefits)
    assert benefits['network_status'] == 'unknown'
    assert result['network_evidence']['decision'] == 'lacking_applicable_network_evidence'
    assert 'not linked this member product' in result['network_evidence']['reason']


def test_approved_basic_alias_keeps_contract_rate_scope_and_accepts_bca(monkeypatch):
    _, network, profile, inputs, source = setup_path(monkeypatch, [approved_mapping()])
    source['payer_network_names'] = ['BCA']
    _, selected, priced = api._practice_path('clinic', inputs, source)
    assert selected == network
    assert priced['rate_plan_matcher'] == 'CI'
    assert priced['require_exact_rate_plan'] is True
    assert pricing._product_mapping_evidence(profile, network, source, DAY)['reference'] == approved_mapping()['reference']


@pytest.mark.parametrize('change', [
    {'valid_to': '2026-10-20'},
    {'plan_scope': {'plan_number': None, 'group_number': 'OTHER-GROUP'}},
    {'network_reference': 'another-contract'},
    {'contract_product': 'Another Product'},
])
def test_basic_alias_requires_valid_contract_and_member_scope(monkeypatch, change):
    _, _, _, inputs, source = setup_path(monkeypatch, [approved_mapping(**change)])
    with pytest.raises(api.HTTPException):
        api._practice_path('clinic', inputs, source)


def test_ambiguous_basic_aliases_do_not_select_a_network(monkeypatch):
    second = approved_mapping(contract_product='Another Basic Product')
    _, _, profile, inputs, source = setup_path(monkeypatch, [approved_mapping(), second])
    profile['rules']['plan_product_names'].append('Another Basic Product')
    with pytest.raises(api.HTTPException):
        api._practice_path('clinic', inputs, source)


def test_out_of_state_or_mismatched_network_identifier_does_not_inherit_texas_rate(monkeypatch):
    _, _, _, inputs, source = setup_path(monkeypatch, [approved_mapping()])
    for network_name in ('OTHER', 'BlueCard Out-of-State'):
        with pytest.raises(api.HTTPException):
            api._practice_path('clinic', inputs, {**source, 'payer_network_names': [network_name]})
    _, _, _, inputs, source = setup_path(monkeypatch, [approved_mapping(
        network_identifiers=['BlueCard Out-of-State'])])
    with pytest.raises(api.HTTPException, match='home-plan'):
        api._practice_path('clinic', inputs,
                           {**source, 'payer_network_names': ['BlueCard Out-of-State']})


def test_actual_provider_participation_conflict_keeps_its_own_reason():
    result = {'payer': 'BCBS Texas', 'identity': {'status': 'matched', 'binding': 'synthetic', 'match_version': 2},
              'benefits': {'active': True, 'service_date_matches': True, 'network_status': 'unknown',
                           'network_conflict': True}, 'issues': [], 'codes': []}
    explanation = amount_explanation.build(result, {'amount_cents': None, 'basis': 'missing_collection_inputs'})
    assert explanation['reason_code'] == 'provider_network_conflict'


def test_alias_does_not_bypass_contract_tin(monkeypatch):
    _, _, _, inputs, source = setup_path(monkeypatch, [approved_mapping()])
    source['billing_provider']['tin'] = '000000000'
    with pytest.raises(api.HTTPException):
        api._practice_path('clinic', inputs, source)


def test_identified_fep_basic_cannot_use_blue_choice_basic_ci_contract(monkeypatch):
    _, _, _, inputs, source = setup_path(monkeypatch, [approved_mapping()])
    source['payer_plan_names'] = ['FEP Blue Basic PSHB']
    source['payer_plan_scope'] = {'plan_number': None, 'group_number': '33A'}
    with pytest.raises(api.HTTPException, match='exact payer product'):
        api._practice_path('clinic', inputs, source)


def test_fep_standard_plan_label_matches_signed_blue_choice_network_without_warning(monkeypatch):
    payer, network, _, inputs, source = setup_path(monkeypatch)
    payer['display_name'] = 'Blue Cross Blue Shield of Texas'
    source.update(plan='STANDARD', payer_plan_names=['FEP Blue Standard FEHB'],
                  payer_plan_scope={'plan_number': None, 'group_number': '105'})
    document = {'id': 'synthetic-fep-contract', 'kind': 'contract',
                'content_type': 'application/pdf', 'payer': payer['display_name'],
                'effective_from': '2026-01-01', 'sha256': 'synthetic-digest'}
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: [document])
    monkeypatch.setattr(api.staff_store, 'get_library', lambda *_: {**document, 'extraction': {
        'sha256': 'synthetic-digest',
        'pages': [{'text': 'Executed group agreement. Attachment A: Blue Choice PPO network.'}]}})
    result = {'plan_details': {'stedi': {'identified_product': 'FEP Blue Standard FEHB',
                                        'names': ['STANDARD']}}}
    benefits = {'active': True, 'service_date_matches': True, 'network_status': 'unknown'}
    matched = group_contract_support.resolve('clinic', payer, inputs, source, result, benefits)
    assert matched['decision'] == 'in_network_contract_supported'
    assert matched['product_network_source'] == 'official_payer_provider_manual'
    assert matched['mismatch_warnings'] == []
    assert matched['rendering_npi'] == network['rendering_npi']


@pytest.mark.parametrize('invalid', [None, 'missing_ecw_tin', 'missing_library_date', 'conflicting_library_date',
                                     'product', 'generic_ppo', 'reported_network', 'rendering', 'missing_rendering',
                                     'billing', 'tin', 'location', 'place_of_service', 'date', 'rule_expired',
                                     'document_hash', 'attachment'])
def test_signed_group_agreement_requires_member_network_and_provider_scope(monkeypatch, invalid):
    payer, network, profile, inputs, source = setup_path(monkeypatch)
    payer['display_name'] = 'Blue Cross Blue Shield of Texas'
    network['evidence_reference'] = 's3://synthetic/clinic-setup.json'
    profile['rules']['library_source'] = {}
    source['payer_plan_names'] = ['FEP Blue Basic PSHB']
    source['payer_plan_scope'] = {'plan_number': None, 'group_number': '33A'}
    document = {'id': 'signed-group-contract', 'kind': 'contract', 'content_type': 'application/pdf',
                'label': 'Signed professional provider agreement', 'payer': payer['display_name'],
                'effective_from': '2026-06-16', 'effective_to': None, 'sha256': 'synthetic-digest'}
    extracted = {'sha256': 'synthetic-digest', 'pages': [
        {'text': 'Executed group professional provider agreement. Attachment A: Blue Choice PPO network. '
                 'Group provider arrangement and individual credentialing requirements.'}]}
    if invalid == 'product':
        source['payer_plan_names'] = ['Different Basic Product']
    elif invalid == 'generic_ppo':
        source['payer_plan_names'] = ['MED/SURG - PPO']
    elif invalid == 'reported_network':
        source['payer_network_names'] = ['Other PPO']
    elif invalid == 'rendering':
        inputs['rendering_provider']['npi'] = '3333333333'
    elif invalid == 'missing_rendering':
        inputs['rendering_provider'].pop('npi')
    elif invalid == 'tin':
        source['billing_provider']['tin'] = '000000000'
    elif invalid == 'billing':
        source['billing_provider']['npi'] = '3333333333'
    elif invalid == 'missing_ecw_tin':
        source['billing_provider'].pop('tin', None)
        payer['display_name'] = 'Blue Cross Blue Shield Tx'
        document['payer'] = payer['display_name']
    elif invalid == 'missing_library_date':
        document.pop('effective_from')
        extracted['pages'][0]['text'] = r'Executed professional agreement. Effective Date of Agreement: \ed2\ \ed3\06/16/2026.'
        extracted['pages'].append({'text': 'ATTACHMENT A TEXAS PROVIDER NETWORKS. '
            'Authorized Signature: Blue Choice PPOSM Provider Network.'})
    elif invalid == 'conflicting_library_date':
        extracted['pages'][0]['text'] += ' Effective Date of Agreement: 06/17/2026.'
    elif invalid == 'location':
        source['location_id'] = 'other-office'
    elif invalid == 'place_of_service':
        inputs['place_of_service'] = '02'
    elif invalid == 'date':
        document['effective_to'] = '2026-10-20'
    elif invalid == 'rule_expired':
        inputs['service_date'] = '2027-01-01'
    elif invalid == 'document_hash':
        extracted['sha256'] = 'changed'
    elif invalid == 'attachment':
        extracted['pages'][0]['text'] = 'Executed agreement. Attachment A: Another PPO network.'
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: [document])
    monkeypatch.setattr(api.staff_store, 'get_library', lambda *_: {**document, 'extraction': extracted})
    monkeypatch.setattr(pricing.library_network_exclusions, 'applicable_exclusion', lambda *_: None)
    monkeypatch.setattr(pricing.inventory_certification, 'applicable', lambda *_: None)
    monkeypatch.setattr(api, '_previsit_range', lambda *_args, **_kwargs: ({'lines': [], 'complete': False}, []))
    result = {'payer': payer['display_name'], 'plan_details': {'stedi': {
                  'identified_product': source['payer_plan_names'][0]}},
              'codes': [], 'issues': [], 'service_selection_status': 'preview',
              'identity': {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}}
    benefits = {'active': True, 'service_date_matches': True, 'network_status': 'unknown',
                'network_conflict': False}
    api._attach_previsit_pricing(result, 'clinic', inputs, source, 'payer-route', benefits)
    if invalid == 'date':
        assert benefits['network_status'] == 'out_of_network'
        assert benefits['network_source'] == 'clinic_no_blue_contract'
    elif invalid not in {None, 'missing_ecw_tin', 'missing_library_date',
                         'product', 'generic_ppo', 'reported_network', 'rule_expired'}:
        assert result['network_evidence']['decision'] != 'in_network_contract_supported'
        assert network_participation.outcome(benefits, result['network_evidence']) == 'UNRESOLVED'
    else:
        assert result['network_evidence']['decision'] == 'in_network_contract_supported'
        assert result['network_evidence']['network_name'] == 'Blue Choice PPO'
        assert result['network_evidence']['document_id'] == document['id']
        if invalid == 'missing_ecw_tin':
            assert result['network_evidence']['tin_source'] == 'scoped clinic network record'
            assert not result['network_evidence']['mismatch_warnings']
        if invalid == 'missing_library_date':
            assert result['network_evidence']['agreement_effective_from'] == '2026-06-16'
            assert result['network_evidence']['agreement_effective_source'] == 'signed agreement text'
            assert result['network_evidence']['network_attachment_source'] == 'signed network page'
        assert network_participation.outcome(benefits, result['network_evidence']) == 'IN_NETWORK_CONTRACT_SUPPORTED'
    if result['network_evidence']['decision'] == 'in_network_contract_supported':
        assert benefits['network_status'] == 'in_network'
        assert benefits['network_source'] == 'clinic_group_agreement'
        assert network_participation.verified_in_network(benefits)
    elif invalid != 'date':
        assert benefits['network_status'] == 'unknown'


def test_signed_blue_agreement_prices_its_local_plan_after_payer_product_reconciliation(monkeypatch):
    payer, network, _, inputs, source = setup_path(monkeypatch)
    payer['display_name'] = 'Blue Cross Blue Shield of Texas'
    source.update(plan='BlueChoice PPO', payer_plan_names=['BlueChoice PPO'])
    document = {'id': 'signed-blue-contract', 'kind': 'contract', 'content_type': 'application/pdf',
                'label': 'Signed Blue Choice agreement', 'payer': payer['display_name'],
                'effective_from': '2026-01-01', 'sha256': 'synthetic-digest'}
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: [document])
    monkeypatch.setattr(api.staff_store, 'get_library', lambda *_: {**document, 'extraction': {
        'sha256': 'synthetic-digest', 'pages': [{'text': 'Executed group agreement. Attachment A: Blue Choice PPO network.'}]}})
    monkeypatch.setattr(pricing.library_network_exclusions, 'applicable_exclusion', lambda *_: None)
    monkeypatch.setattr(pricing.inventory_certification, 'applicable', lambda *_: None)
    monkeypatch.setattr(api, '_network_contract_evidence', lambda *_: {'document_id': document['id']})
    matched = []
    def rates(_practice, profile, selected_network, _day, codes):
        matched.append((profile['rate_plan_matcher'] if 'rate_plan_matcher' in profile else profile['plan_matcher'],
                        selected_network['id'], [row['code'] for row in codes]))
        return [{'code': '99213', 'allowed_cents': 7615}]
    monkeypatch.setattr(api.commercial_store, 'matching_rates', rates)
    monkeypatch.setattr(api.visit_estimate, 'price_lines', lambda _codes, prices, *_args, **_kwargs:
                        {'complete': bool(prices), 'lines': prices})
    result = {'payer': payer['display_name'], 'plan_details': {'stedi': {'names': ['BlueChoice PPO']}},
              'codes': [{'id': 'visit', 'code': '99213', 'units': 1, 'modifiers': []}],
              'issues': [], 'service_selection_status': 'preview',
              'identity': {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}}
    benefits = {'active': True, 'service_date_matches': True, 'network_status': 'unknown', 'network_conflict': False}
    api._attach_previsit_pricing(result, 'clinic', inputs, source, 'payer-route', benefits)
    assert result['network_evidence']['decision'] == 'in_network_contract_supported'
    assert matched == [('CI', network['id'], ['99213'])]
    assert result['price_range']['complete']
    inputs.update(reason='Televisit', appointment_type='Televisit')
    result.update(issues=[])
    api._attach_previsit_pricing(result, 'clinic', inputs, source, 'payer-route', benefits)
    assert result['network_evidence']['decision'] == 'in_network_contract_supported'
    assert not result['price_range']['complete']
    assert any('POS 10 or 02' in issue for issue in result['issues'])


@pytest.mark.parametrize('missing', [None, 'local_payer_alias', 'home_plan', 'product', 'bluecard_clause',
                                     'rendering', 'tin', 'location', 'payer_network'])
def test_bluecard_ppo_group_agreement_uses_home_plan_and_exact_provider_scope(monkeypatch, missing):
    payer, network, _, inputs, source = setup_path(monkeypatch)
    payer['display_name'] = 'Blue Cross Blue Shield of Texas'
    source['payer_plan_names'] = ['MED/SURG - PPO']
    source['payer_verification_party'] = {'name': 'BCBS MINNESOTA', 'payer_id': 'synthetic-home',
                                          'evidence_path': 'plans[0].benefits.statuses[0].relatedEntities[0]'}
    if missing == 'home_plan':
        source.pop('payer_verification_party')
    elif missing == 'product':
        source['payer_plan_names'] = ['MED/SURG - HMO']
    elif missing == 'rendering':
        inputs['rendering_provider']['npi'] = '3333333333'
    elif missing == 'tin':
        source['billing_provider']['tin'] = '000000000'
    elif missing == 'location':
        source['location_id'] = 'other-office'
    elif missing == 'payer_network':
        source['payer_network_names'] = ['Other Network']
    attachment = ('ATTACHMENT A TEXAS PROVIDER NETWORKS\n'
                  'Authorized Signature:\nBlue Choice PPO Provider Network\n'
                  'Signed by example\n06/16/2026\nDate: signed electronically')
    clause = ('Executed professional agreement. 3.1.1 BlueCard. Provider acknowledges and agrees '
              'that Provider will provide or arrange for Covered Services to Covered Persons '
              'under the BlueCard Program.')
    if missing == 'bluecard_clause':
        clause = 'Executed professional agreement without a BlueCard participation clause.'
    document = {'id': 'bluecard-contract', 'kind': 'contract', 'content_type': 'application/pdf',
                'label': 'Signed example agreement', 'payer': payer['display_name'],
                'effective_from': '2026-06-16', 'sha256': 'synthetic-digest'}
    if missing == 'local_payer_alias':
        document['payer'] = 'BCBS TX'
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: [document])
    monkeypatch.setattr(api.staff_store, 'get_library', lambda *_: {**document, 'extraction': {
        'sha256': 'synthetic-digest', 'pages': [{'text': clause}, {'text': attachment}]}})
    monkeypatch.setattr(pricing.library_network_exclusions, 'applicable_exclusion', lambda *_: None)
    monkeypatch.setattr(pricing.inventory_certification, 'applicable', lambda *_: None)
    monkeypatch.setattr(api, '_previsit_range', lambda *_args, **_kwargs: ({'lines': [], 'complete': False}, []))
    result = {'payer': payer['display_name'], 'codes': [], 'issues': [],
              'identity': {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}}
    benefits = {'active': True, 'service_date_matches': True, 'network_status': 'unknown'}
    api._attach_previsit_pricing(result, 'clinic', inputs, source, 'payer-route', benefits)
    if missing in {'bluecard_clause', 'rendering', 'tin', 'location'}:
        assert benefits['network_status'] == 'unknown'
        assert result['network_evidence']['decision'] == 'lacking_applicable_network_evidence'
    else:
        assert benefits['network_status'] == 'in_network'
        assert benefits['network_source'] == 'clinic_group_agreement'
        assert result['network_evidence']['product_network_source'] == (
            'clinic_blue_contract_policy' if missing == 'home_plan' else 'signed_bluecard_agreement')
        if missing != 'home_plan':
            assert result['network_evidence']['bluecard_clause_source'] == 'Page 1, BlueCard participation clause'
        assert result['network_evidence']['network_attachment_source'] == 'signed network page'
        result['benefits'] = benefits
        assert collection_guidance.build(result)['network_source'] == (
            'Clinic Blue contract policy and scoped provider-network record' if missing == 'home_plan' else
            'Signed Texas BlueCard agreement and scoped clinic provider-network record')


def test_verification_party_cannot_bind_a_different_plan_product():
    response = {'plans': [
        {'name': 'MED/SURG - PPO', 'benefits': {'statuses': [
            {'status': 'Active', 'service': {'system': 'STC', 'value': '30'}}]}},
        {'name': 'Other Medical Product', 'benefits': {'statuses': [
            {'status': 'Active', 'service': {'system': 'STC', 'value': '30'},
             'relatedEntities': [{'type': 'PARTY_PERFORMING_VERIFICATION',
                                  'name': {'organization': 'BCBS MINNESOTA'},
                                  'payerId': 'synthetic-home'}]}]}}]}
    assert api.commercial.plan_details(response)['verification_payer'] is None


@pytest.mark.parametrize('home_name', ['BCBS MINNESOTA', 'Blue Cross Blue Shield of Illinois'])
def test_blue_home_payer_route_uses_scoped_texas_bluecard_contract(monkeypatch, home_name):
    payer, network, _, inputs, source = setup_path(monkeypatch)
    payer['display_name'] = home_name
    local = {'id': 'local-texas', 'display_name': 'Blue Cross and Blue Shield of Texas',
             'stedi_payer_id': 'texas-route', 'status': 'staff_guidance_enabled'}
    network['payer_connection_id'] = local['id']
    source['payer_plan_names'] = ['MED/SURG - PPO']
    source.pop('payer_verification_party', None)
    monkeypatch.setattr(api.commercial_store, 'list_connections', lambda *_: [payer, local])
    document = {'id': 'texas-agreement', 'kind': 'contract', 'content_type': 'application/pdf',
                'payer': 'BCBS TX', 'effective_from': '2026-06-16', 'sha256': 'synthetic-digest'}
    extraction = {'sha256': 'synthetic-digest', 'pages': [
        {'text': 'Executed agreement. BlueCard. Provider acknowledges and agrees that '
                 'Provider will provide or arrange for Covered Services under the BlueCard Program.'},
        {'text': 'ATTACHMENT A TEXAS PROVIDER NETWORKS\nAuthorized Signature:\n'
                 'Blue Choice PPO Provider Network\nSigned by example\n06/16/2026\nDate: signed electronically'}]}
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: [document])
    monkeypatch.setattr(api.staff_store, 'get_library', lambda *_: {**document, 'extraction': extraction})
    result = {'plan_details': {'stedi': {'names': ['MED/SURG - PPO']}}}
    benefits = {'active': True, 'network_status': 'unknown'}
    supported = group_contract_support.resolve('clinic', payer, inputs, source, result, benefits)
    assert supported['decision'] == 'in_network_contract_supported'
    assert supported['home_plan'] == home_name
    assert supported['home_plan_evidence_path'] == 'Stedi eligibility payer route'
    assert supported['document_id'] == document['id']
    monkeypatch.setattr(pricing.library_network_exclusions, 'applicable_exclusion', lambda *_: None)
    monkeypatch.setattr(pricing.inventory_certification, 'applicable', lambda *_: None)
    monkeypatch.setattr(api, '_previsit_range', lambda *_args, **_kwargs: ({'lines': [], 'complete': False}, []))
    result.update(payer=home_name, codes=[], issues=[])
    api._attach_previsit_pricing(result, 'clinic', inputs, source, 'payer-route', benefits)
    assert benefits['network_status'] == 'in_network'
    assert benefits['network_source'] == 'clinic_group_agreement'
    source['payer_plan_names'] = ['MED/SURG - HMO']
    result['plan_details']['stedi']['names'] = ['MED/SURG - HMO']
    assert group_contract_support.resolve('clinic', payer, inputs, source, result, benefits)['product'] == 'MED/SURG - HMO'


@pytest.mark.parametrize('practice_id', ['clinic', 'primary'])
def test_blue_home_route_without_own_connection_uses_texas_agreement(monkeypatch, practice_id):
    _, network, _, inputs, source = setup_path(monkeypatch)
    local = {'id': 'local-texas', 'display_name': 'BCBS Texas',
             'stedi_payer_id': 'texas-route', 'status': 'staff_guidance_enabled'}
    network['payer_connection_id'] = local['id']
    source['payer_plan_names'] = ['MED/SURG - PPO']
    monkeypatch.setattr(api.commercial_store, 'list_connections', lambda *_: [local])
    document = {'id': 'texas-agreement', 'kind': 'contract', 'content_type': 'application/pdf',
                'payer': 'BCBS Texas', 'effective_from': '2026-06-16', 'sha256': 'digest'}
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: [document])
    monkeypatch.setattr(api.staff_store, 'get_library', lambda *_: {**document, 'extraction': {
        'sha256': 'digest', 'pages': [
            {'text': 'Executed agreement. BlueCard. Provider acknowledges and agrees that '
                     'Provider will provide or arrange for Covered Services under the BlueCard Program.'},
            {'text': 'ATTACHMENT A TEXAS PROVIDER NETWORKS\nAuthorized Signature:\n'
                     'Blue Choice PPO Provider Network\nSigned by example\n06/16/2026\nDate: signed electronically'}]}})
    monkeypatch.setattr(pricing.library_network_exclusions, 'applicable_exclusion', lambda *_: None)
    priced_routes = []
    def capture_rate_route(*args, **_kwargs):
        priced_routes.append((args[3], args[2].get('plan')))
        return {'lines': [], 'complete': False}, []
    monkeypatch.setattr(api, '_previsit_range', capture_rate_route)
    result = {'payer': 'BCBS MINNESOTA', 'stedi_payer': {'name': 'BCBS MINNESOTA', 'id': 'home-route'},
              'plan_details': {'stedi': {'names': ['MED/SURG - PPO']}},
              'codes': [], 'issues': [],
              'identity': {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}}
    benefits = {'active': True, 'service_date_matches': True, 'network_status': 'unknown'}
    api._attach_previsit_pricing(result, practice_id, inputs, source, 'home-route', benefits)
    assert benefits['network_status'] == 'in_network'
    assert priced_routes[0] == ('local-texas', 'CI')
    assert result['network_evidence']['product_network_source'] == 'signed_bluecard_agreement'
    assert result['network_evidence']['home_plan'] == 'BCBS MINNESOTA'
    saved = {'stedi_payer': result['stedi_payer'], 'plan_details': result['plan_details'],
             'identity': result['identity'],
             'benefits': {'active': True, 'service_date_matches': True, 'network_status': 'unknown'},
             'network_evidence': {'decision': 'lacking_applicable_network_evidence'}}
    case = {'previsit_context': {'inputs': inputs, 'source': source, 'payer_id': 'home-route'}}
    recheck_saved_network_evidence(saved, case, 'clinic', None)
    assert saved['benefits']['network_status'] == 'in_network'
    assert saved['network_evidence']['product_network_source'] == 'signed_bluecard_agreement'
    stale_route = {**result, 'stedi_payer': {'name': 'BCBS MINNESOTA', 'id': 'different-route'},
                   'issues': []}
    stale_benefits = {'active': True, 'service_date_matches': True, 'network_status': 'unknown'}
    api._attach_previsit_pricing(stale_route, 'clinic', inputs, source, 'home-route', stale_benefits)
    assert stale_benefits['network_status'] == 'unknown'


@pytest.mark.parametrize('invalid', ['fep', 'dental', 'wrong_home', 'wrong_network',
                                     'missing_texas_connection', 'wrong_contract', 'wrong_provider',
                                     'stale_product', 'inactive'])
def test_blue_home_route_does_not_extend_texas_ppo_agreement_beyond_scope(monkeypatch, invalid):
    payer, network, _, inputs, source = setup_path(monkeypatch)
    payer['display_name'] = 'BCBS MINNESOTA'
    local = {'id': 'local-texas', 'display_name': 'BCBS Texas',
             'status': 'staff_guidance_enabled'}
    network['payer_connection_id'] = local['id']
    source['payer_plan_names'] = ['MED/SURG - PPO']
    document = {'id': 'texas-agreement', 'kind': 'contract', 'content_type': 'application/pdf',
                'payer': 'BCBS Texas', 'effective_from': '2026-06-16', 'sha256': 'digest'}
    extraction = {'sha256': 'digest', 'pages': [
        {'text': 'Executed agreement. BlueCard. Provider acknowledges and agrees that '
                 'Provider will provide or arrange for Covered Services under the BlueCard Program.'},
        {'text': 'ATTACHMENT A TEXAS PROVIDER NETWORKS\nAuthorized Signature:\n'
                 'Blue Choice PPO Provider Network\nSigned by example\n06/16/2026\nDate: signed electronically'}]}
    monkeypatch.setattr(api.commercial_store, 'list_connections', lambda *_: [payer, local])
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: [document])
    monkeypatch.setattr(api.staff_store, 'get_library', lambda *_: {**document, 'extraction': extraction})
    if invalid == 'fep':
        source['payer_plan_names'] = ['Federal Employee PPO']
    elif invalid == 'dental':
        source['payer_plan_names'] = ['Dental PPO']
    elif invalid == 'wrong_home':
        source['payer_verification_party'] = {'name': 'BCBS Illinois', 'payer_id': 'other-home'}
    elif invalid == 'wrong_network':
        source['payer_network_names'] = ['BlueHPN']
    elif invalid == 'missing_texas_connection':
        monkeypatch.setattr(api.commercial_store, 'list_connections', lambda *_: [payer])
    elif invalid == 'wrong_contract':
        document['payer'] = 'BCBS Illinois'
    elif invalid == 'wrong_provider':
        inputs['rendering_provider']['npi'] = '3333333333'
    result = {'plan_details': {'stedi': {'names': source['payer_plan_names']}}}
    if invalid == 'stale_product':
        result['plan_details']['stedi']['identified_product'] = 'Different PPO'
    benefits = {'active': True, 'network_status': 'unknown'}
    if invalid == 'inactive':
        benefits['active'] = False
    supported = group_contract_support.resolve('clinic', payer, inputs, source, result, benefits)
    if invalid in {'fep', 'wrong_network'}:
        assert supported and supported['product_network_source'] == 'signed_bluecard_agreement'
    else:
        assert supported is None


def test_patient_bound_network_name_supports_group_contract_without_rate_match(monkeypatch):
    payer, network, profile, inputs, source = setup_path(monkeypatch)
    network['evidence_reference'] = 's3://synthetic/group-setup.json'
    profile['rules']['library_source'] = {}
    source['payer_plan_names'] = ['Example PPO Gold']
    source['payer_network_names'] = ['Blue Choice PPO']
    document = {'id': 'group-document', 'kind': 'contract', 'content_type': 'application/pdf',
                'label': 'Example group agreement', 'payer': payer['display_name'],
                'effective_from': '2026-01-01', 'sha256': 'digest'}
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: [document])
    monkeypatch.setattr(api.staff_store, 'get_library', lambda *_: {**document, 'extraction': {
        'sha256': 'digest', 'pages': [{'text': 'Signed group agreement. Attachment A: Blue Choice PPO.'}]}})
    monkeypatch.setattr(pricing.library_network_exclusions, 'applicable_exclusion', lambda *_: None)
    monkeypatch.setattr(pricing.inventory_certification, 'applicable', lambda *_: None)
    monkeypatch.setattr(api, '_previsit_range', lambda *_args, **_kwargs: ({'lines': [], 'complete': False}, []))
    result = {'payer': payer['display_name'], 'codes': [], 'issues': [],
              'identity': {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}}
    benefits = {'active': True, 'network_status': 'unknown'}
    api._attach_previsit_pricing(result, 'clinic', inputs, source, 'payer-route', benefits)
    assert result['network_evidence']['decision'] == 'in_network_contract_supported'
    assert result['network_evidence']['product_network_source'] == 'patient_bound_payer_network'
    assert benefits['network_status'] == 'in_network'
    assert network_participation.verified_in_network(benefits)
    result['benefits'] = benefits
    explanation = amount_explanation.build(result, {'amount_cents': None, 'basis': 'missing_collection_inputs'})
    assert explanation['reason_code'] != 'provider_credentialing_unresolved'


def test_any_payer_contract_path_promotes_dated_member_network_to_in_network(monkeypatch):
    payer, network, _, inputs, source = setup_path(monkeypatch)
    payer['display_name'] = 'Example Health'
    network['network_name'] = 'Metro PPO'
    source['payer_plan_names'] = ['Example PPO Gold']
    source['payer_network_names'] = ['Metro PPO']
    document = {'id': 'signed-contract', 'kind': 'contract', 'content_type': 'application/pdf',
                'payer': 'Example Health', 'effective_from': '2026-01-01', 'sha256': 'digest'}
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: [document])
    monkeypatch.setattr(api.staff_store, 'get_library', lambda *_: {**document, 'extraction': {
        'sha256': 'digest', 'pages': [{'text': 'Signed agreement. Attachment A: Metro PPO network.'}]}})
    monkeypatch.setattr(pricing.library_network_exclusions, 'applicable_exclusion', lambda *_: None)
    monkeypatch.setattr(pricing.inventory_certification, 'applicable', lambda *_: None)
    monkeypatch.setattr(api, '_previsit_range', lambda *_args, **_kwargs: ({'lines': [], 'complete': False}, []))
    identity = {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}
    benefits = {'active': True, 'network_status': 'unknown', 'service_date_matches': None,
                'coverage_evidence': {'status': 'ACTIVE', 'start': '2026-01-01', 'end': '2026-12-31'}}
    source['payer_plan_bound'] = patient_plan_applies(benefits, identity, inputs['service_date'])
    result = {'payer': payer['display_name'], 'codes': [], 'issues': [], 'identity': identity}
    api._attach_previsit_pricing(result, 'clinic', inputs, source, 'payer-route', benefits)
    assert benefits['network_status'] == 'in_network'
    assert benefits['network_source'] == 'clinic_group_agreement'
    assert result['network_evidence']['product_network_source'] == 'patient_bound_payer_network'
    assert network_participation.verified_in_network(benefits)
    benefits['service_date_matches'] = False
    assert not patient_plan_applies(benefits, identity, inputs['service_date'])
    benefits['service_date_matches'] = None
    benefits['coverage_evidence']['end'] = '2026-10-20'
    assert not patient_plan_applies(benefits, identity, inputs['service_date'])
    benefits['coverage_evidence']['end'] = '2026-12-31'
    source['payer_network_names'] = []
    assert group_contract_support.resolve('clinic', payer, inputs, source, result, benefits) is None


@pytest.mark.parametrize('practice_id', ['clinic', network_participation.NMCT_PRACTICE_ID])
def test_reconciled_group_agreement_supplies_in_network_tier(monkeypatch, practice_id):
    payer, network, profile, inputs, source = setup_path(monkeypatch)
    source['payer_plan_names'] = ['Preferred Provider Option Medical']
    network['evidence_reference'] = 'library:signed-group-contract'
    profile['rules']['library_source'] = {
        'document_id': 'signed-group-contract', 'reference': network['evidence_reference'],
        'sha256': 'synthetic-digest', 'effective_from': '2026-06-16',
        'origin': 'signed_group_agreement', 'locator': 'Page 2, signed network attachment'}
    document = {'id': 'signed-group-contract', 'kind': 'contract', 'content_type': 'application/pdf',
                'label': 'Signed group agreement', 'payer': payer['display_name'],
                'sha256': 'synthetic-digest'}
    monkeypatch.setattr(api.staff_store, 'get_library', lambda *_: document)
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: [document])
    monkeypatch.setattr(pricing.library_network_exclusions, 'applicable_exclusion', lambda *_: None)
    monkeypatch.setattr(pricing.inventory_certification, 'applicable', lambda *_: None)
    monkeypatch.setattr(api, '_previsit_range', lambda *_args, **_kwargs: ({'lines': [], 'complete': False}, []))
    result = {'payer': payer['display_name'], 'codes': [], 'issues': [],
              'identity': {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}}
    benefits = {'active': True, 'network_status': 'unknown'}
    api._attach_previsit_pricing(result, practice_id, inputs, source, 'payer-route', benefits)
    assert benefits['network_status'] == 'in_network'
    assert benefits['network_source'] == 'clinic_group_agreement'
    assert result['network_evidence']['decision'] == 'in_network_contract_supported'
    assert network_participation.outcome(benefits, result['network_evidence']) == 'IN_NETWORK_CONTRACT_SUPPORTED'
    assert network_participation.verified_in_network(benefits)
    inputs['service_date'] = '2026-06-15'
    assert not pricing._network_contract_evidence('clinic', network, profile, inputs['service_date']).get('document_id')


def test_saved_nmct_linked_group_agreement_survives_read_recheck(monkeypatch):
    payer, network, profile, inputs, source = setup_path(monkeypatch)
    payer['display_name'] = 'Blue Cross Blue Shield Tx'
    profile['rules']['library_source'].update(sha256='synthetic-digest', origin='signed_group_agreement')
    document = {'id': 'synthetic-contract', 'kind': 'contract', 'content_type': 'application/pdf',
                'label': 'Signed Blue agreement', 'payer': payer['display_name'],
                'sha256': 'synthetic-digest', 'effective_from': '2026-01-01'}
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: [document])
    monkeypatch.setattr(api.staff_store, 'get_library', lambda *_: document)
    source['payer_plan_names'] = ['PREFERRED PROVIDER OPTION PLUS MEDICAL']
    evidence = pricing._network_contract_evidence('primary', network, profile, DAY)
    assert evidence['origin'] == 'signed_group_agreement'
    result = {'payer': payer['display_name'], 'identity': {'status': 'matched',
                  'binding': 'synthetic-member', 'match_version': 2},
              'plan_details': {'stedi': {'names': source['payer_plan_names']}},
              'benefits': {'active': True, 'service_date_matches': None,
                           'coverage_evidence': {'status': 'ACTIVE', 'start': '2026-01-01'},
                           'network_status': 'in_network', 'network_source': 'clinic_group_agreement'},
              'network_evidence': {**evidence, 'decision': 'in_network_contract_supported'},
              'issues': []}
    case = {'previsit_context': {'payer_id': 'payer-route', 'inputs': inputs, 'source': source}}
    recheck_saved_network_evidence(result, case, 'primary', payer)
    assert result['benefits']['network_status'] == 'in_network'
    assert result['benefits']['network_source'] == 'clinic_group_agreement'
    assert result['network_evidence']['decision'] == 'in_network_contract_supported'
    assert result['issues'] == []

    changed = {**case, 'previsit_context': {**case['previsit_context'], 'inputs': {
        **inputs, 'rendering_provider': {'npi': '3333333333'}}}}
    recheck_saved_network_evidence(result, changed, 'primary', payer)
    assert result['benefits']['network_status'] == 'in_network'
    assert result['benefits']['network_source'] == 'clinic_nmct_insurer_policy'
    assert 'document_id' not in result['network_evidence']


def test_group_agreement_allows_approved_copay_advance():
    benefits = {'active': True, 'service_date_matches': True, 'network_status': 'in_network',
                'network_source': 'clinic_group_agreement',
                'identity': {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}}
    result = {'benefits': benefits, 'identity': benefits['identity'],
              'network_evidence': {'decision': 'in_network_contract_supported'},
              'service_selection_status': 'selected',
              'price_range': {'complete': True, 'patient_min_cents': 4000, 'patient_max_cents': 4000,
                              'lines': [{'code': '99213', 'units': 1,
                                         'benefits': {'active': True, 'copay_cents': 4000,
                                                      'copay_period': 'VISIT', 'deductible_applies': False,
                                                      'coinsurance_percent': '0'}}]},
              'arrival_collection': {'amount_cents': 4000, 'status': 'copay_only'},
              'collection_policy': {'mode': 'collect_verified_copay', 'reference': 'synthetic-rule',
                                    'approved_at': '2026-01-01', 'approved_by': 'synthetic-admin'}}
    guidance = collection_guidance.build(result)
    assert guidance['network'] == 'In network · clinic agreement'
    assert guidance['amount_cents'] == 4000
    result['collection_policy'] = {}
    assert collection_guidance.build(result)['amount_cents'] is None


def test_saved_result_reuses_current_group_contract_without_payer_transaction(monkeypatch):
    payer, network, _, inputs, source = setup_path(monkeypatch)
    payer['display_name'] = 'BCBS Texas'
    network['evidence_reference'] = 's3://synthetic/setup.json'
    document = {'id': 'group-document', 'kind': 'contract', 'content_type': 'application/pdf',
                'label': 'Signed group agreement', 'payer': payer['display_name'],
                'effective_from': '2026-01-01', 'sha256': 'digest'}
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: [document])
    monkeypatch.setattr(api.staff_store, 'get_library', lambda *_: {**document, 'extraction': {
        'sha256': 'digest', 'pages': [{'text': 'Executed agreement. Attachment A: Blue Choice PPO.'}]}})
    raw = json.dumps({'plans': [{'name': 'BASIC'}],
                      'subscriber': {'memberId': 'R-SYNTHETIC', 'groupNumber': '33A'},
                      'x12': 'fepblue.org'}).encode()
    monkeypatch.setattr('app.api.routers.commercial_flow.commercial_previsit_network_guard.object_store.get_object_bytes',
                        lambda *_: raw)
    case = {'previsit_context': {'inputs': inputs, 'source': source},
            'previsit_raw_object_key': 'synthetic-protected-object',
            'previsit_raw_sha256': hashlib.sha256(raw).hexdigest()}
    result = {'plan_details': {'stedi': {'names': ['BASIC']}},
              'identity': {'status': 'matched', 'binding': 'synthetic', 'match_version': 2},
              'benefits': {'active': True, 'service_date_matches': None, 'network_status': 'unknown',
                           'coverage_evidence': {'status': 'ACTIVE', 'start': '2026-01-01'}},
              'network_evidence': {'decision': 'lacking_applicable_network_evidence'}}
    recheck_saved_network_evidence(result, case, 'clinic', payer)
    assert result['network_evidence']['decision'] == 'in_network_contract_supported'
    assert result['plan_details']['stedi']['identified_product'] == 'FEP Blue Basic PSHB'
    assert result['benefits']['network_status'] == 'in_network'
    assert network_participation.verified_in_network(result['benefits'])
    changed = {**case, 'previsit_context': {**case['previsit_context'], 'inputs': {
        **inputs, 'rendering_provider': {'npi': '3333333333'}}}}
    stale = {'plan_details': result['plan_details'], 'identity': result['identity'],
             'benefits': {'active': True, 'service_date_matches': True, 'network_status': 'unknown'},
             'network_evidence': {'decision': 'lacking_applicable_network_evidence'}}
    recheck_saved_network_evidence(stale, changed, 'clinic', payer)
    assert stale['network_evidence']['decision'] != 'in_network_contract_supported'
    assert stale['benefits']['network_status'] == 'unknown'


def test_saved_bluecard_result_recovers_home_plan_from_retained_response(monkeypatch):
    payer, network, _, inputs, source = setup_path(monkeypatch)
    payer['display_name'] = 'Blue Cross Blue Shield of Texas'
    network['evidence_reference'] = 's3://synthetic/setup.json'
    document = {'id': 'synthetic-bluecard-contract', 'kind': 'contract',
                'content_type': 'application/pdf', 'label': 'Signed example agreement',
                'payer': payer['display_name'], 'effective_from': '2026-06-16', 'sha256': 'digest'}
    extraction = {'sha256': 'digest', 'pages': [
        {'text': 'Executed agreement. 3.1.1 BlueCard. Provider acknowledges and agrees '
                 'that Provider will provide or arrange for Covered Services under the BlueCard Program.'},
        {'text': 'ATTACHMENT A TEXAS PROVIDER NETWORKS\nAuthorized Signature:\n'
                 'Blue Choice PPO Provider Network\nSigned by example\n06/16/2026\nDate: signed electronically'}]}
    monkeypatch.setattr(api.staff_store, 'list_library', lambda *_: [document])
    monkeypatch.setattr(api.staff_store, 'get_library', lambda *_: {**document, 'extraction': extraction})
    raw = json.dumps({'plans': [{'benefits': {'statuses': [{
        'status': 'ACTIVE', 'service': {'system': 'STC', 'value': '30'},
        'planCoverageDescription': 'MED/SURG - PPO', 'relatedEntities': [{
            'type': 'PARTY_PERFORMING_VERIFICATION', 'name': {'organization': 'BCBS MINNESOTA'},
            'payerId': 'synthetic-home'}]}]}}]}).encode()
    monkeypatch.setattr('app.api.routers.commercial_flow.commercial_previsit_network_guard.object_store.get_object_bytes',
                        lambda *_: raw)
    case = {'previsit_context': {'inputs': inputs, 'source': source},
            'previsit_raw_object_key': 'synthetic-protected-object',
            'previsit_raw_sha256': hashlib.sha256(raw).hexdigest()}
    result = {'plan_details': {'stedi': {'names': ['MED/SURG - PPO']}},
              'identity': {'status': 'matched', 'binding': 'synthetic', 'match_version': 2},
              'benefits': {'active': True, 'service_date_matches': True, 'network_status': 'unknown'},
              'network_evidence': {'decision': 'lacking_applicable_network_evidence'}}
    recheck_saved_network_evidence(result, case, 'clinic', payer)
    assert result['plan_details']['stedi']['verification_payer']['name'] == 'BCBS MINNESOTA'
    assert result['network_evidence']['product_network_source'] == 'signed_bluecard_agreement'
    assert result['benefits']['network_status'] == 'in_network'


def test_saved_new_network_reprices_office_copay_from_protected_response(monkeypatch):
    from test_visit_estimate import payload as synthetic_payload

    raw_response = synthetic_payload()
    raw_response['benefitsInformation'].append({
        'code': 'B', 'serviceTypeCodes': ['98'], 'coverageLevelCode': 'IND',
        'inPlanNetworkIndicatorCode': 'Y', 'timeQualifierCode': '27', 'benefitAmount': '30'})
    raw = json.dumps(raw_response).encode()
    monkeypatch.setattr(api.object_store, 'get_object_bytes', lambda *_: raw)
    monkeypatch.setattr(api, '_previsit_practice_path',
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(
                            api.HTTPException(409, 'No exact CPT fee schedule')))
    identity = {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}
    benefits = {**api.commercial.normalize_stedi_271(raw_response, '98', True),
                'identity': identity, 'network_status': 'in_network',
                'network_source': 'clinic_group_agreement'}
    case = {'previsit_context': {'inputs': {'service_date': DAY,
                'place_of_service': '11', 'rendering_provider': {'npi': '2222222222'}},
            'source': {'plan': 'CI', 'billing_provider': {'npi': '1111111111'},
                       'location_id': 'office'}, 'payer_id': 'payer-route'},
            'previsit_raw_object_key': 'synthetic-protected-object',
            'previsit_raw_sha256': hashlib.sha256(raw).hexdigest()}
    result = {'benefits': benefits, 'identity': identity,
              'plan_details': {'stedi': {'names': ['Choice Medical']}},
              'codes': [{'id': 'office', 'code': '99203', 'units': 1}],
              'price_range': {'lines': []}, 'arrival_collection': {'amount_cents': None}}
    _reprice_saved_new_network(result, case, 'clinic', {'id': 'payer'})
    assert result['price_range']['lines'][0]['benefits']['copay_cents'] == 3000
    assert 'arrival_collection' not in result


def test_requirement_context_uses_only_approved_contract_product():
    result = {'payer': 'BCBS Texas', 'benefit_source': 'Stedi',
              'codes': [{'id': 'office', 'code': '99213', 'units': 1}],
              'benefits': {'active': True, 'service_date_matches': True,
                           'network_status': 'in_network',
                           'identity': {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}},
              'network_evidence': {'network_name': 'Blue Choice PPO',
                                   'product_mapping_approval': {'contract_product': 'Blue Choice PPO Basic'}},
              'insurance_details': {'group_number': 'SYNTHETIC', 'member_id': 'SYNTHETIC'},
              'plan_details': {'stedi': {'names': ['BASIC'], 'group_number': 'SYNTHETIC'}}}
    service = SimpleNamespace(staff_store=SimpleNamespace(get_library=lambda *_: None),
                              commercial_store=SimpleNamespace(list_cpt_requirements=lambda *_: []),
                              contract_requirements=contract_requirements,
                              _requirement_candidates=lambda *_: [])
    source = {'plan': 'CI', 'plan_details': {'ecw': ['CI']}, 'billing_provider': {'npi': '1111111111'}}
    inputs = {'service_date': DAY, 'rendering_provider': {'npi': '2222222222'},
              'place_of_service': '11'}
    session = {'practice_id': 'clinic'}
    connections = [{'stedi_payer_id': 'route', 'display_name': 'BCBS Texas'}]
    requirements.attach_requirements(service, result, {}, inputs, source, session, connections, 'route')
    assert result['requirement_evidence']['referral']['status'] == 'Not required'
    assert result['requirement_evidence']['authorization']['status'] == 'Verification required'
    result['network_evidence'].pop('product_mapping_approval')
    requirements.attach_requirements(service, result, {}, inputs, source, session, connections, 'route')
    assert result['requirement_evidence']['referral']['status'] == 'Verification required'


def test_televisit_does_not_submit_cpt_check_using_clinic_office_pos(monkeypatch):
    from app.insurance import stedi_cpt_authorization
    monkeypatch.setattr(stedi_cpt_authorization, 'visit_coverage_bound', lambda *_: True)
    benefits = {'active': True, 'network_status': 'in_network',
                'identity': {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}}
    result = {'codes': [{'code': '99213'}], 'benefits': benefits, 'identity': benefits['identity']}
    case = {'id': 'synthetic'}
    returned = asyncio.run(requirements.check_cpt_authorization(
        SimpleNamespace(re=re), result, case, {},
        {'service_date': '2026-10-29', 'place_of_service': '11', 'reason': 'Televisit'},
        {}, 'synthetic-key'))
    assert returned is case
    assert 'cpt_authorization' not in case


def test_cigna_open_access_plus_diagnostics_do_not_require_published_precertification():
    from app.insurance.requirements import published
    result = {'payer': 'Cigna', 'benefit_source': 'Stedi',
              'benefits': {'active': True, 'network_status': 'in_network'}}
    context = {'service_date': '2026-10-28', 'payer_names': {'cigna'}, 'member_id': 'SYNTHETIC'}
    with patch.object(published.stedi_cpt_authorization, 'visit_coverage_bound', return_value=True), \
         patch.object(published, 'payer_identity_verified', return_value=True):
        for code in ('95907', '95908', '95913', '95885', '95886', '99203'):
            decision = published._published_rule('authorization', result, context, ['Open Access Plus'], {code})
            assert decision['status'] == 'Not required'
        for code in ('64612', '64615', 'J0585'):
            decision = published._published_rule('authorization', result, context, ['Open Access Plus'], {code})
            assert decision['status'] == 'Required'


def test_bluecard_signed_clause_accepts_pdf_line_breaks_but_requires_both_commitments():
    from app.insurance.group_contract_support import _signed_bluecard_clause
    clause = "BlueCard. Provider acknowledges\n and agrees that Provider will provide or\narrange for Covered Services under the program."
    assert _signed_bluecard_clause({"pages": [{"text": clause}]}) == "Page 1, BlueCard participation clause"
    assert _signed_bluecard_clause({"pages": [{"text": clause.replace("provide or\narrange", "consider")}]}) is None



@pytest.mark.parametrize('payer', ['Blue Cross Blue Shield', 'BCBS TX', 'Aetna', 'Cigna', 'Humana',
                                   'United Healthcare', 'UHC', 'Medicare Part A and B'])
def test_nmct_insurer_policy_covers_all_networks(payer):
    benefits = {'active': True, 'original_medicare': payer.startswith('Medicare')}
    result = {}
    assert network_participation.apply_nmct_insurer_policy(result, benefits, 'primary', payer, plan_bound=True)
    assert network_participation.verified_in_network(benefits)
    assert result['network_evidence']['source'] == 'clinic_nmct_insurer_policy'
    assert 'document_id' not in result['network_evidence']


@pytest.mark.parametrize('code', ['99203', '99204', '99213', '99214'])
def test_nmct_office_requirements_hmo_exception(code):
    result = {'codes': [{'code': code}], 'benefits': {'active': True}, 'payer': 'Example Health'}
    context = {'nmct': True, 'service_date': DAY, 'plans': ['Example PPO']}
    decisions = api.contract_requirements.evaluate(result, context, [])
    for kind in ('referral', 'authorization'):
        assert decisions[kind]['status'] == 'Not required'
        assert decisions['procedures'][0][kind]['status'] == 'Not required'
    context['plans'] = ['Example HMO-POS']
    decisions = api.contract_requirements.evaluate(result, context, [])
    for kind in ('referral', 'authorization'):
        assert decisions[kind]['status'] == 'Verification required'
