"""Synthetic checks for active clinic CPT authorization boundaries."""

import pytest
import re
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.api.routers.commercial_flow.commercial_previsit_catalog import build_catalog
from app.core.patient_schema_insurance import initialize_insurance
from app.insurance import cpt_policy, cpt_policy_seed, cpt_suggester, network_participation, prebooking


POLICY = {'practice_id': 'primary', 'version': 1, **cpt_policy_seed.active_config()}
REAL_LOAD = cpt_policy.load


def test_seed_inventory_is_complete_and_active():
    assert len(POLICY['historical_frequency']) == 48
    assert sum(POLICY['historical_frequency'].values()) == 1827
    assert cpt_policy.allowed(POLICY, '99204')
    assert cpt_policy.allowed(POLICY, '95907')
    assert POLICY['historical_frequency'].get('95907') is None
    for code in ('99202', '62270', '70553', 'NOSHW', '17999', '64999'):
        assert not cpt_policy.allowed(POLICY, code)
    assert not cpt_policy.allowed(POLICY, 'J0585')
    assert cpt_policy.allowed(POLICY, 'J0585', automatic=False)


def test_unmodified_policy_seed_upgrades_once_without_rewriting_the_old_revision():
    cursor = MagicMock()
    cursor.fetchone.return_value = (1,)
    initialize_insurance(cursor)
    calls = cursor.execute.call_args_list
    seed = next(call for call in calls if 'SELECT %s, 1, \'active\'' in call.args[0])
    retire = next(call for call in calls if 'UPDATE practice_cpt_policies SET status' in call.args[0])
    upgrade = next(call for call in calls if 'VALUES (%s, 2, \'active\'' in call.args[0])
    assert json.loads(seed.args[1][1]) == cpt_policy_seed.original_config()
    assert json.loads(retire.args[1][1]) == cpt_policy_seed.original_config()
    assert json.loads(upgrade.args[1][1]) == cpt_policy_seed.active_config()
    assert '95907' not in cpt_policy_seed.original_config()['families']['ncs']
    assert '95907' in cpt_policy_seed.active_config()['families']['ncs']


def test_policy_load_is_practice_scoped_and_fails_closed_without_active_revision():
    with patch('app.core.patient_store._connection', side_effect=AssertionError('No DB for other clinic')):
        assert REAL_LOAD('another-clinic') is None
    connection = MagicMock()
    connection.__enter__.return_value.execute.return_value.fetchall.return_value = []
    with patch('app.core.patient_store._connection', return_value=connection):
        with pytest.raises(cpt_policy.PolicyUnavailable, match='One active'):
            REAL_LOAD('primary')
    assert connection.__enter__.return_value.execute.call_args.args[1] == (
        network_participation.NMCT_REGISTERED_PRACTICE_ID,)


def test_model_output_cannot_expand_policy_catalog():
    proposal = {'groups': [
        {'label': 'Office or CPT 62270', 'codes': [{'code': '99202'},
            {'code': '99204', 'reason': 'Use 99204 or 62270'}]},
        {'label': 'Question', 'description': 'Ask whether 62270 is planned', 'codes': []},
        {'label': 'Other', 'codes': [{'code': '62270'}]},
    ], 'notes': ['Could use 62270', 'Confirm documented office care']}
    filtered = cpt_policy.filter_groups(proposal, POLICY)
    assert [row['code'] for group in filtered['groups'] for row in group['codes']] == ['99204']
    assert [group['label'] for group in filtered['groups']] == ['Possible clinic service', 'Question']
    assert filtered['notes'] == ['Confirm documented office care']
    assert all(code not in str(filtered) for code in ('62270', '99202'))
    prebooking_view = prebooking.plan('Office consultation', 'new', filtered, POLICY)
    assert all(code not in str(prebooking_view) for code in ('62270', '99202'))


def test_blank_reason_uses_policy_office_baseline_without_extra_procedures():
    result = prebooking.plan('', 'new', {'groups': [], 'notes': []}, POLICY)
    assert [row['code'] for row in result['groups'][0]['codes']] == ['99203', '99204', '99205']
    assert [row['code'] for row in result['groups'][0]['codes'] if row['selected_by_default']] == ['99204']


