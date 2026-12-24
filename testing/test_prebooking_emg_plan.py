"""Synthetic pre-booking electrodiagnostic planning and collection boundaries."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from app.insurance import (cpt_policy_seed, prebooking, prebooking_bootstrap,
                           prebooking_cash, prebooking_emg_plan, prebooking_resolution)


POLICY = {'practice_id': 'synthetic', 'version': 2, **cpt_policy_seed.active_config()}


def plan(reason: str, model: dict | None = None) -> dict:
    with patch('app.insurance.cpt_policy.load', return_value=POLICY), patch.object(
            prebooking_emg_plan, '_model_scope', return_value=model or {}), patch.object(
            prebooking_emg_plan, '_missing_reason_question',
            return_value='What service is planned for this visit?'):
        return prebooking_bootstrap.plan(reason, 'new', 'synthetic')


def selected(result: dict) -> list[dict]:
    return [{'code': row['code'], 'units': row['default_units']}
            for group in result['groups'] for row in group['codes'] if row['selected_by_default']]


def test_blank_reason_asks_for_service_before_a_payer_check():
    result = plan('')
    assert result['planning']['kind'] == 'unknown'
    assert selected(result) == []
    assert result['planning']['question']


def test_blank_reason_rejects_a_model_question_about_insurance():
    reply = {'output': {'message': {'content': [
        {'toolUse': {'name': 'ask_front_desk', 'input': {'question': 'What is your insurance copay?'}}}]}}}
    with patch('app.insurance.cpt_policy.load', return_value=POLICY), patch.object(
            prebooking_emg_plan.boto3, 'client') as client:
        client.return_value.converse.return_value = reply
        result = prebooking_bootstrap.plan('', 'new', 'synthetic')
    assert result['planning']['question'] == 'What visit or testing is planned? A short description is enough.'


def test_bare_emg_automatically_selects_a_labeled_provisional_bundle():
    result = plan('emg', {'ncs_code': '95913', 'needle_code': '95887',
                          'needle_units': 1, 'separate_office': False,
                          'question': 'Do you know the expected nerve-study count?'})
    assert selected(result) == [{'code': '95907', 'units': 1}, {'code': '95886', 'units': 1}]
    assert result['planning']['source'] == 'bedrock_provisional'
    assert result['planning']['policy_version'] == 2
    assert not result['planning']['question']
    assert prebooking.validate_services(selected(result), 'new', 'emg')
    with pytest.raises(ValueError, match='missing its nerve-conduction level'):
        prebooking.validate_services([{'code': '99204', 'units': 1}], 'new', 'emg')


def test_limited_needle_scope_from_reason_selects_95885_provisionally():
    result = plan('Limited needle EMG planned for hand numbness')
    assert selected(result) == [{'code': '95907', 'units': 1}, {'code': '95885', 'units': 1}]
    assert result['planning']['source'] in {'bedrock_provisional', 'clinic_scenario'}


def test_front_desk_study_count_replans_before_rechecking():
    result = plan('EMG planned\nFront desk confirmed 5 NCS studies are planned.')
    assert selected(result) == [{'code': '95909', 'units': 1}, {'code': '95886', 'units': 1}]


def test_complete_scope_in_reason_needs_no_bedrock_question():
    reason = '5 NCS studies with complete needle EMG of the right arm'
    with patch('app.insurance.cpt_policy.load', return_value=POLICY), patch.object(
            prebooking_emg_plan, '_model_scope') as model:
        result = prebooking_bootstrap.plan(reason, 'new', 'synthetic')
    assert selected(result) == [{'code': '95909', 'units': 1}, {'code': '95886', 'units': 1}]
    assert result['planning']['question'] == ''
    assert not prebooking.provisional_scope(reason, result['planning']['source'])
    model.assert_not_called()


def test_bedrock_cannot_create_scope_from_an_unsupported_quote():
    result = plan("2 EMG planned", {"needle_extent": "limited", "quote": "limited needle EMG"})
    assert selected(result) == [{"code":"95907","units":1}, {"code":"95886","units":1}]
    assert result["planning"]["ncs_study_count"] is None
    assert not result["planning"]["question"]
    assert len(result["planning"]["assumptions"]) == 2


def test_bedrock_uses_grounded_needle_extent_without_inventing_a_count():
    result = plan("Focused needle EMG planned", {"needle_extent":"limited", "quote":"Focused needle EMG"})
    assert selected(result) == [{"code":"95907","units":1}, {"code":"95885","units":1}]
    assert result["planning"]["ncs_study_count"] is None
    assert not result["planning"]["question"]


def test_missing_catalog_code_or_conflicting_needle_scope_cannot_make_partial_bundle():
    old_policy = {'practice_id': 'synthetic', 'version': 1, **cpt_policy_seed.original_config()}
    with patch.object(prebooking_emg_plan, '_model_scope', return_value={}):
        missing_base = prebooking_emg_plan.propose('EMG', old_policy)
    assert missing_base['codes'] == []
    assert '95907' in missing_base['question']
    conflicting = plan('EMG planned; CPT 95907, 95885 and 95886')
    assert selected(conflicting) == []
    assert conflicting['planning']['question']


def test_exact_95907_and_limited_needle_scope_survive_the_policy_filter():
    result = plan('EMG planned; CPT 95907 and 95885')
    assert selected(result) == [{'code': '95907', 'units': 1}, {'code': '95885', 'units': 1}]
    assert result['planning']['source'] == 'explicit_reason'
    assert prebooking.validate_services(selected(result), 'new', 'EMG planned; CPT 95907 and 95885')


def test_possible_or_past_emg_does_not_add_testing():
    for reason in ('Discuss possible EMG after consultation', 'Review prior EMG results'):
        result = plan(reason)
        assert all(item['code'] not in {'95908', '95886'} for item in selected(result))


def test_provisional_scope_never_turns_into_a_collectible_deposit():
    result = {'patient_given_name': 'Example', 'patient_family_name': 'Person',
              'coverage': {'status': 'active_today'}, 'planning_provisional': True,
              'collection': {'amount_cents': 2500, 'basis': 'anticipated_services', 'reason': 'Calculated'},
              'estimate_status': 'priced', 'patient_max_cents': 2500,
              'benefits': {}, 'lines': [], 'issues': []}
    finalized = prebooking_cash.finalize(result, 'synthetic', {'displayName': 'Example Payer'},
                                         '2026-12-16', selected(plan('emg')))
    assert finalized['collection']['amount_cents'] == 0
    assert finalized['collection']['basis'] == 'provisional_service_plan'
    assert not finalized.get('planning_question') and not finalized.get('patient_question')
    assert finalized['estimate_status'] == 'conditional'
    assert finalized['payer_call'] is None


def test_provisional_result_still_identifies_missing_rate_and_share_evidence():
    steps = prebooking_resolution.steps({
        'planning_provisional': True, 'collection': {'amount_cents': None},
        'coverage': {'status': 'active_today'}, 'network_status': 'in_network',
        'plan_name': 'Example PPO', 'lines': [
            {'code': '95907', 'service_type': '73', 'allowed_cents': None, 'patient_cents': None}],
    })
    assert any('provisional' in step['why'] for step in steps)
    assert any('Allowed amount for CPT 95907' in step['value_to_check'] for step in steps)
    assert any('diagnostic STC 73' in step['action'] for step in steps)


def test_explicit_two_ncs_studies_produce_exact_count_and_ready_plan():
    reason = '2 NCS studies are planned'
    with patch('app.insurance.cpt_policy.load', return_value=POLICY), patch.object(
            prebooking_emg_plan, '_model_scope') as question:
        result = prebooking_bootstrap.plan(reason, 'new', 'synthetic')
    assert selected(result) == [{'code': '95907', 'units': 1}]
    assert result['planning']['ncs_study_count'] == 2
    assert result['planning']['source'] == 'explicit_reason'
    assert not result['planning']['question']
    assert 'provisional' not in result['message'].casefold()
    assert 'provisional' not in result['groups'][0]['description'].casefold()
    assert not prebooking.provisional_scope(reason, result['planning']['source'], selected(result))
    question.assert_not_called()


@pytest.mark.parametrize('count,code', [(1,'95907'),(2,'95907'),(3,'95908'),(4,'95908'),(5,'95909'),(6,'95909'),(7,'95910'),(8,'95910'),(9,'95911'),(10,'95911'),(11,'95912'),(12,'95912'),(13,'95913'),(20,'95913')])
def test_ncs_count_maps_to_one_unit(count, code):
    result = plan(f'{count} NCS studies are planned')
    assert selected(result) == [{'code': code, 'units': 1}]
    assert result['planning']['ncs_study_count'] == count


def test_ncs_model_extracts_count_but_not_cpt_or_needle_units():
    reason = 'NCS planned. Total of four studies on two extremities.'
    with patch('app.insurance.cpt_policy.load', return_value=POLICY), patch.object(
            prebooking_emg_plan.boto3, 'client') as client:
        client.return_value.converse.return_value = {'output': {'message': {'content': [{'toolUse': {
            'name': 'extract_planned_ncs_count', 'input': {'count': 4, 'quote': 'Total of four studies'}}}]}}}
        result = prebooking_bootstrap.plan(reason, 'new', 'synthetic')
    assert selected(result) == [{'code': '95908', 'units': 1}]
    assert result['planning']['source'] == 'bedrock_extracted'
    assert result['planning']['ncs_study_count'] == 4
    assert not result['planning']['question']


@pytest.mark.parametrize('reason,count,quote', [
    ('NCS planned for two extremities',2,'NCS planned for two extremities'),
    ('NCS planned, three billing units',3,'NCS planned, three billing units'),
    ('NCS planned with two needle EMG studies',2,'NCS planned with two needle EMG studies'),
    ('NCS count 1-2 studies',2,'NCS count 1-2 studies'),
    ('NCS planned',3,'3 NCS studies'),
])
def test_model_cannot_infer_study_count_from_other_quantities(reason, count, quote):
    with patch.object(prebooking_emg_plan.boto3, 'client') as client:
        client.return_value.converse.return_value = {'output': {'message': {'content': [{'toolUse': {
            'name': 'extract_planned_ncs_count', 'input': {'count': count, 'quote': quote}}}]}}}
        assert prebooking_emg_plan._model_ncs_count(reason) is None


def test_corrected_slider_count_is_mapped_again_in_python():
    import asyncio
    details = {'reason':'2 NCS studies are planned\nFront desk confirmed 6 NCS studies are planned.',
               'visit_type':'new', 'selected_services':[{'code':'95907','units':1}],
               'planning_source':'front_desk_correction'}
    with patch('app.insurance.cpt_policy.load', return_value=POLICY):
        _, _, lines, provisional = asyncio.run(prebooking_bootstrap._initial_visit(
            details, 'synthetic', 'front_desk_correction', prebooking_bootstrap.plan, lambda:'2026-12-22'))
    assert [(line['code'],line['units']) for line in lines] == [('95909',1)]
    assert not provisional

@pytest.mark.parametrize("order_codes,matched", [(["95909", "95885"], True), ([], False), (["95909"], False)])
def test_payer_bound_order_search_after_identity(monkeypatch, order_codes, matched):
    from app.insurance import prebooking_ecw
    details = {"given_name": "Test", "family_name": "Patient", "birth_date": "1980-01-01",
               "member_id": "EXAMPLE", "reason": "2 EMG planned", "visit_type": "new"}
    selected_lines = prebooking.validate_services(selected(plan(details["reason"])), "new", details["reason"])
    orders = [{"status": "active", "intent": "order", "subject": {"reference": "Patient/chart"},
               "occurrenceDateTime": "2026-12-24", "code": {"coding": [{"code": code}]}} for code in order_codes]
    monkeypatch.setattr(prebooking_ecw.ecw_backend, "configured", lambda: True)
    monkeypatch.setattr(prebooking_ecw.ecw_backend, "settings", lambda: ("example", "https://example.invalid"))
    monkeypatch.setattr(prebooking_ecw.ecw_backend, "_access_token", AsyncMock(return_value="test"))
    monkeypatch.setattr(prebooking_ecw, "_linked_patient", lambda *_: None)
    monkeypatch.setattr(prebooking_ecw, "_exact_demographic_patient", AsyncMock(return_value={"id":"chart"}))
    search = AsyncMock(return_value=(orders, None, None))
    monkeypatch.setattr(prebooking_ecw.ecw_backend, "_optional_search", search)
    lines, provisional = asyncio.run(prebooking_bootstrap.recover_order_scope(
        "synthetic", details, "2026-12-24", selected_lines, True, None, False, verified_identity=True))
    assert search.await_count == 1 and search.await_args.args[3:] == ("ServiceRequest", {"patient":"chart"})
    assert provisional is not matched
    assert {row["code"] for row in lines} == (set(order_codes) if matched else {"95907", "95886"})
