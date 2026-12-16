"""Synthetic recommendation and financial-boundary checks; no live payer calls."""
import asyncio
import json
import re
from copy import deepcopy
from unittest.mock import MagicMock, patch

import httpx
import pytest

from app.insurance import cpt_suggester, stedi_financial, visit_estimate


def catalog():
    return [{'id': code, 'code': code, 'source': 'Practice cash schedule', 'units': 1}
            for code in ['95907', '95909', '95885', '95886', '99203', '99204', '99213', 'J0585']]


def model_reply(services):
    return {'output': {'message': {'content': [{'toolUse': {'name': 'submit_visit_plan',
        'input': {'services': services, 'reason': 'Comparable eCW arm examinations.',
                  'assumptions': ['Anticipated study range; editable before the visit.']}}}]}}}


def test_emg_history_and_model_select_editable_study_scenario():
    model = MagicMock()
    model.converse.return_value = model_reply([{'code': '95909', 'units': 1}, {'code': '95886', 'units': 2}])
    history = [{'date': '2026-09-01', 'reason': 'Similar arm symptoms', 'coded_services': ['95909', '95886']}] * 5
    with patch.object(cpt_suggester.boto3, 'client', return_value=model):
        plan = cpt_suggester.recommend_visit_plan({'reason': 'EMG both arms'}, {'recent_completed_appointments': history}, catalog())
        assert plan['method'] == 'llm'
        assert plan['recommended_ids'] == ['95909', '95886']
        assert plan['recommended_units'] == {'95909': 1, '95886': 2}
        assert plan['history_count'] == 5
        assert any('previsit estimate' in text for text in plan['assumptions'])
        model.converse.assert_called_once()


def test_tics_only_visit_keeps_office_service_and_explains_conditional_cbit():
    available = [{'id': code, 'code': code, 'source': 'CPT planning catalog', 'units': 1}
                 for code in ('99203', '90834')]
    model = MagicMock()
    model.converse.return_value = model_reply([{'code': '99203', 'units': 1},
                                               {'code': '90834', 'units': 1}])
    public_guidance = [{'label': 'CDC tic treatment', 'url': 'https://www.cdc.gov/example',
                        'status': 'retrieved', 'excerpt': 'CBIT helps people with impairing tics.'}]
    history = [{'date': '2026-10-01', 'reason': 'Prior tic assessment',
                'coded_services': ['99213'], 'diagnoses': ['F959']}]
    with patch.object(cpt_suggester.boto3, 'client', return_value=model), \
            patch.object(cpt_suggester.tic_web_evidence, 'fetch_tic_guidance', return_value=public_guidance) as web:
        plan = cpt_suggester.recommend_visit_plan(
            {'reason': 'tics', 'visit_type': 'new'},
            {'recent_completed_appointments': history, 'history_status': 'loaded'}, available)
    web.assert_called_once_with()
    request = json.loads(model.converse.call_args.kwargs['messages'][0]['content'][0]['text'])
    assert request['history'] == history
    assert request['history_status'] == 'loaded'
    assert request['public_guidance'] == public_guidance
    assert plan['recommended_ids'] == ['99203']
    assert any('CBIT' in note and 'botulinum' in note and '90834' in note
               for note in plan['assumptions'])
    with patch.object(cpt_suggester.boto3, 'client', return_value=model), \
            patch.object(cpt_suggester.tic_web_evidence, 'fetch_tic_guidance', return_value=public_guidance):
        described = cpt_suggester.recommend_visit_plan(
            {'reason': 'New patient assessment for tics', 'visit_type': 'new'}, {}, available)
    assert described['recommended_ids'] == ['99203']
    scheduled = [{**row, 'source': 'eCW scheduled service'} if row['code'] == '90834' else row
                 for row in available]
    with patch.object(cpt_suggester.boto3, 'client', side_effect=AssertionError('no model needed')):
        planned_therapy = cpt_suggester.recommend_visit_plan(
            {'reason': 'tics', 'visit_type': 'new'}, {}, scheduled)
    assert '90834' in planned_therapy['recommended_ids']