def test_named_outside_procedure_does_not_prompt_unrelated_clinic_codes():
    suggestions = {'groups': [{'label': 'Other procedures', 'codes': [
        {'code': '20552'}, {'code': '76882'}, {'code': '95911'}]}], 'notes': []}
    result = prebooking.plan('New patient spinal tap consultation 62270', 'new', suggestions, POLICY)
    assert [row['code'] for group in result['groups'] for row in group['codes']] == [
        '99203', '99204', '99205']
    mixed = prebooking.plan('Planned 62270 and 95911 with needle EMG 95886', 'new',
                            suggestions, POLICY)
    codes = {row['code'] for group in mixed['groups'] for row in group['codes']}
    assert '95911' in codes
    assert '95886' in codes
    assert '20552' not in codes and '76882' not in codes and '62270' not in codes


def test_visit_plan_keeps_existing_provisional_ncs_scope_when_policy_allows_it():
    by_code = {'95908': {'code': '95908', 'source': 'CPT planning catalog'}}
    proposal = {'services': [{'code': '95908', 'units': 1}]}
    assert cpt_suggester._valid_visit_plan(
        proposal, by_code, {'reason': 'Both hands numb, EMG planned'}, POLICY) == proposal['services']


def test_visit_plan_rejects_model_code_outside_policy_even_if_available():
    by_code = {'62270': {'code': '62270', 'source': 'eCW scheduled service'}}
    proposal = {'services': [{'code': '62270', 'units': 1}]}
    with pytest.raises(cpt_suggester._InvalidVisitPlan, match='policy'):
        cpt_suggester._valid_visit_plan(proposal, by_code, {'reason': 'Spinal tap'}, POLICY)


def test_scheduled_outside_policy_code_stays_out_of_automatic_visit_plan():
    available = [
        {'id': 'ecw:1', 'code': '62270', 'source': 'eCW scheduled service', 'units': 1},
        {'id': 'planning:99204', 'code': '99204', 'source': 'CPT planning catalog', 'units': 1},
    ]
    with patch.object(cpt_suggester.boto3, 'client', side_effect=RuntimeError('offline')):
        result = cpt_suggester.recommend_visit_plan(
            {'reason': 'Spinal tap consultation', 'visit_type': 'new',
             'service_date': '2026-12-16'}, {}, available, POLICY)
    assert 'ecw:1' not in result['recommended_ids']


def test_integrated_catalog_keeps_scheduled_source_but_filters_suggestion():
    scheduled = {'id': 'ecw:1', 'code': '62270', 'source': 'eCW scheduled service', 'units': 1}
    api = SimpleNamespace(
        _previsit_codes=lambda inputs: [scheduled],
        commercial_store=SimpleNamespace(list_connections=lambda practice: []),
        practice_prices=SimpleNamespace(current=lambda practice, date: None),
        re=re, HTTPException=Exception,
    )
    result = {'suggestions': {'groups': [{'codes': [{'code': '62270'}]}], 'notes': []}}
    _, _, codes, available, _ = build_catalog(api, result, {'practice_id': 'primary'},
        {'reason': 'Scheduled spinal tap', 'service_date': '2026-12-16'}, {}, None, {}, '', None)
    assert codes == []
    assert scheduled in available
    assert result['suggestions']['groups'] == []


def test_preliminary_model_retries_once_with_allowed_codes_after_policy_violation():
    def reply(code):
        return {'output': {'message': {'content': [{'toolUse': {
            'name': 'submit_preliminary_code_suggestions', 'input': {
                'groups': [{'id': 'office', 'label': 'Office', 'codes': [{'code': code}]}],
                'notes': []}}}]}}}
    client = MagicMock()
    corrected = reply('99204')
    corrected['output']['message']['content'][0]['toolUse']['input']['notes'] = ['Do not use 62270', 'Office visit may apply']
    client.converse.side_effect = [reply('62270'), corrected]
    with patch.object(cpt_suggester.boto3, 'client', return_value=client):
        result = cpt_suggester.suggest_preliminary_cpt_codes('New patient office visit', policy=POLICY)
    assert client.converse.call_count == 2
    assert [row['code'] for group in result['groups'] for row in group['codes']] == ['99204']
    assert result['notes'] == ['Office visit may apply']
