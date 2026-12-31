import asyncio
import json
import unittest
from contextlib import ExitStack
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import httpx
from fastapi import HTTPException

from app.api.routers.commercial_estimator import PrevisitInput, VisitReviewInput, _compare_card_hints, _previsit_benefits, _previsit_result, previsit_estimate, update_visit_review
from app.api.routers.commercial_flow.commercial_previsit_pricing import _previsit_service_types, _payer_previsit_service_types, _reviewed_service_types
from app.api.routers.commercial_flow.commercial_previsit_submit import same_member_and_medical_plan
from app.api.routers.commercial_flow.commercial_previsit_reuse import retain_saved_group_binding, reuse_previsit_case, support_saved_card_conflict, telehealth_setting
from app.api.routers.commercial_flow.commercial_recovery_cards import card_candidate_for_recovery
from app.insurance import network_participation
from app.jobs import ecw_next_day


class PrevisitFlowTest(unittest.IsolatedAsyncioTestCase):
    async def test_earlier_benefit_refresh_only_once_on_local_visit_day(self):
        from app.api.routers import commercial_estimator as api

        day = '2026-11-30'
        checked = {'request_state': 'complete', 'checked_at': '2026-11-30T02:00:00+00:00',
                   'benefits': {'active': True, 'service_date_matches': False,
                                'returned_service_dates': {'start': '2026-11-29'}}}

        async def reuse(saved):
            return await reuse_previsit_case(api, case={'id': 'test', 'previsit': saved,
                'previsit_context': {'result': {'service_date': day}}}, result={'issues': []},
                inputs={'service_date': day}, source={}, session={'practice_id': 'test'},
                coverage={}, provider={}, background_tasks=None, requested_stc=['98'],
                payer_id='test', refresh_benefits=False)

        with patch.dict(api.os.environ, {'COMMERCIAL_PRACTICE_TIMEZONE': 'America/New_York'}), \
             patch.object(api, 'datetime', wraps=datetime) as clock, \
             patch.object(api, '_finish_previsit'), patch.object(api, '_save', side_effect=lambda case, *_: case), \
             patch.object(api, '_previsit_result', return_value={'reused': True}), \
             patch.object(api.visit_estimate, 'reconcile_eligibility', return_value={'requires_review': False}):
            clock.now.side_effect = lambda zone: datetime(2026, 11, 30, 3, tzinfo=timezone.utc).astimezone(zone)
            self.assertEqual(await reuse(checked), {'reused': True})
            clock.now.side_effect = lambda zone: datetime(2026, 11, 30, 14, tzinfo=timezone.utc).astimezone(zone)
            self.assertIsNone(await reuse(checked))
            repeated = {**checked, 'checked_at': '2026-11-30T13:00:00+00:00'}
            self.assertEqual(await reuse(repeated), {'reused': True})
            for state in ('pending', 'indeterminate'):
                self.assertIsNotNone(await reuse({**checked, 'request_state': state}))

    def test_saved_optum_uhc_dual_policy_keeps_insurance_review_after_empty_discovery(self):
        source = {'active_coverages': 2, 'coverage_records': [
            {'status': 'active', 'payer': ['Optum Care'], 'member_id': 'M123', 'group_number': 'G9'},
            {'status': 'active', 'payer': ['UnitedHealthcare'], 'member_id': 'M123', 'group_number': 'G9'},
        ]}
        case = {'revision': 1, 'previsit_context': {
            'result': {'payer': 'Optum Care', 'service_date': '2026-11-20', 'payment_mode': 'insurance',
                       'benefits': {'active': None}, 'codes': [{'code': '99213', 'units': 1}], 'selected_ids': []},
            'inputs': {'service_date': '2026-11-20'}, 'source': source},
            'previsit_discovery': {'request_state': 'complete', 'outcome': 'no_match', 'exhausted': True},
            'previsit': {'request_state': 'rejected'}}
        result = _previsit_result(case)
        self.assertEqual(result['payment_mode'], 'insurance')
        self.assertNotIn('cash_fallback', result)
        self.assertIsNone(result['collection_guidance']['amount_cents'])
        source['coverage_records'][1]['member_id'] = 'DIFFERENT'
        self.assertEqual(_previsit_result(case)['payment_mode'], 'cash')
        source['coverage_records'][1]['member_id'] = 'M123'
        case['visit_review'] = {'payment_mode': 'cash'}
        self.assertEqual(_previsit_result(case)['payment_mode'], 'cash')

    async def test_confirmed_card_read_overlaps_ecw_appointment_read(self):
        from fastapi import BackgroundTasks, HTTPException
        from app.insurance.ecw_backend import EcwBackendError

        session = {'practice_id': 'clinic', 'patient_id': 'patient', 'share_manifest_id': '',
                   'intake': {'id': 'intake', 'workflows': {}, 'patient': {
                       'given_name': 'Pat', 'family_name': 'Example', 'birth_date': '1980-01-01',
                       'ecw_patient_id': 'ecw-patient'}, 'fields': {}}, 'staff': {'id': 'staff'}}
        card_started = asyncio.Event()

        async def card_read(*args, **kwargs):
            card_started.set()
            await asyncio.sleep(0.05)
            return {'status': 'not_found', 'fields': {}, 'count': 0}

        async def appointment_read(*args, **kwargs):
            await asyncio.wait_for(card_started.wait(), timeout=2)
            raise EcwBackendError('synthetic stop')

        with patch('app.api.routers.commercial_estimator._session', new=AsyncMock(return_value=session)), \
             patch('app.api.routers.commercial_estimator._ecw_practice_config', return_value={}), \
             patch('app.api.routers.commercial_estimator.ecw_backend.configured', return_value=True), \
             patch('app.api.routers.commercial_estimator.ecw_backend.fetch_inputs',
                   new=AsyncMock(side_effect=appointment_read)), \
             patch('app.api.routers.commercial_estimator._read_card_hints',
                   new=AsyncMock(side_effect=card_read)) as read:
            with self.assertRaises(HTTPException):
                await previsit_estimate(PrevisitInput(appointment_id='visit-1'), MagicMock())
            read.assert_awaited_once_with(session, 'ecw-patient', allow_pending_reference=True)

    async def test_saved_visit_refresh_reads_original_date_only_for_same_appointment(self):
        from fastapi import BackgroundTasks, HTTPException
        from app.insurance.ecw_backend import EcwBackendError

        session = {'practice_id': 'clinic', 'patient_id': 'patient', 'share_manifest_id': 'share',
                   'intake_id': 'intake', 'intake': {'id': 'intake', 'workflows': {'visit': 'case'}},
                   'staff': {'id': 'staff', 'display_name': 'Staff'}}
        saved = {'source_mode': 'commercial_previsit', 'previsit_context': {
            'source': {'appointment_id': 'visit-1'}, 'inputs': {'service_date': '2026-10-30'}}}
        with patch('app.api.routers.commercial_estimator._session', new=AsyncMock(return_value=session)), \
             patch('app.api.routers.commercial_estimator._ecw_identity', return_value={}), \
             patch('app.api.routers.commercial_estimator._ecw_practice_config', return_value={}), \
             patch('app.api.routers.commercial_estimator.ecw_backend.configured', return_value=True), \
             patch('app.api.routers.commercial_estimator.store.get_cases', return_value=[saved]), \
             patch('app.api.routers.commercial_estimator.ecw_backend.fetch_inputs',
                   new=AsyncMock(side_effect=EcwBackendError('synthetic stop'))) as fetch:
            with self.assertRaises(HTTPException):
                await previsit_estimate(PrevisitInput(appointment_id='visit-1'), MagicMock())
            self.assertEqual(fetch.await_args.kwargs['review_service_date'], '2026-10-30')
            with self.assertRaises(HTTPException):
                await previsit_estimate(PrevisitInput(appointment_id='visit-2'), MagicMock())
            self.assertIsNone(fetch.await_args.kwargs['review_service_date'])

    def test_telehealth_setting_requires_both_location_and_modality(self):
        from pydantic import ValidationError
        with self.assertRaises(ValidationError):
            PrevisitInput(appointment_id='visit-1', telehealth_pos='10')
        with self.assertRaises(ValidationError):
            PrevisitInput(appointment_id='visit-1', telehealth_modality='audio_video')

    def test_televisit_defaults_to_home_audio_video_without_selection(self):
        api = MagicMock()
        api.visit_estimate.is_telehealth.return_value = True
        api._now.return_value = 'now'
        setting, checked_at = telehealth_setting(api, PrevisitInput(appointment_id='visit-1'),
            {'appointment_type': 'Televisit'}, [], 'visit-token')
        self.assertEqual(setting, {'place_of_service': '10', 'modality': 'audio_video'})
        self.assertEqual(checked_at, 'now')

    def test_stedi_group_and_plan_hints_use_documented_additional_information(self):
        from app.api.routers.commercial_flow.commercial_ecw_evidence import stedi_request_body

        body = stedi_request_body(
            {'stedi_payer_id': '62308'},
            {'rendering_first': 'Ada', 'rendering_last': 'Clinician', 'rendering_npi': '1234567890'},
            {'active_coverages': 1, 'relationship': 'child', 'member_id': 'SYNTHETIC-MEMBER',
             'group_number': 'SYNTHETIC-GROUP', 'plan_number': 'SYNTHETIC-PLAN',
             'subscriber_first': 'Sam', 'subscriber_last': 'Example',
             'subscriber_birth_date': '1980-01-01',
             'patient_first': 'Pat', 'patient_last': 'Example', 'patient_birth_date': '2010-01-01'},
            '2026-11-07', '98',
        )
        self.assertEqual(body['subscriber']['additionalInformation'],
                         {'groupNumber': 'SYNTHETIC-GROUP', 'planNumber': 'SYNTHETIC-PLAN'})
        self.assertNotIn('groupNumber', body['subscriber'])
        self.assertNotIn('planNumber', body['subscriber'])

    def test_cms_outbound_request_uses_enrolled_billing_provider(self):
        from app.api.routers.commercial_flow.commercial_ecw_evidence import stedi_request_body

        provider = {'billing_npi': '1811853260', 'organization_name': 'Example Clinic',
                    'rendering_npi': '1234567890', 'rendering_first': 'Ada', 'rendering_last': 'Clinician'}
        coverage = {'active_coverages': 1, 'relationship': '18', 'member_id': 'SYNTHETIC-MBI',
                    'group_number': 'SYNTHETIC-GROUP', 'plan_number': 'SYNTHETIC-PLAN',
                    'subscriber_first': 'Pat', 'subscriber_last': 'Example',
                    'subscriber_birth_date': '1950-01-01', 'patient_first': 'Pat',
                    'patient_last': 'Example', 'patient_birth_date': '1950-01-01'}
        for payer_id in ('CMS', 'JDNSN', 'TPTWE'):
            for include_hints in (True, False):
                body = stedi_request_body({'stedi_payer_id': payer_id}, provider, coverage,
                                          '2026-11-16', ['30', '98'], include_identity_hints=include_hints)
                self.assertEqual(body['payerId'], 'CMS')
                self.assertEqual(body['provider'], {'npi': '1811853260'})
                self.assertEqual(body['subscriber']['memberId'], 'SYNTHETIC-MBI')
                self.assertNotIn('additionalInformation', body['subscriber'])
        commercial = stedi_request_body({'stedi_payer_id': 'EXAMPLE'}, provider, coverage,
                                        '2026-11-16', '98')
        self.assertEqual(commercial['provider']['npi'], '1234567890')

    def test_matching_card_group_reuses_only_fresh_patient_bound_payer_evidence(self):
        from app.api.routers import commercial_estimator as api
        from copy import deepcopy

        card = {'count': 1, 'fields': {'member_id': 'MEM-123', 'payer': 'Blue Cross Blue Shield of Texas'}}
        card_check = {'status': 'filled_missing', 'fields_added': ['group_number']}
        prior = {'previsit': {'request_state': 'complete', 'checked_at': datetime.now(timezone.utc).isoformat()},
                 'previsit_raw_object_key': 'protected-source', 'previsit_context': {
                     'context_token': 'same-visit', 'result': {
                         'identity': {'status': 'matched', 'binding': 'synthetic', 'match_version': 2},
                         'benefits': {'active': True},
                         'stedi_payer': {'name': 'Blue Cross and Blue Shield of Texas'},
                         'insurance_details': {'payer_subscriber': {'memberId': 'MEM-123'}},
                         'plan_details': {'stedi': {'group_number': 'GROUP-123'}}}}}
        inputs = {'group_number': 'GROUP-123'}
        retain_saved_group_binding(api, inputs, card, card_check, [prior], 'same-visit', None)
        self.assertIsNone(inputs['group_number'])
        self.assertEqual(card_check['status'], 'read')
        self.assertEqual(card_check['fields_added'], [])

        for change in ('member', 'group', 'payer', 'expired', 'other_visit', 'unbound', 'missing_raw'):
            candidate = deepcopy(prior)
            if change == 'member':
                candidate['previsit_context']['result']['insurance_details']['payer_subscriber']['memberId'] = 'OTHER'
            elif change == 'group':
                candidate['previsit_context']['result']['plan_details']['stedi']['group_number'] = 'OTHER'
            elif change == 'payer':
                candidate['previsit_context']['result']['stedi_payer']['name'] = 'Other insurer'
            elif change == 'expired':
                candidate['previsit']['checked_at'] = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
            elif change == 'other_visit':
                candidate['previsit_context']['context_token'] = 'other-visit'
            elif change == 'unbound':
                candidate['previsit_context']['result']['identity'] = {'status': 'review'}
            else:
                candidate.pop('previsit_raw_object_key')
            inputs = {'group_number': 'GROUP-123'}
            check = {'status': 'filled_missing', 'fields_added': ['group_number']}
            retain_saved_group_binding(api, inputs, card, check, [candidate], 'same-visit', None)
            self.assertEqual(inputs['group_number'], 'GROUP-123', change)
            self.assertEqual(check['status'], 'filled_missing', change)

    def test_separate_responses_require_the_same_member_and_medical_plan(self):
        from app.api.routers import commercial_estimator as api
        first = {'subscriber': {'memberId': 'M123', 'name': {'person': {'firstName': 'Pat', 'lastName': 'Example'}}},
                 'plans': [{'name': 'PPO MEDICAL', 'benefits': {'statuses': [{'status': 'Active'}]}}]}
        self.assertTrue(same_member_and_medical_plan(api, first, first))
        changed = json.loads(json.dumps(first))
        changed['subscriber']['memberId'] = 'M999'
        self.assertFalse(same_member_and_medical_plan(api, first, changed))
        changed = json.loads(json.dumps(first))
        changed['plans'][0]['name'] = 'OTHER MEDICAL'
        self.assertFalse(same_member_and_medical_plan(api, first, changed))

    async def test_bcbstx_combined_visit_uses_one_service_type_per_inquiry(self):
        await self._flow(date.today().isoformat(), combined_emg=True)

    async def test_bcbstx_combined_visit_rejects_different_member_on_second_inquiry(self):
        await self._flow(date.today().isoformat(), combined_emg=True, secondary_mismatch=True)

    async def test_optional_general_limits_rejection_preserves_office_check(self):
        await self._flow(date.today().isoformat(), plus_followup=True)

    async def test_confirmed_telehealth_checks_patient_location_not_clinic_location(self):
        await self._flow(date.today().isoformat(), pos='11', telehealth=True, ecw_saved=True)

    def test_refresh_requests_selected_diagnostic_and_office_categories(self):
        case = {'previsit_context': {'context_token': 'same-visit',
            'source': {'appointment_id': 'appointment-1'},
            'inputs': {'service_date': '2026-10-22'},
            'result': {'codes': [
                {'id': 'nerve', 'code': '95908'},
                {'id': 'muscle', 'code': '95886'},
                {'id': 'office', 'code': '99204'}]}},
            'visit_review': {'context_token': 'same-visit',
                'selected_ids': ['nerve', 'muscle', 'office']}}
        categories = _reviewed_service_types([case], 'appointment-1', '2026-10-22', 'same-visit')
        self.assertEqual(categories, ['73', '98'])
        self.assertEqual(_previsit_service_types({'lines': [], 'reason': '',
            '_selected_service_types': categories}), ['98', '73', '30'])
        case['previsit_context']['result']['selected_ids'] = ['nerve', 'muscle', 'office']
        case['visit_review'].pop('selected_ids')
        self.assertEqual(_reviewed_service_types([case], 'appointment-1', '2026-10-22', 'same-visit'), ['73', '98'])
        case['previsit_context']['result']['selected_ids'] = []
        case['visit_review']['separate_em_planned'] = True
        self.assertEqual(_reviewed_service_types([case], 'appointment-1', '2026-10-22', 'same-visit'), ['73', '98'])
        self.assertEqual(_reviewed_service_types([case], 'another-appointment', '2026-10-22', 'same-visit'), [])

    def setUp(self):
        self.cpt_rules_patch = patch('app.api.routers.commercial_estimator.commercial_store.list_cpt_requirements', return_value=[])
        self.cpt_rules_patch.start()
        self.addCleanup(self.cpt_rules_patch.stop)
        self.library_patch = patch('app.api.routers.commercial_estimator.library_pricing.prepare', return_value=[])
        self.library_patch.start()
        self.addCleanup(self.library_patch.stop)
        self.library_list_patch = patch('app.api.routers.commercial_estimator.staff_store.list_library', return_value=[])
        self.library_list_patch.start()
        self.addCleanup(self.library_list_patch.stop)
        self.model_patch = patch('app.insurance.cpt_suggester.boto3.client', side_effect=RuntimeError('offline synthetic test'))
        self.model_patch.start()
        self.addCleanup(self.model_patch.stop)
        self.cash_patch = patch('app.api.routers.commercial_estimator.practice_prices.current', return_value=None)
        self.cash_current = self.cash_patch.start()
        self.addCleanup(self.cash_patch.stop)

    async def test_complete_ecw_benefits_skip_paid_check_and_remain_editable(self):
        await self._flow(date.today().isoformat(), ecw_saved=True)

    async def test_incomplete_ecw_benefits_fall_through_to_stedi(self):
        await self._flow(date.today().isoformat(), ecw_saved=True, ecw_incomplete=True, pos='11')

    async def test_card_ocr_fills_missing_member_before_first_stedi_request(self):
        await self._flow(date.today().isoformat(), member_id_missing=True,
            card_fields={'payer': 'Blue Cross Blue Shield Tx', 'member_name': 'Pat Example',
                         'member_id': 'CARD-123', 'group_number': 'GROUP-9'})

    async def test_prefetched_card_still_fills_member_before_stedi(self):
        await self._flow(date.today().isoformat(), member_id_missing=True,
            card_fields={'payer': 'Blue Cross Blue Shield Tx', 'member_name': 'Pat Example',
                         'member_id': 'CARD-123', 'group_number': 'GROUP-9'}, confirmed_card=True)

    async def test_card_member_conflict_checks_unique_ecw_policy(self):
        await self._flow(date.today().isoformat(), card_conflict=True,
            card_fields={'payer': 'Blue Cross Blue Shield Tx', 'member_name': 'Pat Example',
                         'member_id': 'CARD-999'})

    async def test_multiple_ecw_policies_check_selected_member_without_conflicting_card(self):
        await self._flow(date.today().isoformat(), card_conflict=True, two_coverages=True,
            card_fields={'payer': 'Blue Cross Blue Shield Tx', 'member_name': 'Pat Example',
                         'member_id': 'OTHER-999', 'group_number': 'OTHER-GROUP'})

    async def test_matching_card_is_bound_to_fresh_payer_response_with_two_policies(self):
        await self._flow(date.today().isoformat(), two_coverages=True, card_payer_match=True,
            card_fields={'payer': 'Blue Cross Blue Shield Tx', 'member_name': 'Pat Example',
                         'member_id': 'M123'})

    def test_card_conflict_does_not_promote_unordered_ecw_policies(self):
        from app.api.routers.commercial_flow.commercial_recovery_cards import _independent_ecw_policy_check
        coverage = {'patient_id': 'patient', 'coverage_id': 'first', 'member_id': 'M123',
                    'relationship': '18', 'subscriber_first': 'Pat', 'subscriber_last': 'Example',
                    'active_coverages': 2}
        source = {'coverage_records': [
            {'id': 'first', 'status': 'active', 'member_id': 'M123', 'order': 2},
            {'id': 'second', 'status': 'active', 'member_id': 'OTHER', 'order': 1}]}
        card = {'status': 'conflict', 'alternative_supported': False}
        self.assertFalse(_independent_ecw_policy_check(card, coverage, source, '2026-11-09'))
        source['coverage_records'][0]['order'] = 1
        source['coverage_records'][1]['order'] = 2
        self.assertTrue(_independent_ecw_policy_check(card, coverage, source, '2026-11-09'))

    async def test_multiple_card_sets_hold_first_stedi_request(self):
        await self._flow(date.today().isoformat(), card_status='multiple_cards')

    def test_card_id_conflict_is_held_even_when_printed_name_is_unmatched(self):
        inputs = {'member_id': 'ECW-123', 'patient': {'patient_first_name': 'Pat', 'patient_last_name': 'Example'},
                  'subscriber': {}, 'relationship': '18'}
        check = _compare_card_hints({'status': 'read', 'fields': {'member_id': 'CARD-999',
            'member_name': 'Another Person', 'payer': 'Example Payer'}}, inputs, {'payer': 'Example Payer'})
        self.assertEqual(check['status'], 'conflict')
        self.assertEqual(check['conflicts'], ['member_id'])
        self.assertEqual(inputs['member_id'], 'ECW-123')

    def test_patient_bound_card_keeps_unlabeled_office_pair_as_reference(self):
        card = {'status': 'read', 'count': 1, 'fields': {'payer': 'Blue Cross Blue Shield of Texas',
            'member_name': 'Other Example', 'member_id': 'ABC123', 'group_number': 'GRP123',
            'office_visit_copay_pair': '$25/$35'}}
        inputs = {'member_id': 'ABC123', 'group_number': 'GRP123', 'relationship': '18',
            'patient': {'patient_first_name': 'Pat', 'patient_last_name': 'Example'}, 'subscriber': {}}
        source = {'payer': 'Blue Cross Blue Shield TX', '_patient_id': 'patient-1',
            'coverage_id': 'policy-1', 'active_coverages': 1}
        self.assertEqual(_compare_card_hints(card, inputs, source)['office_visit_copay_pair'], '$25/$35')
        self.assertNotIn('office_visit_copay_pair', _compare_card_hints(
            {**card, 'fields': {**card['fields'], 'group_number': 'OTHER'}}, inputs, source))

    def test_group_only_card_conflict_checks_payer_group_before_clearing(self):
        from app.insurance.stedi_discovery import candidates, card_followup_confirms

        fields = {'member_name': 'Pat Example', 'member_id': 'MEM-123',
                  'group_number': 'CARD-GROUP'}  # The scanned card has no issuer or DOB field.
        card = {'status': 'read', 'count': 1, 'fields': fields}
        inputs = {'service_date': '2026-12-14', 'member_id': 'MEM-123',
                  'group_number': 'ECW-GROUP', 'relationship': '18',
                  'patient': {'patient_first_name': 'Pat', 'patient_last_name': 'Example',
                              'patient_birth_date': '1984-09-10'},
                  'subscriber': {'firstName': 'Pat', 'lastName': 'Example', 'birthDate': '1984-09-10'}}
        source = {'payer': 'Blue Cross Blue Shield Tx', '_patient_id': 'patient-1',
                  'coverage_id': 'policy-1', 'active_coverages': 1}
        check = _compare_card_hints(card, inputs.copy(), source)
        self.assertEqual(check['conflicts'], ['group_number'])
        self.assertTrue(check['alternative_supported'])
        self.assertTrue(check['group_only_alternative'])
        candidate = card_candidate_for_recovery(fields, {'inputs': inputs, 'source': source,
                                                           'result': {'card_check': check}})
        self.assertEqual(candidate['payer']['name'], source['payer'])
        self.assertEqual(candidate['subscriber']['groupNumber'], 'CARD-GROUP')
        self.assertEqual(len(candidates({'items': [candidate]}, inputs, source)), 1)
        response = {'tradingPartnerServiceId': 'TEST', 'subscriber': {
            'firstName': 'Pat', 'lastName': 'Example', 'dateOfBirth': '1984-09-10',
            'memberId': 'MEM-123', 'groupNumber': 'CARD-GROUP'}}
        self.assertTrue(card_followup_confirms(candidate, response, inputs, 'TEST'))
        response['subscriber']['groupNumber'] = 'ECW-GROUP'
        self.assertFalse(card_followup_confirms(candidate, response, inputs, 'TEST'))
        self.assertIsNone(card_candidate_for_recovery(fields, {'inputs': inputs, 'source': source,
                                                               'result': {'card_check': {}}}))
        for changed in ({'member_id': 'OTHER'}, {'member_name': 'Other Person'},
                        {'birth_date': '1990-01-01'}):
            self.assertFalse(_compare_card_hints({**card, 'fields': {**fields, **changed}},
                                                  inputs.copy(), source).get('group_only_alternative'))

    def test_presbyterian_card_with_aetna_network_logo_starts_card_payer_review(self):
        from app.insurance.v1_sources import card_fields
        fields, _ = card_fields([(1, 'Presbyterian Health Plan\nMember Name: Pat Example\n'
                                   'Member ID: PHP123456\nGroup Number: GRP123'),
                                  (2, 'Aetna Signature Administrators network outside New Mexico')])
        inputs = {'member_id': 'PHP123456', 'group_number': 'GRP123', 'relationship': '18',
                  'patient': {'patient_first_name': 'Pat', 'patient_last_name': 'Example',
                              'patient_birth_date': '1980-01-02'}, 'subscriber': {}}
        source = {'payer': 'Aetna', '_patient_id': 'patient-1', 'coverage_id': 'policy-1',
                  'active_coverages': 1}
        check = _compare_card_hints({'status': 'read', 'count': 1, 'fields': fields}, inputs, source)
        self.assertEqual(check['status'], 'conflict')
        self.assertEqual(check['payer_comparison'], {'ecw': 'Aetna', 'card': 'Presbyterian Health Plan'})
        self.assertTrue(check['alternative_supported'])
        self.assertEqual(source['payer'], 'Aetna')

    def test_card_matching_one_other_active_ecw_policy_starts_payer_recovery(self):
        inputs = {'service_date': '2026-11-09', 'member_id': 'SELECTED-1',
                  'group_number': 'SELECTED-GROUP', 'relationship': '18',
                  'patient': {'patient_first_name': 'Pat', 'patient_last_name': 'Example',
                              'patient_birth_date': '1980-01-02'}, 'subscriber': {}}
        card = {'status': 'read', 'count': 1, 'fields': {'payer': 'UnitedHealthcare',
                'member_name': 'Pat Example', 'birth_date': '1980-01-02',
                'member_id': 'OTHER-2', 'group_number': 'OTHER-GROUP'}}
        source = {'payer': 'United Healthcare', '_patient_id': 'patient-1',
                  'coverage_id': 'selected-coverage', 'active_coverages': 2,
                  'coverage_records': [{'id': 'selected-coverage', 'status': 'active',
                                        'member_id': 'SELECTED-1', 'group_number': 'SELECTED-GROUP',
                                        'payer': ['United Healthcare']},
                                       {'id': 'other-coverage', 'status': 'active',
                                        'member_id': 'OTHER-2', 'group_number': 'OTHER-GROUP',
                                        'payer': ['United Healthcare'],
                                        'period': {'start': '2026-01-01', 'end': '2026-12-31'}}]}
        check = _compare_card_hints(card, inputs.copy(), source)
        self.assertEqual(check['status'], 'conflict')
        self.assertTrue(check['alternative_supported'])
        self.assertEqual(check['conflicts'], ['member_id', 'group_number'])
        source['coverage_records'][1]['status'] = 'inactive'
        self.assertFalse(_compare_card_hints(card, inputs.copy(), source)['alternative_supported'])

    def test_patient_bound_cigna_card_can_check_a_different_member_policy(self):
        from app.insurance.stedi_discovery import card_candidate, card_followup_confirms
        inputs = {'service_date': '2026-11-09', 'member_id': 'X1111111101',
                  'group_number': 'OLD', 'relationship': '18',
                  'patient': {'patient_first_name': 'Pat', 'patient_last_name': 'Example',
                              'patient_birth_date': '1980-01-02'},
                  'subscriber': {'firstName': 'Pat', 'lastName': 'Example', 'birthDate': '1980-01-02'}}
        source = {'payer': 'Cigna', '_patient_id': 'patient-1', 'coverage_id': 'old',
                  'active_coverages': 2}
        fields = {'payer': 'Cigna', 'member_name': 'Pat Example',
                  'member_id': 'X2222222201', 'group_number': 'NEW'}
        card = {'status': 'read', 'count': 1, 'fields': fields}
        check = _compare_card_hints(card, inputs.copy(), source)
        self.assertEqual(check['status'], 'conflict')
        self.assertTrue(check['cigna_card_policy'])
        self.assertTrue(check['alternative_supported'])
        item = card_candidate(fields, inputs, source)
        response = {'tradingPartnerServiceId': 'HGJLR', 'subscriber': {
            'firstName': 'PAT', 'lastName': 'EXAMPLE', 'dateOfBirth': '19800102',
            'memberId': 'X2222222201', 'groupNumber': 'NEW'}}
        self.assertTrue(card_followup_confirms(item, response, inputs, 'HGJLR'))
        for changed in ({'memberId': 'OTHER'}, {'groupNumber': 'OTHER'}, {'dateOfBirth': '19900101'}):
            self.assertFalse(card_followup_confirms(item, {**response,
                'subscriber': {**response['subscriber'], **changed}}, inputs, 'HGJLR'))
        self.assertFalse(card_followup_confirms(item, response, inputs, 'OTHER'))
        self.assertFalse(_compare_card_hints({**card, 'reference_only': True}, inputs.copy(), source)['alternative_supported'])

    def test_old_bound_uhc_response_and_card_allow_fresh_check_only(self):
        from app.api.routers import commercial_estimator as api
        inputs = {'service_date': '2026-11-09', 'member_id': 'SELECTED-1',
                  'group_number': 'SELECTED-GROUP', 'relationship': '18',
                  'patient': {'patient_first_name': 'Pat', 'patient_last_name': 'Example',
                              'patient_birth_date': '1980-01-02'}, 'subscriber': {}}
        card = {'status': 'read', 'count': 1, 'fields': {'payer': 'UnitedHealthcare',
                'member_name': 'Pat Example', 'birth_date': '1980-01-02',
                'member_id': 'CARD-2', 'group_number': 'CARD-GROUP'}}
        source = {'payer': 'United Healthcare', '_patient_id': 'patient-1',
                  'appointment_id': 'visit-1', 'coverage_id': 'selected-coverage',
                  'active_coverages': 1}
        case = {'source_mode': 'commercial_previsit', 'previsit_raw_object_key': 'protected',
                'previsit': {'request_state': 'complete'}, 'previsit_context': {
                    'inputs': {'service_date': '2026-11-09'},
                    'source': {'appointment_id': 'visit-1'}, 'result': {
                        'payer': 'United Healthcare', 'identity': {'status': 'matched',
                            'binding': 'synthetic', 'match_version': 2},
                        'benefits': {'active': True, 'service_date_matches': True},
                        'plan_details': {'stedi': {'group_number': 'CARD-GROUP'}},
                        'insurance_details': {'payer_subscriber': {'memberId': 'CARD-2'}}}}}
        check = _compare_card_hints(card, inputs.copy(), source)
        self.assertFalse(check['alternative_supported'])
        support_saved_card_conflict(api, [case], card, check, inputs, source)
        self.assertTrue(check['alternative_supported'])
        self.assertEqual(check['saved_policy_support'], 'prior_patient_bound_271_for_fresh_check')
        changed = {**case, 'previsit_context': {**case['previsit_context'],
                   'result': {**case['previsit_context']['result'],
                              'benefits': {'active': False}}}}
        rejected = _compare_card_hints(card, inputs.copy(), source)
        support_saved_card_conflict(api, [changed], card, rejected, inputs, source)
        self.assertFalse(rejected['alternative_supported'])

    def test_humana_card_alias_and_member_conflict_keep_plan_reference(self):
        inputs = {'member_id': 'ECW-123', 'patient': {'patient_first_name': 'Pat',
                  'patient_last_name': 'Example'}, 'subscriber': {}, 'relationship': '18'}
        card = {'status': 'read', 'fields': {'member_id': 'CARD-999', 'member_name': 'PAT Q EXAMPLE',
                'payer': 'Humana', 'cms_plan_id': 'H7617-057',
                'plan_name': 'Humana Value Choice (PPO)'}, 'count': 1}
        source = {'payer': 'Humana Health Plan', '_patient_id': 'patient-1',
                  'coverage_id': 'coverage-1', 'active_coverages': 1}
        check = _compare_card_hints(card, inputs, source)
        self.assertEqual(check['status'], 'conflict')
        self.assertEqual(check['conflicts'], ['member_id'])
        self.assertEqual(check['differences'], [])
        self.assertTrue(check['patient_name_matches'])
        self.assertEqual(check['cms_plan_id'], 'H7617-057')
        self.assertEqual(inputs['member_id'], 'ECW-123')

    def test_pending_patient_upload_is_reference_only_and_never_changes_payer_inquiry(self):
        inputs = {'member_id': 'ECW-123', 'patient': {'patient_first_name': 'Pat',
                  'patient_last_name': 'Example'}, 'subscriber': {}, 'relationship': '18'}
        source = {'payer': 'Humana Health Plan', '_patient_id': 'patient-1',
                  'coverage_id': 'coverage-1', 'active_coverages': 1}
        card = {'status': 'read', 'reference_only': True, 'count': 1,
                'source': 'patient_upload_pending', 'fields': {'member_id': 'CARD-999',
                'member_name': 'PAT Q EXAMPLE', 'payer': 'Humana', 'cms_plan_id': 'H7617-057',
                'plan_name': 'Humana Value Choice (PPO)', 'specialist_copay': '$1'}}
        check = _compare_card_hints(card, inputs, source)
        self.assertEqual(check['status'], 'unverified')
        self.assertTrue(check['reference_only'])
        self.assertEqual(check['conflicts'], ['member_id'])
        self.assertTrue(check['patient_name_matches'])
        self.assertEqual(check['cms_plan_id'], 'H7617-057')
        self.assertFalse(check['alternative_supported'])
        self.assertNotIn('office_copay_cents', check)
        self.assertEqual(inputs['member_id'], 'ECW-123')
        self.assertEqual(source['payer'], 'Humana Health Plan')

    def test_matching_pending_cigna_card_exposes_tiered_terms_as_reference_only(self):
        from app.insurance.v1_sources import card_fields
        fields, _ = card_fields([(1, 'cigna\nGroup: SYNTHETIC-GROUP\n'
            'Name: Pat Example Urgent Care $75\nSpecialist Tier I/Non $65/$80\n'
            'Network Coinsurance:\nIn 70%/30%\nNo Referral Required')])
        fields['member_id'] = 'SYNTHETIC1'
        inputs = {'member_id': 'SYNTHETIC1', 'group_number': 'SYNTHETIC-GROUP',
            'patient': {'patient_first_name': 'Pat', 'patient_last_name': 'Example',
                        'patient_birth_date': '1980-01-02'},
            'subscriber': {'firstName': 'Pat', 'lastName': 'Example', 'birthDate': '1980-01-02'}}
        source = {'payer': 'Cigna', '_patient_id': 'patient-1', 'coverage_id': 'coverage-1',
                  'active_coverages': 1}
        check = _compare_card_hints({'status': 'read', 'reference_only': True, 'count': 1,
            'source': 'patient_upload_pending', 'fields': fields}, inputs, source)
        self.assertEqual(check['status'], 'unverified')
        self.assertEqual(check['cigna_card_reference'], {
            'tier1_specialist_copay_cents': 6500,
            'nontier1_specialist_copay_cents': 8000,
            'in_network_coinsurance_split': '70%/30%',
            'specialist_referral_note': 'No Referral Required',
        })
        self.assertEqual(inputs['member_id'], 'SYNTHETIC1')
        self.assertNotIn('cigna_card_reference', _compare_card_hints(
            {'status': 'read', 'reference_only': True, 'count': 1,
             'source': 'patient_upload_pending', 'fields': fields},
            {**inputs, 'group_number': 'OTHER'}, source.copy()))

    def test_pending_cigna_medigap_card_does_not_replace_original_medicare(self):
        inputs = {'member_id': 'SYNTHETIC-MBI', 'patient': {
            'patient_first_name': 'Pat', 'patient_last_name': 'Example', 'patient_birth_date': '1980-01-02'},
            'subscriber': {}}
        source = {'payer': 'Medicare of Texas', 'plan': 'MB', '_patient_id': 'patient-1',
                  'coverage_id': 'coverage-1', 'active_coverages': 1}
        card = {'status': 'read', 'reference_only': True, 'count': 2,
                'source': 'patient_upload_pending', 'fields': {
                    'payer': 'Cigna', 'supplementary_plan': 'Cigna Medicare Supplement Plan G'}}
        check = _compare_card_hints(card, inputs, source)
        self.assertEqual(check['status'], 'unverified')
        self.assertEqual(check['supplementary_plan'], 'Cigna Medicare Supplement Plan G')
        self.assertEqual(source['payer'], 'Medicare of Texas')
        self.assertEqual(inputs['member_id'], 'SYNTHETIC-MBI')
        self.assertFalse(check['alternative_supported'])

    def test_pending_card_without_readable_member_id_does_not_raise(self):
        inputs = {'member_id': 'SYNTHETIC-ID', 'patient': {
            'patient_first_name': 'Pat', 'patient_last_name': 'Example'}, 'subscriber': {}}
        source = {'payer': 'Example Plan', '_patient_id': 'patient-1',
                  'coverage_id': 'coverage-1', 'active_coverages': 1}
        card = {'status': 'read', 'reference_only': True, 'count': 1,
                'source': 'patient_upload_pending', 'fields': {'payer': 'Example Plan'}}
        check = _compare_card_hints(card, inputs, source)
        self.assertEqual(check['status'], 'unverified')
        self.assertFalse(check['alternative_supported'])
        self.assertEqual(inputs['member_id'], 'SYNTHETIC-ID')

    def test_confirmed_cigna_card_fills_missing_group_without_replacing_base_member_id(self):
        inputs = {'member_id': 'ABC123456', 'group_number': None,
            'patient': {'patient_first_name': 'Pat', 'patient_last_name': 'Example',
                        'patient_birth_date': '1980-01-02'},
            'subscriber': {'firstName': 'Pat', 'lastName': 'Example', 'birthDate': '1980-01-02'}}
        source = {'payer': 'Cigna', '_patient_id': 'patient-1', 'coverage_id': 'coverage-1',
                  'active_coverages': 1}
        card = {'status': 'read', 'count': 1, 'source': 'clinicforce_card', 'fields': {
            'payer': 'Cigna', 'member_id': 'ABC12345601', 'group_number': 'SYNTHETIC-GROUP',
            'member_name': 'Pat Example'}}
        check = _compare_card_hints(card, inputs, source)
        self.assertEqual(check['status'], 'filled_missing')
        self.assertEqual(check['fields_added'], ['group_number'])
        self.assertEqual(check['conflicts'], [])
        self.assertEqual(inputs['group_number'], 'SYNTHETIC-GROUP')
        self.assertEqual(inputs['member_id'], 'ABC123456')
        pending_inputs = {**inputs, 'group_number': None}
        pending = _compare_card_hints({**card, 'reference_only': True}, pending_inputs, source)
        self.assertEqual(pending['status'], 'unverified')
        self.assertIsNone(pending_inputs['group_number'])
        wrong = _compare_card_hints({**card, 'fields': {**card['fields'], 'group_number': 'OTHER'}},
                                    inputs.copy(), source)
        self.assertEqual(wrong['status'], 'conflict')

    def test_hpi_card_copay_requires_matching_patient_and_member(self):
        from app.insurance.v1_sources import card_fields
        fields, _ = card_fields([(1, 'Health Plans, Inc. (HPI)\nEXAMPLE: PAT\nID# ABC12345\nSpecialist:\n$45')])
        self.assertEqual(fields['payer'], 'Health Plans Incorporated')
        self.assertEqual(fields['member_name'], 'PAT EXAMPLE')
        self.assertEqual(fields['specialist_copay'], '$45')
        inputs = {'member_id': 'ABC12345', 'patient': {
            'patient_first_name': 'Pat', 'patient_last_name': 'Example'}, 'subscriber': {}}
        source = {'payer': 'phcs', 'payer_identifiers': ['old-network-id'],
                  '_patient_id': 'patient-1', 'coverage_id': 'coverage-1', 'active_coverages': 1}
        card = {'status': 'read', 'fields': fields, 'count': 1, 'source': 'clinicforce_card'}
        for label in ('phcs', 'PHCS Extended PPO', 'MultiPlan PPO'):
            route = {**source, 'payer': label}
            check = _compare_card_hints(card, inputs.copy(), route)
            self.assertEqual(check['office_copay_cents'], 4500)
            self.assertEqual(check['status'], 'filled_missing')
            self.assertEqual(route['payer'], 'Health Plans Incorporated')
            self.assertEqual(route['payer_source'], 'card_ocr')
            self.assertEqual(route['payer_identifiers'], [])
            self.assertEqual(check['network_label'], label)
        for rejected_inputs, rejected_source in (
            ({**inputs, 'member_id': 'OTHER'}, source.copy()),
            (inputs.copy(), {**source, 'active_coverages': 2}),
            (inputs.copy(), {**source, 'payer': 'Another Insurer'}),
        ):
            original_payer = rejected_source['payer']
            rejected = _compare_card_hints(card, rejected_inputs, rejected_source)
            self.assertEqual(rejected_source['payer'], original_payer)
            self.assertNotIn('payer_source', rejected_source)
            if rejected_inputs['member_id'] == 'OTHER':
                self.assertNotIn('office_copay_cents', rejected)

    def test_matching_card_carries_cms_plan_id_only_after_identity_check(self):
        inputs = {'member_id': 'H12345678', 'patient': {'patient_first_name': 'Pat', 'patient_last_name': 'Example'},
                  'subscriber': {}, 'relationship': '18'}
        card = {'status': 'read', 'fields': {'member_id': 'H12345678', 'member_name': 'PAT Q EXAMPLE',
                'payer': 'Humana', 'cms_plan_id': 'H7617-057', 'plan_name': 'Humana Value Choice (PPO)'}}
        matched = _compare_card_hints(card, inputs.copy(), {'payer': 'Humana'})
        self.assertEqual(matched['status'], 'matched')
        self.assertEqual(matched['cms_plan_id'], 'H7617-057')
        unverified = _compare_card_hints({**card, 'fields': {**card['fields'], 'member_name': 'OTHER EXAMPLE'}},
                                          inputs.copy(), {'payer': 'Humana'})
        self.assertEqual(unverified['status'], 'unverified')
        self.assertNotIn('cms_plan_id', unverified)

    def test_new_mexico_ucard_keeps_published_oon_office_reference_with_duplicate_ecw_labels(self):
        from app.insurance.v1_sources import card_fields
        fields, _ = card_fields([(1, '''UnitedHealthcare UCard
CASEY L EXAMPLE
Member ID 987654321-00
AARP Medicare Advantage from UHC NM-0006 (PPO)
With Dental
Group Number: 90833 H2406-091-000 Payer ID: LIFE1
OptumCare Network New Mexico
PCP $0 Specialist $50''')])
        self.assertEqual(fields['member_name'], 'CASEY L EXAMPLE')
        self.assertEqual(fields['cms_plan_id'], 'H2406-091')
        self.assertEqual(fields['group_number'], '90833')
        self.assertEqual(fields['payer_id'], 'LIFE1')
        self.assertEqual(fields['specialist_copay'], '$50')
        inputs = {'member_id': '987654321', 'group_number': '90833', 'service_date': '2026-11-20',
                  'patient': {'patient_first_name': 'Casey', 'patient_last_name': 'Example',
                              'patient_birth_date': '1980-01-02'}, 'subscriber': {}}
        source = {'payer': 'Optum Care', '_patient_id': 'patient-1', 'active_coverages': 2,
                  'coverage_records': [
                      {'id': 'one', 'status': 'active', 'member_id': '987654321',
                       'group_number': '90833', 'payer': ['Optum Care']},
                      {'id': 'two', 'status': 'active', 'member_id': '987654321',
                       'group_number': '90833', 'payer': ['UnitedHealthcare']}]}
        card = {'status': 'read', 'count': 1, 'fields': fields}
        check = _compare_card_hints(card, inputs.copy(), source)
        self.assertEqual(check['status'], 'conflict')
        self.assertEqual(check['published_oon_specialist_copay_cents'], 8500)
        self.assertEqual(check['published_inn_specialist_copay_cents'], 5000)
        unread_name = {**fields}
        unread_name.pop('member_name')
        self.assertEqual(_compare_card_hints({**card, 'fields': unread_name}, inputs.copy(), source)
                         ['published_oon_specialist_copay_cents'], 8500)
        self.assertNotIn('published_oon_specialist_copay_cents', _compare_card_hints(
            {**card, 'fields': {**fields, 'member_name': 'OTHER PERSON'}}, inputs.copy(), source))
        from app.insurance.commercial import is_united_healthcare_payer
        self.assertTrue(is_united_healthcare_payer({'payer': 'Optum Care', 'card_check': check}))
        self.assertEqual(inputs['member_id'], '987654321')
        for changed in ({'cms_plan_id': 'H2406-090'}, {'payer_id': '87726'},
                        {'member_id': 'OTHER-00'}, {'group_number': '99999'}):
            self.assertNotIn('published_oon_specialist_copay_cents', _compare_card_hints(
                {**card, 'fields': {**fields, **changed}}, inputs.copy(), source))
        for changed in ({'member_id': 'ANOTHER'}, {'group_number': 'OTHER'},
                        {'payer': ['Aetna']}):
            other = {**source, 'coverage_records': [source['coverage_records'][0],
                                                   {**source['coverage_records'][1], **changed}]}
            self.assertNotIn('published_oon_specialist_copay_cents',
                             _compare_card_hints(card, inputs.copy(), other))

    def test_aaa_52_names_provider_plan_enrollment_without_declaring_inactive_coverage(self):
        from app.insurance.commercial import eligibility_failure
        failure = eligibility_failure({'errors': [{'code': '52'}]})
        self.assertIn('provider', failure['title'].lower())
        self.assertIn('NPI', failure['action'])
        self.assertIn('not establish inactive coverage', failure['detail'])

    async def test_scheduled_empty_coverage_uses_discovery_instead_of_assuming_cash(self):
        await self._flow((date.today() + timedelta(days=2)).isoformat(), empty_coverage=True,
                         empty_office=True, scheduled_check=True)

    async def test_scheduled_self_pay_uses_explicit_evidence_without_a_payer_call(self):
        await self._flow((date.today() + timedelta(days=2)).isoformat(), self_pay=True, scheduled_check=True)

    async def test_explicit_self_pay_skips_stedi_and_defaults_to_cash(self):
        await self._flow(date.today().isoformat(), self_pay=True)

    async def test_cash_package_choice_keeps_previewed_diagnostic_services(self):
        await self._flow(date.today().isoformat(), self_pay=True, cash_package=True)

    async def test_missing_provider_enrollment_prevents_paid_eligibility(self):
        await self._flow(date.today().isoformat(), enrollment_missing=True)

    async def test_medicare_secondary_without_eligibility_does_not_invent_zero(self):
        await self._flow(date.today().isoformat(), enrollment_missing=True, medicare_secondary=True)

    async def test_medicare_enrollment_failure_uses_returned_billing_instruction(self):
        await self._flow(date.today().isoformat(), enrollment_missing=True, medicare_secondary=True,
            billing_note='No need to collect money from the patient. Secondary will take care.')

    async def test_self_pay_billing_note_skips_paid_eligibility(self):
        await self._flow(date.today().isoformat(), billing_note='Self Pay')

    async def test_empty_ecw_coverage_uses_four_area_cash_price_without_stedi(self):
        await self._flow(date.today().isoformat(), empty_coverage=True)

    async def test_nmct_empty_ecw_coverage_uses_cash_without_stedi(self):
        with patch('app.insurance.network_participation.is_nmct_practice', return_value=True):
            await self._flow(date.today().isoformat(), empty_coverage=True)

    async def test_nmct_saved_empty_coverage_reprices_office_visit_as_cash(self):
        with patch('app.insurance.network_participation.is_nmct_practice', return_value=True):
            await self._flow(date.today().isoformat(), empty_coverage=True, empty_office=True)

    async def test_four_area_cash_price_with_documented_ncs_emg_codes(self):
        await self._flow(date.today().isoformat(), empty_coverage=True, scheduled_code='95908,95886')

    async def test_four_area_cash_replaces_stale_two_hand_package(self):
        await self._flow(date.today().isoformat(), empty_coverage=True, scheduled_code='95908,95886', stale_cash_selection=True)

    async def test_four_area_cash_from_composite_ecw_reason_without_reason_code(self):
        await self._flow(date.today().isoformat(), empty_coverage=True, scheduled_code='95908,95886',
                         four_area_reason_only=True)

    async def test_four_area_cash_with_duplicate_active_package_rows(self):
        await self._flow(date.today().isoformat(), empty_coverage=True, scheduled_code='95908,95886',
                         duplicate_full_study=True)

    async def test_saved_insurance_hold_prevents_paid_refresh(self):
        await self._flow((date.today() + timedelta(days=2)).isoformat(), refresh=True, too_early=True, saved_hold=True)

    async def test_future_coverage_start_prevents_paid_calls_even_on_refresh(self):
        await self._flow((date.today() + timedelta(days=2)).isoformat(), refresh=True, too_early=True, coverage_start=(date.today() + timedelta(days=1)).isoformat())

    async def test_uncoded_new_visit_requests_real_office_benefits_before_pricing(self):
        await self._flow(date.today().isoformat(), expect_preliminary=True)

    async def test_aetna_office_inquiry_keeps_remaining_accumulators_available(self):
        for payer_id in ('60054', 'HPQRS'):
            await self._flow(date.today().isoformat(), aetna_payer_id=payer_id)

    def test_aetna_office_scope_keeps_other_payer_and_combined_services(self):
        office = {'lines': [], 'reason': 'office consultation'}
        self.assertEqual(_payer_previsit_service_types('60054', office), ['98'])
        self.assertEqual(_payer_previsit_service_types('HPQRS', office), ['98'])
        self.assertEqual(_payer_previsit_service_types('OTHER', office), ['98', '30'])
        combined = {**office, '_selected_service_types': ['73']}
        self.assertEqual(_payer_previsit_service_types('60054', combined), ['73', '30'])
        self.assertEqual(_payer_previsit_service_types('HPQRS', combined), ['73', '30'])

    async def test_uncoded_established_visit_selects_provisional_followup_cpt(self):
        await self._flow(date.today().isoformat(), visit_type='established')

    async def test_documented_95908_is_the_same_provisional_code_in_ui_and_pricing(self):
        await self._flow(date.today().isoformat(), scheduled_code='95908')

    async def test_disabling_emg_keeps_office_selection_when_catalog_id_changes(self):
        await self._flow(date.today().isoformat(), emg_review=True, cash_office=True)

    async def test_emg_review_creates_one_ncs_range_without_muscle_work(self):
        await self._flow(date.today().isoformat(), emg_review=True)

    async def test_far_future_visit_does_not_query_stedi_even_on_refresh(self):
        for offset in (32, 56):
            await self._flow((date.today() + timedelta(days=offset)).isoformat(), refresh=True, too_early=True)

    async def test_visit_31_days_away_can_check_eligibility(self):
        practice_today = datetime.now(ZoneInfo('America/New_York')).date()
        await self._flow((practice_today + timedelta(days=31)).isoformat())

    async def test_future_visit_uses_documented_service_date_object(self):
        await self._flow((date.today() + timedelta(days=2)).isoformat())

    async def test_payer_surname_correction_uses_one_fresh_response(self):
        for multiple in (False, True):
            with self.subTest(multiple=multiple):
                await self._flow(date.today().isoformat(), payer_correction=True, two_coverages=multiple)

    async def test_refresh_rechecks_same_visit_and_keeps_pending_requests_single(self):
        await self._flow(date.today().isoformat(), refresh=True)

    async def test_refresh_can_recheck_a_previously_rejected_policy(self):
        await self._flow(date.today().isoformat(), reject={'errors': [{'code': '72'}]}, refresh=True)

    async def test_scheduled_date_window_recheck_refreshes_once_on_the_original_visit(self):
        await self._flow(date.today().isoformat(), reject={'errors': [{'code': '62'}]}, refresh=True)

    async def _check_scheduled_refresh(self, session, case, inputs, client, success_response, result):
        service_date = inputs['service_date']
        self.assertEqual(result['eligibility_failure']['codes'], ['62'])
        intake = {**session['intake'], 'id': 'intake', 'workflows': {'visit': case['id']}}
        intake['patient']['id'] = 'patient'
        row = {'id': case['id'], 'revision': '0', 'service_date': service_date,
               'patient_id': 'patient', 'intake_id': 'intake'}
        client.post.return_value = success_response
        with patch.object(ecw_next_day.staff_store, 'get_intake', return_value=intake), \
             patch.object(ecw_next_day.store, 'get_cases', return_value=[case]), \
             patch.object(ecw_next_day.store, 'get_case', return_value=case):
            async def recheck():
                return await ecw_next_day._estimate('clinic', '', {'id': 'visit-1'}, row, recheck=row)

            with patch.dict(inputs, service_date='2099-01-01'):
                with self.assertRaises(HTTPException):
                    await recheck()
            self.assertEqual(client.post.await_count, 1)
            await recheck()
            self.assertTrue(case['previsit_context']['result']['benefits']['active'])
            await recheck()
            self.assertEqual(client.post.await_count, 2)

    async def test_request_validation_failure_preserves_partial_facts(self):
        await self._flow((date.today() + timedelta(days=2)).isoformat(), reject=True)

    async def test_request_validation_retries_the_documented_basic_request(self):
        await self._flow((date.today() + timedelta(days=2)).isoformat(), retry_basic=True)

    async def test_member_id_rejection_is_actionable_and_does_not_return_a_price(self):
        await self._flow(date.today().isoformat(), reject={'errors': [{'code': '72', 'description': 'private response text'}]})

    async def test_subscriber_aaa_error_on_http_200_is_not_saved_as_success(self):
        await self._flow(date.today().isoformat(), reject={'subscriber': {'aaaErrors': [{'code': '72'}]},
            'benefitsInformation': [{'code': '1'}]})

    async def test_unresolved_payer_still_returns_patient_policy_and_editable_new_visit(self):
        await self._flow(date.today().isoformat(), payer_missing=True)

    async def test_newer_conflicting_ecw_check_refreshes_cached_stedi_evidence(self):
        await self._flow(date.today().isoformat(), newer_ecw=True)

    async def _flow(self, service_date, reject=False, retry_basic=False, payer_missing=False, refresh=False, newer_ecw=False, too_early=False, self_pay=False, coverage_start=None, saved_hold=False, enrollment_missing=False, ecw_saved=False, ecw_incomplete=False, medicare_secondary=False, billing_note=None, member_id_missing=False, card_fields=None, card_conflict=False, card_status=None, pos=None, scheduled_code=None, emg_review=False, expect_preliminary=False, visit_type='new', combined_emg=False, secondary_mismatch=False, cash_office=False, telehealth=False, confirmed_card=False, aetna_payer_id=None, cash_package=False, two_coverages=False, empty_coverage=False, empty_office=False, stale_cash_selection=False, four_area_reason_only=False, duplicate_full_study=False, plus_followup=False, card_payer_match=False, payer_correction=False, scheduled_check=False):
        if empty_office:
            self.cash_current.return_value = {'id': 'synthetic-office-cash', 'filename': 'synthetic.csv',
                'effective_from': '2026-01-01', 'rows': [{'code': '99203', 'cash_cents': 25000,
                    'description': 'Office consultation'}]}
        if cash_office:
            self.cash_current.return_value = {'id': 'synthetic-cash', 'filename': 'synthetic.csv',
                'effective_from': '2026-01-01', 'rows': [{'code': '99204', 'cash_cents': 25000,
                    'description': 'Office consultation'}]}
        if cash_package:
            self.cash_current.return_value = {'id': 'synthetic-cash', 'filename': 'synthetic.csv',
                'effective_from': '2026-01-01', 'rows': [
                    {'code': '99203', 'cash_cents': 25000, 'description': 'Office consultation'},
                    {'code': 'named:onehand', 'cash_cents': 50000, 'price_kind': 'named_package',
                     'label': 'One-hand carpal tunnel', 'description': 'One-hand carpal tunnel'}]}
        if empty_coverage and not empty_office:
            self.cash_current.return_value = {'id': 'synthetic-cash', 'filename': 'synthetic.docx',
                'effective_from': '2026-09-04', 'rows': [
                    {'code': 'named:full-study', 'cash_cents': 130000, 'price_kind': 'named_package',
                     'label': 'Comprehensive Full Study - Arms & Legs',
                     'description': 'Comprehensive Full Study - Arms & Legs'},
                    {'code': 'named:both-hands', 'cash_cents': 70000, 'price_kind': 'named_package',
                     'label': 'Carpal Tunnel Evaluation - Both Hands',
                     'description': 'Carpal Tunnel Evaluation - Both Hands'}]}
            if duplicate_full_study:
                self.cash_current.return_value['rows'].append({**self.cash_current.return_value['rows'][0],
                    'schedule_id': 'another-active-source'})
        session = {"practice_id": "clinic", "intake_id": "intake", "patient_id": "patient",
                   "share_manifest_id": "", "staff": {"id": "staff", "display_name": "Staff", "practice_name": "Clinic"},
                   "intake": {"updated_at": "version", "patient": {"given_name": "Pat", "family_name": "Example",
                                                                   "birth_date": "1980-01-01"}, "fields": {}}}
        if scheduled_check:
            session['scheduled_coverage'] = {'service_date': service_date, 'ecw_patient_id': 'p'}
        if confirmed_card:
            session['intake']['patient']['ecw_patient_id'] = 'p'
        inputs = {"service_date": service_date, "visit_type": visit_type,
                  "reason": "Follow up consultation" if visit_type == 'established' else "New patient consultation",
                  "lines": [], "member_id": None if member_id_missing else "M123", "relationship": "18",
                  "subscriber": {"firstName": "Pat", "lastName": "Example", "birthDate": "1980-01-01"},
                  "patient": {"patient_first_name": "Pat", "patient_last_name": "Example", "patient_birth_date": "1980-01-01"},
                  "rendering_provider": {"npi": "1234567890"}}
        if pos:
            inputs['place_of_service'] = pos
        if telehealth:
            inputs['reason'] = 'Televisit'
        if cash_package:
            inputs['reason'] = 'One-hand carpal tunnel EMG/NCS'
        if empty_coverage:
            inputs.update(reason='new patient consultation' if empty_office else 'Reason: EMG 4 Areas',
                          appointment_reason='new patient consultation' if empty_office else 'EMG 4 Areas',
                          member_id=None, relationship=None, subscriber={})
            if empty_office:
                inputs['lines'] = [{'id': 'documented-office', 'code': '99203',
                                    'service_status': 'scheduled', 'units': 1, 'source': 'eCW ServiceRequest'}]
        if four_area_reason_only:
            inputs.update(reason='Reason: EMG 4 Areas; Visit type: EMG Visit',
                          appointment_reason=None, appointment_type='EMG Visit')
        if scheduled_code:
            codes = scheduled_code.split(',')
            inputs['lines'] = [{'id': 'documented-service' if len(codes) == 1 else f'documented-service-{index}',
                                'code': code, 'service_status': 'scheduled', 'units': 1,
                                'source': 'eCW ServiceRequest'} for index, code in enumerate(codes)]
        if combined_emg:
            inputs.update(reason='EMG for right cervical radiculopathy', visit_type='established',
                          place_of_service='11')
        source = {"appointment_id": "visit-1", "_patient_id": "p", "coverage_id": "coverage-1", "active_coverages": 1,
                  "payer": "Blue Cross Blue Shield Tx", "plan": "CI", "rendering_provider": {"npi": "1234567890", "first_name": "Ada", "last_name": "Clinician"},
                  "billing_provider": {"name": "Clinic", "npi": "1811853260"}, "location_id": "office"}
        if empty_coverage:
            source.update(coverage_id='', active_coverages=0, payer=None, plan=None,
                          coverage_retrieval={'status': 'empty'}, appointment_notes_status='not_exposed')
        if two_coverages:
            source['active_coverages'] = 2
            source['coverage_records'] = [
                {'id': 'coverage-1', 'status': 'active', 'member_id': 'M123', 'order': 1,
                 'payer': ['Blue Cross Blue Shield Tx']},
                {'id': 'coverage-2', 'status': 'active', 'member_id': 'OTHER-456', 'order': 2,
                 'payer': ['Other Insurer']}]
        saved_ecw = {'status': 'check_with_stedi'}
        if medicare_secondary:
            source.update(payer='Medicare of Texas', active_coverages=2)
        if ecw_saved:
            from test_ecw_benefits import saved_response
            from app.insurance import ecw_backend
            response = saved_response(service_date)
            if ecw_incomplete:
                response['insurance'][0]['item'][0]['benefit'] = []
            saved_ecw = ecw_backend.saved_eligibility_summary([response], 'p', 'coverage-1', service_date)
        if retry_basic:
            inputs.update(group_number='GROUP-9', plan_number='PLAN-2')
            inputs['patient'].update(gender='F', address={'address1': '1 Main St', 'city': 'Austin', 'state': 'TX', 'postalCode': '78701'})
        scoped_ecw_contract = ecw_saved and not ecw_incomplete
        connection = {'id': 'payer-a', 'stedi_payer_id': 'QDTRP', 'status': 'staff_guidance_enabled',
                      'category': 'commercial_medical', 'display_name': 'Blue Cross Blue Shield Tx', 'aliases': [],
                      'rules': {'collection_policy': {'mode': 'collect_verified_copay',
                          'approved_by': 'synthetic-admin', 'approved_at': '2026-10-01T12:00:00Z',
                          'reference': 'Synthetic fixed copay policy'}}}
        network = {'id': 'network-a', 'network_name': 'Blue Choice PPO', 'plan_matcher': 'CI',
                   'evidence_reference': 'library:synthetic-contract'}
        profile = {'rules': {}, 'plan_matcher': 'CI'}
        case = {"id": "case-1", "source_mode": "commercial_previsit", "previsit": {"request_state": "not_requested"}}
        source['self_pay_recorded'] = self_pay
        if billing_note:
            source['appointment_fields'] = [{'label': 'Billing Notes', 'text': billing_note, 'source': 'Encounter/visit-1.extension[0].valueString',
                'updated_at': (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()}]
        if coverage_start:
            source['coverage_period'] = {'start': coverage_start}
        if emg_review:
            from app.api.routers.commercial_flow.commercial_previsit_finish import _visit_context_token
            case['visit_review'] = {'emg_required': True,
                                    'context_token': _visit_context_token(inputs, source)}
        if stale_cash_selection:
            from app.api.routers.commercial_flow.commercial_previsit_finish import _visit_context_token
            case['visit_review'] = {'cash_selection': 'named:both-hands',
                                    'context_token': _visit_context_token(inputs, source)}
        if saved_hold:
            session['intake']['workflows'] = {'saved': 'held-case'}
        held_cases = [{'previsit_context': {'source': {'appointment_id': 'visit-1'}},
                       'visit_review': {'insurance_check_from': (date.today() + timedelta(days=1)).isoformat()}}]
        if combined_emg:
            from app.api.routers.commercial_flow.commercial_previsit_finish import _visit_context_token
            token = _visit_context_token(inputs, source)
            case['visit_review'] = {'context_token': token, 'separate_em_planned': True}
            case['previsit_context'] = {'context_token': token,
                'source': {'appointment_id': 'visit-1'}, 'inputs': {'service_date': service_date},
                'result': {'codes': [{'id': code, 'code': code, 'units': 1}
                                     for code in ('95909', '95886', '99213')], 'selected_ids': []}}
            session['intake']['workflows'] = {'saved': 'case-1'}
            held_cases = [case]
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)
        success_response = httpx.Response(200, json={
            "id": "eligibility-1", "plans": [{"benefits": {"statuses": [{"status": "Active"}]}}],
            "benefitsInformation": [{"code": "1"}],
            **({'tradingPartnerServiceId': 'QDTRP', 'subscriber': {'firstName': 'Pat',
                'lastName': 'Example', 'dateOfBirth': '1980-01-01', 'memberId': 'M123'}}
                if card_payer_match else {})})
        client.post = AsyncMock(return_value=success_response)
        if payer_correction:
            registered = {'payerId': 'QDTRP', 'subscriber': {'firstName': 'Pat',
                'lastName': 'Example Smith', 'dateOfBirth': '1980-01-01', 'memberId': 'M123'}}
            first = httpx.Response(200, json={**registered, 'id': 'original',
                'benefitsInformation': [{'code': '6'}]})
            corrected = {**success_response.json(), **registered, 'id': 'confirmed'}
            client.post.side_effect = [first, httpx.Response(200, json=corrected)]
        if plus_followup:
            client.post.side_effect = [success_response,
                httpx.Response(200, json={'errors': [{'code': '62',
                    'description': 'Date of Service Not Within Allowable Inquiry Period'}]})]
        if combined_emg:
            response = {'subscriber': {'memberId': 'M123',
                'name': {'person': {'firstName': 'Pat', 'lastName': 'Example'}}},
                'plans': [{'name': 'PPO MEDICAL', 'benefits': {
                    'statuses': [{'status': 'Active', 'service': {'system': 'STC', 'value': '30'},
                        'messages': ['Provider is in-network based on NPI ID provided in request.']}],
                    'outOfPocket': [{'amount': '0', 'coverageLevel': 'FAMILY',
                        'network': {'indicator': 'IN_NETWORK'}, 'timePeriod': 'REMAINING',
                        'service': {'system': 'STC', 'value': '30'},
                        'messages': ['OFFICE VISIT - PROFESSIONAL']}]}}]}
            second = json.loads(json.dumps(response))
            second['plans'][0].pop('name')
            second['plans'][0]['benefits']['statuses'] = [
                {'status': 'Active', 'service': {'system': 'STC', 'value': '30'},
                 'planCoverageDescription': 'PPO DENTAL'},
                {'status': 'Active', 'service': {'system': 'STC', 'value': '30'},
                 'planCoverageDescription': 'PPO MEDICAL'}]
            second['plans'][0]['benefits']['outOfPocket'][0]['messages'] = ['DIAGNOSTIC MEDICAL PROCEDURE - PROFESSIONAL']
            if secondary_mismatch:
                second['subscriber']['memberId'] = 'M999'
            client.post.side_effect = [httpx.Response(200, json={**response, 'id': 'diagnostic-check'}),
                                       httpx.Response(200, json={**second, 'id': 'office-check'})]
        if reject:
            client.post.return_value = httpx.Response(200 if isinstance(reject, dict) else 400,
                json=reject if isinstance(reject, dict) else {'errors': [{'path': '/encounter/dates/service', 'message': 'Must be an object'}]})
        elif retry_basic:
            client.post.side_effect = [httpx.Response(400, json={'errors': [{'path': '/subscriber/address', 'message': 'Invalid'}]}), success_response]
        with patch("app.api.routers.commercial_estimator._session", new=AsyncMock(return_value=session)), \
             patch("app.api.routers.commercial_estimator.ecw_backend.configured", return_value=True), \
             patch("app.api.routers.commercial_estimator.ecw_backend.fetch_inputs", new=AsyncMock(return_value=(inputs, [], source))), \
             patch("app.api.routers.commercial_estimator._ecw_practice_config", return_value={}), \
             patch("app.api.routers.commercial_estimator.ecw_backend.fetch_saved_eligibility", AsyncMock(return_value=saved_ecw)), \
             patch("app.api.routers.commercial_estimator._read_card_hints", new=AsyncMock(return_value={
                 'status': card_status or ('read' if card_fields else 'not_found'), 'fields': card_fields or {},
                 'count': 1 if card_fields else 0}), create=True), \
             patch("app.api.routers.commercial_estimator.cpt_suggester.suggest_preliminary_cpt_codes", return_value={"groups": [
                 {"id": "nerve", "label": "Nerve test", "category": "nerve", "selection_mode": "single",
                  "codes": [{"code": "95908", "reason": "Planned NCS"}]},
                 {"id": "muscle", "label": "Needle EMG", "category": "muscle", "selection_mode": "multiple",
                  "codes": [{"code": "95886", "reason": "Planned EMG"}]}] if cash_package else [], "notes": []}) as preliminary_suggestions, \
             patch("app.api.routers.commercial_estimator.stedi_payers.search_payer", new=AsyncMock(return_value=None if payer_missing else {"stediId": aetna_payer_id or "QDTRP", "displayName": "Aetna" if aetna_payer_id else "Blue Cross and Blue Shield of Texas", 'transactionSupport': {'eligibilityCheck': 'ENROLLMENT_REQUIRED' if enrollment_missing else 'SUPPORTED'}})), \
             patch("app.api.routers.commercial_estimator.stedi_payers.eligibility_enrollment", new=AsyncMock(return_value={'status': 'MISSING', 'reason_code': 'enrollment_missing'})), \
             patch("app.api.routers.commercial_estimator.store.get_cases", return_value=held_cases), \
             patch("app.api.routers.commercial_estimator.store.create_case", return_value=case), \
             patch("app.api.routers.commercial_estimator._save", side_effect=lambda value, *_: value), \
             patch("app.api.routers.commercial_estimator.object_store.enabled", return_value=True), \
             patch("app.api.routers.commercial_estimator.object_store.put_staff_document", return_value="protected-key") as raw_put, \
             ExitStack() as scoped_patches, \
             patch("app.api.routers.commercial_estimator.httpx.AsyncClient", return_value=client), \
             patch.dict("app.api.routers.commercial_estimator.os.environ", {
                 "STEDI_API_KEY": "production-key", "STEDI_EXECUTION_MODE": "commercial_pilot",
                 "STEDI_LIVE_ELIGIBILITY_ENABLED": "true"}):
            if plus_followup:
                scoped_patches.enter_context(patch(
                    'app.api.routers.commercial_flow.commercial_previsit_submit.needs_plus_medical_limits',
                    return_value=True))
            scoped_patches.enter_context(patch("app.api.routers.commercial_estimator.commercial_store.list_connections",
                                               return_value=[connection] if scoped_ecw_contract or combined_emg else []))
            scoped_patches.enter_context(patch("app.api.routers.commercial_estimator._previsit_practice_path",
                                               return_value=(connection, network, profile)))
            scoped_patches.enter_context(patch("app.api.routers.commercial_estimator._network_contract_evidence",
                                               return_value={'document_id': 'synthetic-contract'}))
            scoped_patches.enter_context(patch("app.api.routers.commercial_estimator.commercial_store.matching_rates",
                                               return_value=[{'code': code, 'allowed_cents': amount,
                                                   'source_reference': 'Synthetic contract'}
                                                   for code, amount in [('95909', 12644), ('95886', 8918), ('99213', 7615)]]
                                               if combined_emg else []))
            setting = {'telehealth_pos': '10', 'telehealth_modality': 'audio_video'} if telehealth else {}
            from fastapi import BackgroundTasks
            background = BackgroundTasks() if scheduled_check else None
            result = await previsit_estimate(PrevisitInput(appointment_id="visit-1", refresh_benefits=refresh if too_early else False, **setting), MagicMock(), background)
            if scheduled_check and empty_coverage:
                self.assertEqual(result['payment_mode'], 'insurance')
                self.assertEqual(case['previsit_discovery']['request_state'], 'pending')
                self.assertTrue(case['previsit_discovery']['recovery_requested'])
                self.assertEqual(case['previsit_context']['source']['scheduled_coverage'], True)
                self.assertEqual(len(background.tasks), 1)
                case['previsit_discovery'].update(request_state='complete', exhausted=True, outcome='no_match')
                self.assertEqual(_previsit_result(case, 'clinic')['payment_mode'], 'insurance')
                client.post.assert_not_awaited()
                return
            if payer_correction:
                original, fresh = [call.kwargs['json'] for call in client.post.await_args_list]
                self.assertEqual(original['subscriber']['name']['person']['lastName'], 'Example')
                self.assertEqual(fresh['subscriber']['name']['person']['lastName'], 'Example Smith')
                self.assertEqual(fresh['encounter'], original['encounter'])
                self.assertEqual(result['response_reference'], 'confirmed')
                self.assertTrue(result['benefits']['active'])
                self.assertEqual(result['identity_correction']['fields'], ['subscriber.lastName'])
                self.assertEqual(inputs['patient']['patient_last_name'], 'Example')
                with patch('app.api.routers.commercial_estimator.object_store.verified_json', return_value=corrected), \
                     patch('app.api.routers.commercial_estimator.object_store.get_object_bytes',
                           return_value=json.dumps(corrected).encode()):
                    saved = await previsit_estimate(PrevisitInput(appointment_id='visit-1'), MagicMock())
                self.assertEqual(saved['response_reference'], 'confirmed')
                self.assertEqual(client.post.await_count, 2)
                return
            if card_payer_match:
                self.assertTrue(result['card_check']['payer_response_match'])
                self.assertEqual(result['card_check']['status'], 'matched')
                self.assertIsNone(result['collection_guidance']['amount_cents'])
                return
            if aetna_payer_id:
                sent = client.post.await_args.kwargs['json']
                self.assertEqual([row['value'] for row in sent['encounter']['services']], ['98'])
                self.assertEqual(sent['encounter']['dates']['service']['start'], service_date)
                self.assertEqual(result['requested_service_types'], ['98'])
                return
            if cash_package:
                with patch('app.api.routers.commercial_estimator.store.get_case', return_value=case):
                    with self.assertRaises(HTTPException) as invalid:
                        await update_visit_review('case-1', VisitReviewInput(
                            context_token=result['context_token'], revision=0,
                            cash_selection='named:onehand'), MagicMock())
                self.assertEqual(invalid.exception.status_code, 422)
                selected = [row['id'] for row in result['available_codes'] if row['code'] in {'95908', '95886'}]
                self.assertEqual(len(selected), 2)
                case['previsit_context']['result']['selected_ids'] = selected
                case['previsit_context']['result']['price_range'] = {'mode': 'services', 'lines': [
                    row for row in result['available_codes'] if row['id'] in selected]}
                with patch('app.api.routers.commercial_estimator.store.get_case', return_value=case):
                    edited = await update_visit_review('case-1', VisitReviewInput(
                        context_token=result['context_token'], revision=0, cash_selection='named:onehand'), MagicMock())
                self.assertEqual([row['code'] for row in edited['price_range']['lines']], ['95908', '95886'])
                self.assertEqual(edited['cash_quote']['min_cents'], 50000)
                self.assertEqual(edited['collection_guidance']['amount_cents'], 50000)
                return
            if telehealth:
                self.assertEqual(client.post.await_args_list[0].kwargs['json']['encounter']['placeOfService'], {'code': '10'})
                self.assertEqual(result['telehealth'], {'place_of_service': '10', 'modality': 'audio_video'})
                self.assertEqual(case['previsit_context']['inputs']['place_of_service'], '10')
                self.assertEqual(case['previsit_context']['inputs']['telehealth_modality'], 'audio_video')
                from copy import deepcopy
                stored = deepcopy(case)
                fresh_inputs, fresh_source = deepcopy(inputs), deepcopy(source)
                fresh_inputs['place_of_service'] = '11'
                fresh_inputs.pop('telehealth_modality')
                fresh_source.pop('_telehealth_base_token')
                fresh_source.pop('_telehealth_confirmed_at')
                session['intake']['workflows'] = {'saved': 'case-1'}
                scoped_patches.enter_context(patch('app.api.routers.commercial_estimator.ecw_backend.fetch_inputs',
                    new=AsyncMock(return_value=(fresh_inputs, [], fresh_source))))
                scoped_patches.enter_context(patch('app.api.routers.commercial_estimator.store.get_cases', return_value=[stored]))
                scoped_patches.enter_context(patch('app.api.routers.commercial_estimator.store.create_case', return_value=stored))
                scoped_patches.enter_context(patch('app.api.routers.commercial_estimator.object_store.get_object_bytes',
                    return_value=json.dumps(success_response.json()).encode()))
                reopened = await previsit_estimate(PrevisitInput(appointment_id='visit-1'), MagicMock())
                self.assertEqual(reopened['telehealth'], result['telehealth'])
                self.assertEqual(client.post.await_count, 1)
                legacy = deepcopy(stored)
                legacy['previsit_context']['inputs']['place_of_service'] = '11'
                legacy['previsit_context']['inputs'].pop('telehealth_modality')
                legacy['previsit_context']['result']['collection_guidance']['amount_cents'] = 0
                legacy['previsit_context']['result']['price_range']['complete'] = True
                projected = _previsit_result(legacy)
                self.assertIsNone(projected['collection_guidance']['amount_cents'])
                self.assertFalse(projected['price_range']['complete'])
                return
            if combined_emg:
                self.assertEqual(client.post.await_count, 2)
                self.assertEqual([[row['value'] for row in call.kwargs['json']['encounter']['services']]
                                  for call in client.post.await_args_list], [['98'], ['73']])
                self.assertEqual(case['previsit']['request_state'], 'partial' if secondary_mismatch else 'complete')
                self.assertEqual(result['requested_service_types'], ['98', '73'])
                saved_raw = [json.loads(call.args[3]) for call in raw_put.call_args_list
                             if call.args[2] == 'previsit-stedi-271.json']
                self.assertEqual(len(saved_raw), 1)
                if secondary_mismatch:
                    self.assertNotIn('_service_payloads', saved_raw[0])
                    self.assertIsNone(result['collection_guidance']['amount_cents'])
                    cached = await previsit_estimate(PrevisitInput(appointment_id='visit-1'), MagicMock())
                    self.assertEqual(client.post.await_count, 2)
                    self.assertIsNone(cached['collection_guidance']['amount_cents'])
                    with patch('app.api.routers.commercial_estimator.store.get_case', return_value=case), \
                         patch('app.api.routers.commercial_estimator.object_store.get_object_bytes',
                               return_value=json.dumps(response).encode()):
                        edited = await update_visit_review('case-1', VisitReviewInput(
                            context_token=result['context_token'], revision=0,
                            separate_em_planned=True), MagicMock())
                    self.assertIsNone(edited['collection_guidance']['amount_cents'])
                else:
                    self.assertIn('73', saved_raw[0]['_service_payloads'])
                    self.assertEqual([row['code'] for row in result['codes']], ['95909', '95886', '99213'])
                    self.assertEqual(result['collection_guidance']['amount_cents'], 0)
                    case['visit_review']['selected_ids'] = [row['id'] for row in result['codes'] if row['code'] != '99213']
                    with patch('app.api.routers.commercial_estimator.store.get_case', return_value=case), \
                         patch('app.api.routers.commercial_estimator.object_store.get_object_bytes',
                               return_value=json.dumps(saved_raw[0]).encode()), \
                         patch('app.api.routers.commercial_flow.commercial_review_routes.check_cpt_authorization',
                               new=AsyncMock(return_value=case)):
                        edited = await update_visit_review('case-1', VisitReviewInput(
                            context_token=result['context_token'], revision=0,
                            separate_em_planned=True), MagicMock())
                    self.assertEqual([row['code'] for row in edited['codes']], ['95909', '95886', '99213'])
                    self.assertEqual(len(edited['selected_ids']), 3)
                    case['previsit_context']['result'].pop('established_for_planning', None)
                    self.assertTrue(_previsit_result(case, 'clinic')['established_for_planning'])
                return
            if plus_followup:
                self.assertEqual([[row['value'] for row in call.kwargs['json']['encounter']['services']]
                                  for call in client.post.await_args_list], [['98'], ['30']])
                self.assertEqual(case['previsit']['request_state'], 'complete')
                self.assertEqual(result['requested_service_types'], ['98', '30'])
                self.assertTrue(any('payer code 62' in note and 'copay remains provisional' in note
                    for note in result['benefits']['normalization_notes']))
                return
            if visit_type == 'established':
                preliminary_suggestions.assert_called_once()
                self.assertIn('Patient visit status from eCW: established', preliminary_suggestions.call_args.args[0])
                self.assertEqual([row['code'] for row in result['codes']], ['99213'])
                self.assertEqual(result['selected_ids'], [next(row['id'] for row in result['available_codes'] if row['code'] == '99213')])
                self.assertEqual(result['service_selection_status'], 'preview')
                self.assertEqual([row['code'] for row in result['price_range']['lines']], ['99213'])
                self.assertEqual(client.post.await_count, 1)
                return
            if expect_preliminary:
                preliminary_suggestions.assert_called_once()
                self.assertIn('Patient visit status from eCW: new', preliminary_suggestions.call_args.args[0])
            if emg_review:
                self.assertEqual(result['service_selection_status'], 'preview')
                self.assertEqual(result['selected_service_count'], 1)
                self.assertEqual(result['provisional_scenario']['kind'], 'ncs_study_count')
                self.assertEqual(result['price_range']['mode'], 'alternatives')
                self.assertEqual([row['code'] for row in result['codes']],
                                 [str(code) for code in range(95907, 95914)])
                self.assertEqual([row['code'] for row in result['price_range']['lines']],
                                 [str(code) for code in range(95907, 95914)])
                self.assertFalse(any(row['code'] in {'95885', '95886'} for row in result['codes']))
                self.assertIsNone(result['collection_guidance']['amount_cents'])
                if cash_office:
                    office = next(row['id'] for row in result['available_codes'] if row['code'] == '99204')
                    self.assertEqual(office, 'cash:99204')
                    with patch('app.api.routers.commercial_estimator.store.get_case', return_value=case), \
                         patch('app.api.routers.commercial_estimator.object_store.get_object_bytes',
                               return_value=json.dumps(success_response.json()).encode()):
                        office_only = await update_visit_review('case-1', VisitReviewInput(
                            context_token=result['context_token'], revision=0,
                            selected_ids=[office], confirmed_units={office: 1},
                            emg_required=False), MagicMock())
                    self.assertEqual([row['code'] for row in office_only['codes']], ['99204'])
                    self.assertEqual(office_only['selected_ids'], ['99204:2'])
                    self.assertEqual(case['visit_review']['selected_ids'], ['99204:2'])
                    self.assertEqual(case['visit_review']['confirmed_units'], {'99204:2': 1})
                    return
                with patch('app.api.routers.commercial_estimator.store.get_case', return_value=case), \
                     patch('app.api.routers.commercial_estimator.object_store.get_object_bytes', return_value=json.dumps(success_response.json()).encode()):
                    cleared = await update_visit_review('case-1', VisitReviewInput(
                        context_token=result['context_token'], revision=0, selected_ids=[]), MagicMock())
                self.assertEqual(cleared['codes'], [])
                self.assertEqual(cleared['selected_service_count'], 0)
                self.assertNotIn('provisional_scenario', cleared)
                return
            if scheduled_code and not empty_coverage:
                self.assertEqual(result['service_selection_status'], 'preview')
                self.assertEqual(result['selected_ids'], ['documented-service'])
                self.assertEqual([row['code'] for row in result['codes']], [scheduled_code])
                self.assertEqual([row['id'] for row in result['codes']], result['selected_ids'])
                self.assertEqual([row['code'] for row in result['price_range']['lines']], [scheduled_code])
                self.assertIsNone(result['collection_guidance']['amount_cents'])
                with patch('app.api.routers.commercial_estimator.store.get_case', return_value=case), \
                     patch('app.api.routers.commercial_estimator.object_store.get_object_bytes', return_value=json.dumps(success_response.json()).encode()):
                    cleared = await update_visit_review('case-1', VisitReviewInput(
                        context_token=result['context_token'], revision=0, selected_ids=[]), MagicMock())
                self.assertEqual(cleared['selected_ids'], [])
                self.assertEqual(cleared['codes'], [])
                self.assertEqual(cleared['price_range']['lines'], [])
                self.assertIsNone(cleared['collection_guidance']['amount_cents'])
                office = next(row['id'] for row in cleared['available_codes'] if row['code'] == '99204')
                with patch('app.api.routers.commercial_estimator.store.get_case', return_value=case), \
                     patch('app.api.routers.commercial_estimator.object_store.get_object_bytes', return_value=json.dumps(success_response.json()).encode()):
                    office_only = await update_visit_review('case-1', VisitReviewInput(
                        context_token=result['context_token'], revision=cleared['revision'],
                        selected_ids=[office], emg_required=False), MagicMock())
                self.assertEqual([row['code'] for row in office_only['codes']], ['99204'])
                self.assertEqual([row['code'] for row in office_only['price_range']['lines']], ['99204'])
                self.assertEqual(office_only['service_plan']['kind'], 'office')
                self.assertEqual(office_only['service_selection_status'], 'approved')
                return
            if card_conflict:
                self.assertEqual(result['card_check']['status'], 'conflict')
                client.post.assert_awaited()
                self.assertEqual(client.post.await_args.kwargs['json']['subscriber']['memberId'], 'M123')
                if two_coverages:
                    self.assertTrue(result['card_check']['independent_ecw_check'])
                    self.assertIsNone(result['collection_guidance']['amount_cents'])
                    self.assertEqual(result['collection_guidance']['status'], 'action_required')
                    self.assertIsNone(result['encounter_summary']['collect_today_cents'])
                return
            if card_status == 'multiple_cards':
                self.assertEqual(result['card_check']['status'], 'multiple_cards')
                self.assertEqual(result['eligibility_failure']['kind'], 'multiple_cards')
                self.assertIsNone(result['encounter_summary']['collect_today_cents'])
                client.post.assert_not_awaited()
                return
            if card_fields:
                self.assertEqual(result['card_check']['status'], 'filled_missing')
                sent = client.post.await_args.kwargs['json']
                self.assertEqual(sent['subscriber']['memberId'], 'CARD-123')
                self.assertEqual(sent['subscriber']['additionalInformation']['groupNumber'], 'GROUP-9')
                self.assertEqual(result['insurance_details']['member_source'], 'card_ocr')
                return
            if ecw_saved and not ecw_incomplete:
                self.assertEqual(result['collection_guidance']['amount_cents'], 4000)
                self.assertEqual(result['collection_guidance']['basis'], 'office_copay')
                self.assertEqual(result['service_selection_status'], 'preview')
                self.assertEqual(result['selected_ids'], [])
                self.assertEqual(result['benefit_source'], 'eCW saved eligibility')
                self.assertNotIn('_response', result['ecw_saved_eligibility'])
                self.assertIn('no Stedi check', result['eligibility_reconciliation']['message'])
                from app.insurance import ecw_benefits
                raw = json.dumps(ecw_benefits.payload(saved_ecw, source, inputs)).encode()
                with patch('app.api.routers.commercial_estimator.store.get_case', return_value=case), \
                     patch('app.api.routers.commercial_estimator.object_store.get_object_bytes', return_value=raw):
                    edited = await update_visit_review('case-1', VisitReviewInput(
                        context_token=result['context_token'], revision=0, selected_ids=[next(row['id'] for row in result['available_codes'] if row['code'] == '99204')]), MagicMock())
                self.assertEqual(edited['collection_guidance']['amount_cents'], 4000)
                self.assertEqual(edited['service_selection_status'], 'approved')
                self.assertEqual(edited['benefit_source'], 'eCW saved eligibility')
                client.post.assert_not_awaited()
                return
            if enrollment_missing:
                self.assertEqual(result['eligibility_failure']['kind'], 'provider_enrollment')
                self.assertEqual(result['collection_guidance']['amount_cents'], 0 if billing_note else None)
                if billing_note:
                    self.assertEqual(result['collection_guidance']['basis'], 'ecw_billing_note')
                self.assertEqual(case['previsit']['request_state'], 'not_requested')
                client.post.assert_not_awaited()
                return
            if too_early:
                self.assertEqual(result['eligibility_timing']['status'], 'too_early')
                self.assertEqual(result['collection_guidance']['status'], 'too_early')
                self.assertIsNone(result['collection_guidance']['amount_cents'])
                self.assertEqual(result['eligibility_timing']['appointment_date'], service_date)
                client.post.assert_not_awaited()
                return
            if newer_ecw:
                saved = {'status': 'verified_inactive', 'active': False, 'checked_at': datetime.now(timezone.utc).isoformat()}
                with patch('app.api.routers.commercial_estimator.ecw_backend.fetch_saved_eligibility', AsyncMock(return_value=saved)):
                    refreshed = await previsit_estimate(PrevisitInput(appointment_id='visit-1'), MagicMock())
                self.assertEqual(client.post.await_count, 2)
                self.assertFalse(refreshed['eligibility_reconciliation']['requires_review'])
                self.assertIn('newer Stedi', refreshed['eligibility_reconciliation']['message'])
                self.assertEqual(refreshed['price_range']['mode'], 'alternatives')
                self.assertEqual(refreshed['selected_ids'], [])
                return
            if empty_coverage:
                if empty_office:
                    self.assertEqual(result['payment_mode'], 'cash')
                    self.assertEqual(result['collection_guidance']['amount_cents'], 25000)
                    stored = case['previsit_context']['result']
                    stored.update(payment_mode='insurance', collection_guidance={})
                    stored.pop('cash_quote', None)
                    stored.pop('cash_schedule', None)
                    stored['price_range'].update(cash_complete=False, cash_min_cents=None, cash_max_cents=None)
                    reopened = _previsit_result(case, 'clinic')
                    self.assertEqual(reopened['payment_mode'], 'cash')
                    self.assertEqual(reopened['cash_quote']['min_cents'], 25000)
                    self.assertEqual(reopened['collection_guidance']['amount_cents'], 25000)
                    self.assertEqual(case['previsit_context']['result']['payment_mode'], 'insurance')
                    case['visit_review']['payment_mode'] = 'insurance'
                    self.assertEqual(_previsit_result(case, 'clinic')['payment_mode'], 'insurance')
                    case['visit_review'].pop('payment_mode')
                    self.cash_current.return_value = None
                    unpriced = _previsit_result(case, 'clinic')
                    self.assertEqual(unpriced['payment_mode'], 'cash')
                    self.assertFalse(unpriced['price_range']['cash_complete'])
                    self.assertNotIn('cash_quote', unpriced)
                    client.post.assert_not_awaited()
                    return
                self.assertEqual(result['payment_mode'], 'cash')
                self.assertEqual(result['cash_quote']['min_cents'], 130000)
                self.assertEqual(result['collection_guidance']['amount_cents'], 130000)
                self.assertEqual(result['cash_quote']['selection'], 'named:full-study')
                self.assertEqual(result['cash_quote']['selection_source'], 'appointment_scope')
                self.assertEqual(result['selected_ids'], ['documented-service-0', 'documented-service-1'] if scheduled_code else [])
                client.post.assert_not_awaited()
                return
            if self_pay or billing_note == 'Self Pay':
                self.assertEqual(result['payment_mode'], 'cash')
                client.post.assert_not_awaited()
                return
            if payer_missing:
                self.assertEqual(result['insurance_details']['member_id'], 'M123')
                self.assertTrue(result['context_token'])
                self.assertEqual([row['code'] for row in result['codes']], ['99202', '99203', '99204', '99205'])
                self.assertTrue(result['available_codes'])
                selected = next(row['id'] for row in result['available_codes'] if row['code'] == '99204')
                with patch('app.api.routers.commercial_estimator.store.get_case', return_value=case), \
                     patch('app.api.routers.commercial_estimator.object_store.get_object_bytes') as raw:
                    edited = await update_visit_review('case-1', VisitReviewInput(
                        context_token=result['context_token'], revision=0, selected_ids=[selected]), MagicMock())
                    self.assertEqual([row['code'] for row in edited['codes']], ['99204'])
                    self.assertTrue(edited['issues'])
                    self.assertIsNone(edited['benefits']['active'])
                    raw.assert_not_called()
                client.post.assert_not_awaited()
                return
            if reject:
                self.assertEqual(result['eligibility_error'], 'eligibility_rejected' if isinstance(reject, dict) else 'request_validation')
                self.assertIsNone(result['benefits']['active'])
                self.assertEqual(result['plan'], 'CI')
                self.assertEqual(len(result['price_range']['lines']), 4)
                self.assertIn('context_token', result)  # anticipated services remain editable
                self.assertEqual(case['previsit']['request_state'], 'rejected')
                self.assertEqual(client.post.await_count, 1)
                self.assertNotIn('patient_max_cents', result['price_range'])
                self.assertNotIn('private response text', json.dumps(result))
                if isinstance(reject, dict):
                    if result['eligibility_failure']['codes'] == ['62']:
                        await self._check_scheduled_refresh(session, case, inputs, client, success_response, result)
                        return
                    self.assertEqual(result['eligibility_failure']['codes'], ['72'])
                    self.assertIn('Correct the policy in eCW', result['eligibility_failure']['action'])
                    self.assertTrue(result['eligibility_failure']['attempted_at'])
                    cached = await previsit_estimate(PrevisitInput(appointment_id='visit-1'), MagicMock())
                    self.assertEqual(client.post.await_count, 1)
                    self.assertEqual(cached['eligibility_failure'], result['eligibility_failure'])
                    if refresh:
                        client.post.return_value = success_response
                        checked = await previsit_estimate(PrevisitInput(appointment_id='visit-1', refresh_benefits=True), MagicMock())
                        self.assertEqual(client.post.await_count, 2)
                        self.assertTrue(checked['benefits']['active'])
                        self.assertNotIn('eligibility_failure', checked)
                else:
                    self.assertIn('not an inactive-coverage result', ' '.join(result['issues']))
                if case['previsit']['request_state'] == 'rejected':
                    case.pop('previsit_raw_object_key', None)
                    hold_date = date.today() + timedelta(days=1)
                    with patch('app.api.routers.commercial_estimator.store.get_case', return_value=case), \
                         patch('app.api.routers.commercial_estimator.object_store.get_object_bytes') as raw:
                        held = await update_visit_review('case-1', VisitReviewInput(
                            context_token=result['context_token'], revision=0,
                            insurance_check_from=hold_date), MagicMock())
                        self.assertEqual(held['eligibility_timing']['check_from'], hold_date.isoformat())
                        self.assertIsNone(held['benefits']['active'])
                        raw.assert_not_called()
                        self.assertEqual(client.post.await_count, 1)
                return
            case["previsit"]["benefits"] = {"requires_review": False, "network_status": "in_network"}
            with patch("app.api.routers.commercial_estimator.object_store.get_object_bytes",
                       return_value=json.dumps(success_response.json()).encode()):
                cached = await previsit_estimate(PrevisitInput(appointment_id="visit-1"), MagicMock())
            self.assertTrue(cached["benefits"]["review_reasons"])
            self.assertTrue(cached["benefits"]["requires_review"])
            self.assertEqual(cached["benefits"]["network_status"], "unknown")
            with patch("app.api.routers.commercial_estimator.object_store.get_object_bytes", side_effect=RuntimeError("unavailable")):
                unavailable = await previsit_estimate(PrevisitInput(appointment_id="visit-1"), MagicMock())
            self.assertTrue(unavailable["benefits"]["requires_review"])
            self.assertTrue(any('protected saved payer response could not be reopened' in item
                                for item in unavailable['issues']))
            self.assertTrue(unavailable['benefits']['historical_only'])
            self.assertTrue(any(error['kind'] == 'saved_raw_unavailable'
                                for error in unavailable['benefits']['source_errors']))
            self.assertIsNone(unavailable['collection_guidance']['amount_cents'])
            self.assertEqual(client.post.await_count, 2 if retry_basic else 1)
            if refresh:
                case['previsit_discovery'] = {'request_state': 'complete', 'outcome': 'no_match'}
                client.post.return_value = httpx.Response(200, json={**success_response.json(), 'id': 'eligibility-2'})
                with patch('app.api.routers.commercial_estimator.object_store.get_object_bytes') as raw:
                    checked = await previsit_estimate(PrevisitInput(appointment_id='visit-1', refresh_benefits=True), MagicMock())
                raw.assert_not_called()
                self.assertEqual(client.post.await_count, 2)
                self.assertEqual(checked['check_id'], result['check_id'])
                self.assertEqual(checked['response_reference'], 'eligibility-2')
                self.assertNotIn('recovery', checked)
                for state in ('pending', 'indeterminate'):
                    case['previsit']['request_state'] = state
                    await previsit_estimate(PrevisitInput(appointment_id='visit-1', refresh_benefits=True), MagicMock())
                    self.assertEqual(client.post.await_count, 2)
                case['previsit']['request_state'] = 'complete'
        self.assertEqual([row["code"] for row in result["codes"]], ["99202", "99203", "99204", "99205"])
        self.assertTrue(result["benefits"]["active"])
        self.assertNotIn("patient_min_cents", result["price_range"])
        self.assertEqual(result['encounter_summary']['collect_today_cents'], result['collection_guidance']['amount_cents'])
        self.assertIsNone(result['encounter_summary']['estimated_total_patient_min_cents'])
        self.assertEqual([row['code'] for row in result['requirement_evidence']['procedures']],
                         ['99202', '99203', '99204', '99205'])
        sent = client.post.await_args.kwargs["json"]
        self.assertEqual(sent["encounter"]["services"], [{"system": "STC", "value": "98"}])
        if pos:
            self.assertEqual(sent['encounter']['placeOfService'], {'code': pos})
        self.assertEqual(sent["encounter"]["dates"], {"service": {"start": service_date}})
        self.assertNotIn("procedure", str(sent["encounter"]).lower())
        self.assertEqual(case["previsit"]["request_state"], "complete")
        if retry_basic:
            self.assertEqual(client.post.await_count, 2)
            enriched, basic = [call.kwargs['json'] for call in client.post.await_args_list]
            self.assertEqual(enriched['subscriber']['address']['addressLine1'], '1 Main St')
            self.assertEqual(enriched['subscriber']['gender'], 'FEMALE')
            self.assertNotIn('additionalInformation', basic['subscriber'])
            self.assertNotIn('address', basic['subscriber'])

    def test_member_identity_check_is_shared_by_fresh_and_cached_responses(self):
        benefits = _previsit_benefits({"subscriber": {"memberId": "different"}},
                                     {"member_id": "expected", "active_coverages": 1})
        self.assertTrue(benefits["requires_review"])
        self.assertIn("The payer response lacks the patient name or member ID needed for this estimate.", benefits["review_reasons"])

    async def test_missing_policy_enters_discovery_with_the_ecw_provider(self):
        session = {'practice_id': 'clinic', 'staff': {'practice_name': 'Clinic'}, 'intake': {'patient': {'given_name': 'Pat', 'family_name': 'Example', 'birth_date': '1980-01-01'}, 'fields': {}}}
        inputs = {'service_date': date.today().isoformat(), 'lines': [], 'patient': {}, 'subscriber': {}, 'rendering_provider': {'npi': '1234567890'}}
        source = {'appointment_id': 'visit', 'active_coverages': 0, 'rendering_provider': {'npi': '1234567890', 'first_name': 'Ada', 'last_name': 'Clinician'}}
        with patch('app.api.routers.commercial_estimator._session', AsyncMock(return_value=session)), \
             patch('app.api.routers.commercial_estimator.ecw_backend.configured', return_value=True), \
             patch('app.api.routers.commercial_estimator.ecw_backend.fetch_inputs', AsyncMock(return_value=(inputs, [], source))), \
             patch('app.api.routers.commercial_estimator._ecw_practice_config', return_value={}), \
             patch('app.api.routers.commercial_estimator._read_card_hints', AsyncMock(return_value={'status': 'not_found', 'fields': {}})), \
             patch('app.api.routers.commercial_estimator.object_store.enabled', return_value=True), \
             patch('app.api.routers.commercial_estimator._begin_coverage_discovery', AsyncMock(return_value={'recovery': 'started'})) as discovery, \
             patch.dict('app.api.routers.commercial_estimator.os.environ', {'STEDI_API_KEY': 'test', 'STEDI_EXECUTION_MODE': 'commercial_pilot', 'STEDI_LIVE_ELIGIBILITY_ENABLED': 'true'}):
            result = await previsit_estimate(PrevisitInput(appointment_id='visit'), MagicMock())
        self.assertEqual(result, {'recovery': 'started'})
        self.assertEqual(discovery.await_args.args[4]['rendering_npi'], '1234567890')
        self.assertEqual(discovery.await_args.args[4]['rendering_first'], 'Ada')

    async def test_group_conflict_enters_discovery_with_the_ecw_provider(self):
        session = {'practice_id': 'clinic', 'staff': {'practice_name': 'Clinic'},
                   'intake': {'patient': {'given_name': 'Pat', 'family_name': 'Example',
                                         'birth_date': '1980-01-01'}, 'fields': {}}}
        inputs = {'service_date': date.today().isoformat(), 'lines': [],
                  'patient': {}, 'subscriber': {},
                  'rendering_provider': {'npi': '1234567890'}}
        source = {'appointment_id': 'visit', 'active_coverages': 1,
                  'rendering_provider': {'npi': '1234567890',
                                         'first_name': 'Ada', 'last_name': 'Clinician'}}
        check = {'status': 'conflict', 'conflicts': ['group_number'],
                 'alternative_supported': True, 'group_only_alternative': True}
        with patch('app.api.routers.commercial_estimator._session', AsyncMock(return_value=session)), \
             patch('app.api.routers.commercial_estimator.ecw_backend.configured', return_value=True), \
             patch('app.api.routers.commercial_estimator.ecw_backend.fetch_inputs', AsyncMock(return_value=(inputs, [], source))), \
             patch('app.api.routers.commercial_estimator._ecw_practice_config', return_value={}), \
             patch('app.api.routers.commercial_estimator._read_card_hints', AsyncMock(return_value={'status': 'read', 'count': 1, 'fields': {}})), \
             patch('app.api.routers.commercial_estimator._compare_card_hints', return_value=check), \
             patch('app.api.routers.commercial_estimator._begin_coverage_discovery', AsyncMock(return_value={'recovery': 'started'})) as discovery:
            result = await previsit_estimate(PrevisitInput(appointment_id='visit'), MagicMock())
        self.assertEqual(result, {'recovery': 'started'})
        self.assertEqual(discovery.await_args.args[4]['rendering_npi'], '1234567890')
        self.assertEqual(discovery.await_args.args[4]['rendering_first'], 'Ada')