def test_tic_research_can_explain_why_no_separate_service_is_selected():
    model = MagicMock()
    model.converse.return_value = {'output': {'message': {'content': [{'toolUse': {
        'name': 'submit_visit_plan', 'input': {'services': [],
        'reason': 'The available history does not document tic impairment or a current therapy plan.',
        'assumptions': ['Review tic severity and treatment goals before choosing CBIT or another treatment.'],
        'cash_package': ''}}}]}}}
    available = [{'id': '99203', 'code': '99203', 'units': 1,
                  'source': 'conditional office E/M alternative'}]
    with patch.object(cpt_suggester.boto3, 'client', return_value=model), \
            patch.object(cpt_suggester.tic_web_evidence, 'fetch_tic_guidance', return_value=[{
                'label': 'CDC', 'url': 'https://www.cdc.gov/example', 'status': 'retrieved',
                'excerpt': 'Some tics do not need treatment.'}]):
        plan = cpt_suggester.recommend_visit_plan({'reason': 'tics', 'visit_type': 'new'}, {}, available)
    assert plan['recommended_ids'] == []
    assert plan['method'] == 'llm'
    assert 'does not document tic impairment' in plan['recommendation_basis']
    assert any('treatment goals' in note for note in plan['assumptions'])


def test_emg_prior_completed_cpts_are_selected_when_model_unavailable():
    history = [{'date': '2026-09-01', 'reason': 'Similar arm symptoms',
                'coded_services': ['95909', '95886']}]
    with patch.object(cpt_suggester.boto3, 'client', side_effect=RuntimeError('offline')):
        plan = cpt_suggester.recommend_visit_plan(
            {'reason': 'EMG for arm numbness'}, {'recent_completed_appointments': history}, catalog())
    assert plan['method'] == 'history'
    assert plan['recommended_ids'] == ['95909', '95886']


def test_booked_cervical_radiculopathy_emg_has_provisional_plan_when_model_rejects_response():
    history = [{'date': '2026-10-20', 'visit_type': 'new',
                'reason': 'Initial consultation', 'coded_services': ['99204']}]
    with patch.object(cpt_suggester.boto3, 'client', side_effect=ValueError('invalid model plan')):
        plan = cpt_suggester.recommend_visit_plan(
            {'reason': 'EMG Visit; right cervical radiculopathy'},
            {'recent_completed_appointments': history}, catalog())
    assert plan['recommended_ids'] == ['95909', '95886']
    assert plan['recommended_units'] == {'95909': 1, '95886': 1}
    assert all(not code.startswith('992') for code in plan['recommended_ids'])
    assert any('five to six' in note.lower() for note in plan['assumptions'])
    assert any('five or more muscles' in note.lower() for note in plan['assumptions'])
    with patch.object(cpt_suggester.boto3, 'client', side_effect=ValueError('invalid model plan')):
        diagnosis_only = cpt_suggester.recommend_visit_plan(
            {'reason': 'Right cervical radiculopathy'},
            {'recent_completed_appointments': history}, catalog())
    assert diagnosis_only['recommended_ids'] == []


def test_booked_bilateral_hand_emg_uses_the_model_proposal_without_manual_selection():
    available = [
        {'id': code, 'code': code, 'source': 'CPT planning catalog', 'units': 1}
        for code in ('95908', '95886')
    ]
    booked = {'reason': 'Reason: Bilateral hand', 'appointment_type': 'EMG Visit'}
    model = MagicMock()
    model.converse.return_value = model_reply([{'code': '95908', 'units': 1}, {'code': '95886', 'units': 2}])
    with patch.object(cpt_suggester.boto3, 'client', return_value=model):
        plan = cpt_suggester.recommend_visit_plan(booked, {}, available)
    assert visit_estimate.is_emg_visit(booked)
    assert plan['recommended_ids'] == ['95908', '95886']
    assert plan['recommended_units'] == {'95908': 1, '95886': 2}
    assert plan['method'] == 'llm' and plan['version'] == 20
    assert '"appointment_type": "EMG Visit"' in model.converse.call_args.kwargs['messages'][0]['content'][0]['text']
    assert not visit_estimate.is_emg_visit({'reason': 'Bilateral hand'})
    assert not visit_estimate.is_emg_visit({'reason': 'Bilateral hand', 'appointment_type': 'Possible EMG'})


def test_right_hand_emg_has_editable_two_code_cost_scenario_when_model_is_unavailable():
    available = [{'id': code, 'code': code, 'source': 'CPT planning catalog', 'units': 1}
                 for code in ('95908', '95886')]
    with patch.object(cpt_suggester.boto3, 'client', side_effect=RuntimeError('offline')):
        plan = cpt_suggester.recommend_visit_plan({'reason': 'R Hand EMG'}, {}, available)
    assert plan['recommended_ids'] == ['95908', '95886']
    assert plan['recommended_units'] == {'95908': 1, '95886': 1}
    assert plan['method'] == 'appointment'
    assert any('study count' in note for note in plan['assumptions'])


def test_retired_95900_cannot_enter_a_current_emg_plan():
    from app.api.routers.commercial_flow.commercial_previsit_catalog import build_catalog
    from app.insurance import cpt_rules

    api = MagicMock()
    api._previsit_codes.return_value = [{'id': 'scheduled:95900', 'code': '95900',
                                        'source': 'eCW scheduled service', 'units': 1}]
    api.commercial_store.list_connections.return_value = []
    api.practice_prices.current.return_value = None
    api.re = re
    result = {'suggestions': {'groups': [{'codes': [{'code': '95900', 'reason': 'Old NCS code'}]}]}}
    _, _, codes, available, _ = build_catalog(api, result, {'practice_id': 'synthetic'},
        {'service_date': '2026-10-30', 'reason': 'EMG/NCS'}, {}, None, {}, '', None)
    assert '95900' not in {row['code'] for row in codes + available}
    assert cpt_rules.service_selection_issues(['95908', '95886', '95900'])
    model = MagicMock()
    model.converse.return_value = model_reply([
        {'code': '95908', 'units': 1}, {'code': '95886', 'units': 1},
        {'code': '95900', 'units': 1}])
    with patch.object(cpt_suggester.boto3, 'client', return_value=model):
        plan = cpt_suggester.recommend_visit_plan(
            {'reason': 'carpal tunnel and migraines', 'appointment_type': 'EMG Visit'},
            {}, available)
    assert [next(row['code'] for row in available if row['id'] == key)
            for key in plan['recommended_ids']] == ['95908', '95886']


def test_booked_emg_model_failure_stays_visible_and_retryable():
    available = [{'id': code, 'code': code, 'source': 'CPT planning catalog', 'units': 1}
                 for code in ('95908', '95886')]
    with patch.object(cpt_suggester.boto3, 'client', side_effect=RuntimeError('offline')):
        plan = cpt_suggester.recommend_visit_plan(
            {'reason': 'Bilateral hand', 'appointment_type': 'EMG Visit'}, {}, available)
    assert plan['recommended_ids'] == []
    assert plan['method'] == 'unavailable'


def test_booked_emg_retries_an_incompatible_model_bundle():
    available = [{'id': code, 'code': code, 'source': 'CPT planning catalog', 'units': 1}
                 for code in ('95908', '95861', '95886')]
    model = MagicMock()
    model.converse.side_effect = [
        model_reply([{'code': '95908', 'units': 1}, {'code': '95861', 'units': 1}]),
        model_reply([{'code': '95908', 'units': 1}, {'code': '95886', 'units': 2}]),
    ]
    with patch.object(cpt_suggester.boto3, 'client', return_value=model):
        plan = cpt_suggester.recommend_visit_plan(
            {'reason': 'Bilateral hand', 'appointment_type': 'EMG Visit'}, {}, available)
    assert plan['recommended_ids'] == ['95908', '95886']
    assert model.converse.call_count == 2
    assert 'standalone EMG codes' in model.converse.call_args.kwargs['messages'][0]['content'][0]['text']


def test_bilateral_complete_emg_model_units_match_both_extremities():
    available = [{'id': code, 'code': code, 'source': 'CPT planning catalog', 'units': 1}
                 for code in ('95908', '95886')]
    model = MagicMock()
    model.converse.side_effect = [
        model_reply([{'code': '95908', 'units': 1}, {'code': '95886', 'units': 1}]),
        model_reply([{'code': '95908', 'units': 1}, {'code': '95886', 'units': 2}]),
    ]
    with patch.object(cpt_suggester.boto3, 'client', return_value=model):
        plan = cpt_suggester.recommend_visit_plan(
            {'reason': 'Bilateral hand', 'appointment_type': 'EMG Visit'}, {}, available)
    assert plan['recommended_units']['95886'] == 2
    feedback = json.loads(model.converse.call_args.kwargs['messages'][0]['content'][0]['text'])
    assert '95886 × 2' in feedback['previous_proposal_issue']


def test_separate_emg_followup_adds_only_provisional_established_level_when_planned():
    history = [{'date': '2026-10-20', 'visit_type': 'new',
                'reason': 'Initial consultation', 'coded_services': ['99204']}]
    with patch.object(cpt_suggester.boto3, 'client', side_effect=ValueError('invalid model plan')):
        plan = cpt_suggester.recommend_visit_plan(
            {'reason': 'EMG visit; right cervical radiculopathy',
             'separate_em_planned': True},
            {'recent_completed_appointments': history}, catalog())
    assert plan['recommended_ids'] == ['95909', '95886', '99213']
    assert plan['recommended_units'] == {'95909': 1, '95886': 1, '99213': 1}
    assert any('modifier 25' in note for note in plan['assumptions'])
    with patch.object(cpt_suggester.boto3, 'client', side_effect=ValueError('invalid model plan')):
        unknown_status = cpt_suggester.recommend_visit_plan(
            {'reason': 'EMG visit; right cervical radiculopathy',
             'separate_em_planned': True}, {}, catalog())
    assert unknown_status['recommended_ids'] == ['95909', '95886', '99213']


def test_emg_with_scheduled_office_still_suggests_testing_and_keeps_office():
    available = catalog()
    office = next(row for row in available if row['code'] == '99213')
    office['source'] = 'eCW scheduled service'
    model = MagicMock()
    model.converse.return_value = model_reply([{'code': '95909', 'units': 1},
                                                {'code': '99203', 'units': 1}])
    with patch.object(cpt_suggester.boto3, 'client', return_value=model):
        plan = cpt_suggester.recommend_visit_plan({'reason': 'EMG both arms'}, {}, available)
    assert plan['recommended_ids'] == ['95909', '99213']
    model.converse.assert_called_once()


def test_explicit_scheduled_care_wins_and_wrong_patient_status_cannot_be_inferred():
    available = catalog()
    available[1]['source'] = 'eCW scheduled service'
    with patch.object(cpt_suggester.boto3, 'client') as model:
        result = cpt_suggester.recommend_visit_plan({'reason': 'EMG'}, {}, available)
        assert result['recommended_ids'] == ['95909']
        model.assert_not_called()
    available[1] = {**available[1], 'id': 'documented-95908', 'code': '95908'}
    with patch.object(cpt_suggester.boto3, 'client') as model:
        result = cpt_suggester.recommend_visit_plan({'reason': 'EMG'}, {}, available)
        assert result['recommended_ids'] == ['documented-95908']
        model.assert_not_called()
    unknown_muscle = [*available, {'id': 'muscle-unknown', 'code': '95886',
        'source': 'eCW scheduled service', 'units': None}]
    with patch.object(cpt_suggester.boto3, 'client') as model:
        result = cpt_suggester.recommend_visit_plan({'reason': 'EMG'}, {}, unknown_muscle)
        assert result['recommended_ids'] == ['documented-95908']
        model.assert_not_called()
    model = MagicMock()
    model.converse.return_value = model_reply([{'code': '99203', 'units': 1}])
    with patch.object(cpt_suggester.boto3, 'client', return_value=model):
        result = cpt_suggester.recommend_visit_plan({'reason': 'Follow up', 'visit_type': 'established'}, {}, catalog())
        assert result['recommended_ids'] == []
        assert result['method'] == 'ecw'


def test_new_patient_office_visit_uses_provisional_model_level():
    available = [{'id': code, 'code': code, 'source': 'conditional office E/M alternative', 'units': 1}
                 for code in ('99202', '99203', '99204', '99205')]
    model = MagicMock()
    model.converse.return_value = model_reply([{'code': '99204', 'units': 1}])
    with patch.object(cpt_suggester.boto3, 'client', return_value=model):
        plan = cpt_suggester.recommend_visit_plan(
            {'reason': 'New patient consultation for recurring symptoms', 'visit_type': 'new'}, {}, available)
    assert plan['method'] == 'llm'
    assert plan['recommended_ids'] == ['99204']
    assert any('provisional' in note for note in plan['assumptions'])
    model.converse.assert_called_once()


def test_new_patient_office_visit_keeps_planning_code_when_model_is_unavailable():
    available = [{'id': code, 'code': code, 'source': 'conditional office E/M alternative', 'units': 1}
                 for code in ('99202', '99203', '99204', '99205')]
    with patch.object(cpt_suggester.boto3, 'client', side_effect=RuntimeError('offline')):
        plan = cpt_suggester.recommend_visit_plan(
            {'reason': 'Movement disorder; New Patient evaluation', 'visit_type': 'new'}, {}, available)
    assert plan['recommended_ids'] == ['99203']
    assert plan['method'] == 'appointment'
    assert 'starting estimate' in plan['assumptions'][0]


def test_established_office_visit_defaults_to_provisional_followup_when_model_is_unavailable():
    available = [{'id': code, 'code': code, 'source': 'conditional office E/M alternative', 'units': 1}
                 for code in ('99212', '99213', '99214', '99215')]
    with patch.object(cpt_suggester.boto3, 'client', side_effect=RuntimeError('offline')) as model:
        plan = cpt_suggester.recommend_visit_plan(
            {'reason': 'Follow up consultation', 'visit_type': 'established'}, {}, available)
    model.assert_called_once()
    assert plan['recommended_ids'] == ['99213']
    assert plan['method'] == 'appointment'
    assert 'starting estimate' in plan['assumptions'][0]


def test_uncoded_televisit_followup_with_same_clinic_office_history_starts_with_99213():
    available = [{'id': code, 'code': code, 'source': 'conditional office E/M alternative', 'units': 1}
                 for code in ('99212', '99213', '99214', '99215')]
    visit = {'reason': 'Visit type: Televisit; Reason: follow-up', 'appointment_reason': 'follow-up',
             'appointment_type': 'Televisit', 'visit_type': None}
    with patch.object(cpt_suggester.boto3, 'client', side_effect=RuntimeError('offline')):
        planned = cpt_suggester.recommend_visit_plan(visit, {'recent_completed_appointments': [
            {'date': '2026-09-01', 'coded_services': ['99213']}]}, available)
        unknown = cpt_suggester.recommend_visit_plan(visit, {}, available)
    assert planned['recommended_ids'] == ['99213']
    assert planned['recommended_units']['99213'] == 1
    assert unknown['recommended_ids'] == []


def test_established_tia_with_planned_cta_uses_provisional_moderate_office_scenario():
    available = [{'id': code, 'code': code,
                  'source': 'conditional office E/M alternative' if code.startswith('992') else 'CPT planning catalog',
                  'units': 1} for code in ('99213', '99214', '99215', '70496', '70498')]
    model = MagicMock()
    model.converse.return_value = model_reply([
        {'code': '99213', 'units': 1}, {'code': '70496', 'units': 1}, {'code': '70498', 'units': 1}])
    with patch.object(cpt_suggester.boto3, 'client', return_value=model):
        plan = cpt_suggester.recommend_visit_plan(
            {'reason': 'Transient cerebral ischemia', 'visit_type': 'established'}, {}, available)
    assert plan['recommended_ids'] == ['99214', '70496', '70498']
    assert plan['method'] == 'appointment'
    assert any('Moderate MDM is assumed' in note for note in plan['assumptions'])


def test_dbs_followup_keeps_device_services_conditional():
    from app.insurance import cpt_rules
    from app.api.routers.commercial_flow.commercial_previsit_catalog import build_catalog
    available = [{'id': code, 'code': code, 'source': 'CPT planning catalog', 'units': 1}
                 for code in ('99213', '95970', '95983', '95984')]
    available[0]['source'] = 'conditional office E/M alternative'
    assert cpt_rules.service_definition('95983')['family'] == 'dbs_programming'
    assert cpt_rules.service_definition('95983')['service_type'] == '98'
    assert not cpt_rules.benefit_category_compatible('95983', '98')
    assert cpt_rules.benefit_category_compatible('95983', '95983', procedure_specific=True)
    api = MagicMock()
    api._previsit_codes.return_value = [available[0]]
    api.commercial_store.list_connections.return_value = []
    api.practice_prices.current.return_value = None
    api.re = re
    _, _, _, choices, _ = build_catalog(api, {}, {'practice_id': 'synthetic'},
                                       {'reason': 'DBS Follow Up', 'service_date': '2026-10-29'},
                                       {}, None, {}, '', None)
    assert {'95970', '95983', '95984'} <= {row['code'] for row in choices}
    assert cpt_rules.service_selection_issues(['95984'])
    assert cpt_rules.service_selection_issues(['95970', '95983'])
    with patch.object(cpt_suggester.boto3, 'client', side_effect=RuntimeError('offline')):
        plan = cpt_suggester.recommend_visit_plan(
            {'reason': 'DBS Follow Up', 'visit_type': 'established'}, {}, available)
    assert plan['recommended_ids'] == ['99213']
    assert any('95970' in note and '95983' in note for note in plan['assumptions'])
    model = MagicMock()
    model.converse.return_value = model_reply([{'code': '95983', 'units': 1}])
    with patch.object(cpt_suggester.boto3, 'client', return_value=model):
        plan = cpt_suggester.recommend_visit_plan(
            {'reason': 'DBS Follow Up', 'visit_type': 'established'}, {}, available)
    assert plan['recommended_ids'] == ['99213']
    model.converse.return_value = model_reply([{'code': '99213', 'units': 1},
                                                {'code': '95983', 'units': 1}])
    with patch.object(cpt_suggester.boto3, 'client', return_value=model):
        plan = cpt_suggester.recommend_visit_plan(
            {'reason': 'DBS programming and separate evaluation planned', 'visit_type': 'established'},
            {}, available)
    assert plan['recommended_ids'] == ['99213', '95983']


def test_dbs_initial_programming_rejects_peripheral_device_code():
    with pytest.raises(cpt_suggester._InvalidVisitPlan, match='95971'):
        cpt_suggester._valid_visit_plan(
            {'services': [{'code': '95971', 'units': 1}]},
            {'95971': {'code': '95971'}},
            {'reason': '1st programming', 'appointment_type': 'DBS initial programming'},
        )
    assert cpt_suggester._valid_visit_plan(
        {'services': [{'code': '95971', 'units': 1}]},
        {'95971': {'code': '95971'}},
        {'reason': 'peripheral nerve stimulator programming'},
    )[0]['code'] == '95971'
    available = [{'id': code, 'code': code, 'source': 'CPT planning catalog', 'units': 1}
                 for code in ('95971', '95983')]
    model = MagicMock()
    model.converse.return_value = model_reply([{'code': '95971', 'units': 1}])
    with patch.object(cpt_suggester.boto3, 'client', return_value=model):
        plan = cpt_suggester.recommend_visit_plan(
            {'reason': '1st programming', 'appointment_type': 'DBS initial programming'}, {}, available)
    assert '95971' not in plan['recommended_ids']


def test_generic_televisit_uses_prior_same_clinic_office_visit_for_provisional_plan():
    available = [{'id': 'planning:99213', 'code': '99213', 'source': 'CPT planning catalog', 'units': 1}]
    history = [{'date': '2026-10-01', 'reason': 'New patient office consultation',
                'coded_services': ['99204']}]
    model = MagicMock()
    model.converse.return_value = model_reply([])
    with patch.object(cpt_suggester.boto3, 'client', return_value=model):
        plan = cpt_suggester.recommend_visit_plan(
            {'reason': 'Visit type: Televisit', 'visit_type': None},
            {'recent_completed_appointments': history}, available)
    assert plan['recommended_ids'] == ['planning:99213']
    assert plan['method'] == 'history'
    assert any('confirm' in note.lower() for note in plan['assumptions'])


def test_generic_televisit_without_status_or_office_history_remains_unselected():
    available = [{'id': 'planning:99213', 'code': '99213', 'source': 'CPT planning catalog', 'units': 1}]
    model = MagicMock()
    model.converse.return_value = model_reply([])
    with patch.object(cpt_suggester.boto3, 'client', return_value=model):
        plan = cpt_suggester.recommend_visit_plan(
            {'reason': 'Televisit', 'visit_type': None}, {}, available)
    assert plan['recommended_ids'] == []


def test_televisit_at_clinic_mapped_office_pos_needs_patient_location():
    assert visit_estimate.telehealth_pos_unresolved({
        'reason': 'Televisit', 'place_of_service': '11'})
    assert not visit_estimate.telehealth_pos_unresolved({
        'reason': 'Televisit', 'place_of_service': '10', 'telehealth_modality': 'audio_video'})
    assert visit_estimate.telehealth_pos_unresolved({
        'reason': 'Televisit', 'place_of_service': '10'})


def test_established_office_visit_uses_supported_level_and_rejects_new_patient_level():
    available = [{'id': code, 'code': code, 'source': 'conditional office E/M alternative', 'units': 1}
                 for code in ('99212', '99213', '99214', '99215')]
    model = MagicMock()
    model.converse.return_value = model_reply([{'code': '99214', 'units': 1}])
    with patch.object(cpt_suggester.boto3, 'client', return_value=model):
        plan = cpt_suggester.recommend_visit_plan(
            {'reason': 'Follow up consultation', 'visit_type': 'established'}, {}, available)
    assert plan['recommended_ids'] == ['99214']
    assert plan['method'] == 'llm'
    model.converse.return_value = model_reply([{'code': '99203', 'units': 1}])
    with patch.object(cpt_suggester.boto3, 'client', return_value=model):
        plan = cpt_suggester.recommend_visit_plan(
            {'reason': 'Follow up consultation', 'visit_type': 'established'}, {}, available)
    assert plan['recommended_ids'] == ['99213']
    assert plan['method'] == 'appointment'


def test_new_patient_reason_service_can_join_provisional_office_visit():
    available = [{'id': code, 'code': code, 'source': 'conditional office E/M alternative', 'units': 1}
                 for code in ('99202', '99203', '99204', '99205')]
    available.append({'id': 'suggested:93000', 'code': '93000',
                      'source': 'Clinician-confirmed candidate', 'units': 1})
    model = MagicMock()
    model.converse.return_value = model_reply([{'code': '99204', 'units': 1}, {'code': '93000', 'units': 1}])
    with patch.object(cpt_suggester.boto3, 'client', return_value=model):
        plan = cpt_suggester.recommend_visit_plan(
            {'reason': 'New patient consultation; ECG planned', 'visit_type': 'new'}, {}, available)
    assert plan['method'] == 'llm'
    assert plan['recommended_ids'] == ['99204', 'suggested:93000']


IDENTITY = {'billing_npi': '1234567890', 'tin': '123456789', 'member_id': 'M123',
            'patient_first': 'Alex', 'patient_last': 'Morgan', 'claim_identifiers': ['patient-account-1']}
TX = '7647d644-9348-4596-a3b4-6830b8b48cc8'


def era():
    return {'meta': {'applicationMode': 'production'}, 'transactions': [{
        'payee': {'npi': '1234567890', 'federalTaxPayersIdentificationNumber': '123456789'},
        'payer': {'name': 'Example payer'}, 'detailInfo': [{'paymentInfo': [{
            'patientName': {'firstName': 'Alex', 'lastName': 'Morgan', 'memberId': 'M123'},
            'claimPaymentInfo': {'payerClaimControlNumber': 'claim-1', 'patientControlNumber': 'patient-account-1', 'claimStatusCode': '1'},
            'serviceLines': [{'serviceDate': '20260901',
                'servicePaymentInformation': {'adjudicatedProcedureCode': '95909', 'lineItemProviderPaymentAmount': '80.00'},
                'serviceSupplementalAmounts': {'allowedActual': '100.00'},
                'serviceAdjustments': [{'claimAdjustmentGroupCode': 'PR', 'adjustmentAmount1': '20.00'}]}]}]}]}]}


def test_era_requires_practice_and_patient_match_and_preserves_missing_values():
    rows = stedi_financial.patient_lines(era(), IDENTITY, TX, '2026-09-02')
    assert len(rows) == 1
    assert rows[0]['allowed_cents'] == 10000
    assert rows[0]['insurer_paid_cents'] == 8000
    assert rows[0]['patient_responsibility_cents'] == 2000
    assert 'patient_first' not in str(rows) and 'bank' not in str(rows)
    for field in IDENTITY:
        assert stedi_financial.patient_lines(era(), {**IDENTITY, field: 'other'}, TX, '') == []
        assert stedi_financial.patient_lines(era(), {**IDENTITY, field: ''}, TX, '') == []
    test = era(); test['meta']['applicationMode'] = 'test'
    assert stedi_financial.patient_lines(test, IDENTITY, TX, '') == []
    missing = era()['transactions'][0]['detailInfo'][0]['paymentInfo'][0]['serviceLines'][0]
    del missing['serviceSupplementalAmounts']; del missing['serviceAdjustments']
    payload = era(); payload['transactions'][0]['detailInfo'][0]['paymentInfo'][0]['serviceLines'] = [missing]
    row = stedi_financial.patient_lines(payload, IDENTITY, TX, '')[0]
    assert row['allowed_cents'] is None and row['patient_responsibility_cents'] is None


def test_live_client_pages_and_never_posts_or_exposes_another_practice():
    calls = []
    def handler(request):
        calls.append(request)
        assert request.method == 'GET'
        assert request.headers['Authorization'] == 'practice-key'
        if request.url.path.endswith('/transactions'):
            assert request.url.params['transactionSetId'] == '835'
            if request.url.params.get('pageToken'):
                return httpx.Response(200, json={'items': []})
            return httpx.Response(200, json={'items': [{'transactionId': TX, 'mode': 'production', 'processedAt': '2026-09-02'}], 'nextPageToken': 'page2'})
        return httpx.Response(200, json=era())
    with patch.dict('os.environ', {'STEDI_PRACTICE_API_KEYS': '{"practice-a":"practice-key"}', 'STEDI_API_KEY': 'platform-key'}):
        result = asyncio.run(stedi_financial.fetch_patient_financials('practice-a', IDENTITY, transport=httpx.MockTransport(handler)))
        assert result['status'] == 'available' and len(result['lines']) == 1
        assert len(calls) == 3
        assert stedi_financial.credentials('practice-b') == ''
        calls.clear()
        result = asyncio.run(stedi_financial.fetch_patient_financials('practice-b', IDENTITY, transport=httpx.MockTransport(handler)))
        assert result['status'] == 'not_connected' and not calls


def test_production_key_alias_is_used_only_without_a_practice_or_standard_key():
    with patch.dict('os.environ', {'STEDI_PROD_API_KEY': 'production-key'}, clear=True):
        assert stedi_financial.credentials('practice-a') == 'production-key'
        with patch.dict('os.environ', {'STEDI_API_KEY': 'standard-key'}):
            assert stedi_financial.credentials('practice-a') == 'standard-key'
        with patch.dict('os.environ', {'STEDI_PRACTICE_API_KEYS': '{"practice-b":"practice-key"}'}):
            assert stedi_financial.credentials('practice-b') == 'practice-key'
            assert stedi_financial.credentials('practice-a') == ''


def test_financial_failures_are_not_reported_as_zero_patient_responsibility():
    with patch.dict('os.environ', {'STEDI_PRACTICE_API_KEYS': '', 'STEDI_API_KEY': 'platform-key'}):
        result = asyncio.run(stedi_financial.fetch_patient_financials('practice', IDENTITY,
            transport=httpx.MockTransport(lambda _: httpx.Response(403))))
        assert result['status'] == 'connection_error'
        assert result['lines'] == [] and result['partial']
