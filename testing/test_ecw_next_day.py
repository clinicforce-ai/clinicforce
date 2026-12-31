"""Synthetic next-day intake boundaries; no eCW, payer or patient data."""

import asyncio
import os
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from app.core import ecw_next_day_store, patient_store, staff_store
from app.insurance import ecw_backend
from app.jobs import booked_coverage, ecw_next_day, payer_date_window


DAY = '2026-12-17'


@pytest.fixture(autouse=True)
def clinic_timezone(monkeypatch):
    monkeypatch.setenv('COMMERCIAL_PRACTICE_TIMEZONE', 'America/Denver')


def visit(identifier, patient='ecw-1', location='office-1'):
    return {'id': identifier, 'patient_id': patient, 'date': DAY,
            'start': f'{DAY}T09:00:00-05:00', 'status': 'planned', 'location_ids': [location]}


def test_roster_reads_all_pages_and_direct_patient_reference():
    pages = []

    def handler(request):
        if request.url.path.endswith('/Encounter'):
            page = int(request.url.params.get('page', '1'))
            pages.append(page)
            rows = [{'resource': {'resourceType': 'Encounter', 'id': f'visit-{page}',
                     'subject': {'reference': f'Patient/ecw-{page}'},
                     'period': {'start': '2026-12-18T01:00:00Z' if page == 12
                                else f'{DAY}T09:00:00-05:00'}, 'status': 'planned',
                     'location': [{'location': {'reference': 'Location/office-1'}}]}}]
            if page == 1:
                rows.append({'resource': {'resourceType': 'Encounter', 'id': 'cancelled',
                    'subject': {'reference': 'Patient/ecw-1'},
                    'period': {'start': f'{DAY}T10:00:00-05:00'}, 'status': 'cancelled'}})
                rows.append({'resource': {'resourceType': 'Encounter', 'id': 'outside-local-date',
                    'subject': {'reference': 'Patient/ecw-1'},
                    'period': {'start': f'{DAY}T01:00:00Z'}, 'status': 'planned'}})
            links = [{'relation': 'next', 'url': f'?page={page + 1}'}] if page < 12 else []
            return httpx.Response(200, json={'resourceType': 'Bundle', 'entry': rows, 'link': links})
        if request.url.path.endswith('/Patient/ecw-1'):
            return httpx.Response(200, json={'resourceType': 'Patient', 'id': 'ecw-1',
                'name': [{'given': ['Synthetic'], 'family': 'Test'}], 'birthDate': '1980-01-01'})
        raise AssertionError('Unexpected eCW read')

    async def token(*_args):
        return 'synthetic-token'

    with patch.object(ecw_backend, 'settings', return_value=('synthetic', 'https://ehr.test/fhir')), \
         patch.object(ecw_backend, '_access_token', side_effect=token):
        transport = httpx.MockTransport(handler)
        rows = asyncio.run(ecw_backend.practice_booked_appointments(
            DAY, clinic_timezone='America/Denver', transport=transport))
        patient = asyncio.run(ecw_backend.appointment_patient('ecw-1', transport=transport))
    assert pages == list(range(1, 13))
    assert len(rows) == 12 and rows[0]['location_ids'] == ['office-1']
    assert all(row['id'] not in {'cancelled', 'outside-local-date'} for row in rows)
    assert patient['id'] == 'ecw-1' and patient['birth_date'] == '1980-01-01'


def test_direct_patient_read_rejects_mismatched_identity():
    def handler(_request):
        return httpx.Response(200, json={'resourceType': 'Patient', 'id': 'different',
            'name': [{'given': ['Synthetic'], 'family': 'Test'}], 'birthDate': '1980-01-01'})

    with patch.object(ecw_backend, 'settings', return_value=('synthetic', 'https://ehr.test/fhir')), \
         patch.object(ecw_backend, '_access_token', new=AsyncMock(return_value='synthetic-token')):
        with pytest.raises(ecw_backend.EcwBackendError):
            asyncio.run(ecw_backend.appointment_patient('ecw-1', transport=httpx.MockTransport(handler)))


def test_sunday_target_skips_and_uses_clinic_timezone(monkeypatch):
    monkeypatch.setattr(ecw_next_day, '_config', lambda: (_ for _ in ()).throw(AssertionError('Sunday must not configure providers')))
    monkeypatch.setattr(ecw_backend, 'practice_booked_appointments', AsyncMock(side_effect=AssertionError('Sunday must not query eCW')))
    assert ecw_next_day.target_day('2026-12-21', 'America/Denver') == date(2026, 12, 21)
    assert asyncio.run(ecw_next_day.run('2026-12-20'))['result'] == 'closed_sunday'


def test_unconfigured_clinic_timezone_fails_closed(monkeypatch):
    monkeypatch.delenv('COMMERCIAL_PRACTICE_TIMEZONE')
    with pytest.raises(ValueError, match='clinic timezone'):
        asyncio.run(ecw_next_day.run(DAY, dry_run=True))


def test_dry_run_discovers_without_patient_writes_or_paid_calls(monkeypatch):
    monkeypatch.setattr(ecw_next_day, '_config', lambda: ('clinic', 'https://ehr.test/fhir', {'office-1'}, 'America/New_York'))
    monkeypatch.setattr(ecw_backend, 'practice_booked_appointments', AsyncMock(return_value=[visit('a'), visit('b', location='other')]))
    monkeypatch.setattr(ecw_backend, 'appointment_patient', AsyncMock(side_effect=AssertionError('dry run read Patient')))
    monkeypatch.setattr(ecw_next_day_store, 'import_visit', lambda *_: (_ for _ in ()).throw(AssertionError('dry run writes')))
    summary = asyncio.run(ecw_next_day.run(DAY, dry_run=True))
    assert summary['result'] == 'dry_run_complete'
    assert (summary['discovered'], summary['visits_synchronized'], summary['outside_clinic']) == (2, 1, 1)


def test_imports_new_and_returning_visits_once_and_isolates_failure(monkeypatch):
    monkeypatch.setattr(ecw_next_day, '_config', lambda: ('clinic', 'https://ehr.test/fhir', {'office-1'}, 'America/New_York'))
    rows = [visit('new', 'ecw-new'), visit('return-1', 'ecw-return'),
            visit('return-2', 'ecw-return'), visit('failed', 'ecw-failed')]
    monkeypatch.setattr(ecw_backend, 'practice_booked_appointments', AsyncMock(return_value=rows))

    async def patient(identifier):
        if identifier == 'ecw-failed':
            raise ecw_backend.EcwBackendError('synthetic failure')
        return {'id': identifier, 'given_name': 'Synthetic', 'family_name': 'Test', 'birth_date': '1980-01-01'}

    monkeypatch.setattr(ecw_backend, 'appointment_patient', patient)
    imported = []

    def import_row(_practice, _issuer, row, _patient):
        imported.append(row['id'])
        return {'patient_id': row['patient_id'], 'intake_id': 'intake',
                'created': row['id'] == 'new', 'state': 'imported'}

    monkeypatch.setattr(ecw_next_day_store, 'import_visit', import_row)
    monkeypatch.setattr(ecw_next_day_store, 'reconcile_missing', lambda *_: 0)
    states = []
    monkeypatch.setattr(ecw_next_day_store, 'set_visit_state', lambda _p, _i, identifier, state, **kw: states.append((identifier, state, kw)))
    monkeypatch.setattr(ecw_next_day, '_saved_visit', lambda *_: None)
    monkeypatch.setattr(ecw_next_day, '_estimate', AsyncMock(return_value=('estimated', 'case', 1500, None)))

    class Lock:
        def execute(self, *_):
            pass

        def close(self):
            pass

    monkeypatch.setattr(ecw_next_day, '_lock', lambda *_: Lock())
    summary = asyncio.run(ecw_next_day.run(DAY))
    assert imported == ['new', 'return-1', 'return-2']
    assert (summary['new_patients'], summary['reused_patients'], summary['estimated'], summary['failed']) == (1, 1, 3, 1)
    assert summary['result'] == 'partial_failure'
    assert [identifier for identifier, state, _ in states if state == 'estimated'] == imported


def test_date_window_uses_clinic_month_and_rechecks_only_prior_month_failures():
    zone = ZoneInfo('America/Denver')
    row = {'service_date': '2027-01-03', 'attempted_at': '2027-01-01T06:59:59Z'}
    assert not payer_date_window.due(row, date(2026, 12, 31), zone)
    assert payer_date_window.due(row, date(2027, 1, 1), zone)
    assert not payer_date_window.due(row, date(2027, 1, 2), zone)
    assert not payer_date_window.due(row, date(2027, 1, 3), zone)
    assert not payer_date_window.due(row, date(2027, 1, 4), zone)
    for day in (1, 2):
        visit_day = date(2027, 1, day)
        early = {**row, 'service_date': visit_day.isoformat()}
        assert not payer_date_window.due(early, visit_day - timedelta(days=2), zone)
        assert not payer_date_window.due(early, date(2027, 1, 1), zone)
    assert not payer_date_window.due({**row, 'attempted_at': '2027-01-01T07:00:00Z'}, date(2027, 1, 1), zone)
    assert not payer_date_window.due({**row, 'attempted_at': None}, date(2027, 1, 1), zone)


def test_date_window_job_refreshes_each_due_visit_and_dry_run_only_counts(monkeypatch):
    monkeypatch.setenv('STAFF_INTEGRATION_PRACTICE_IDS', 'clinic,clinic')
    monkeypatch.setattr(ecw_backend, 'configured', lambda: True)
    monkeypatch.setattr(ecw_next_day, '_lock', Mock())
    today = datetime(2027, 1, 1, 6, tzinfo=ZoneInfo('America/Denver'))
    monkeypatch.setattr(payer_date_window, 'datetime', Mock(now=Mock(return_value=today),
                                                          fromisoformat=datetime.fromisoformat))
    rows = [{'appointment_id': name, 'service_date': '2027-01-03', 'attempted_at': '2026-12-30T12:00:00Z'}
            for name in ('first', 'second')]
    rows.extend({**rows[0], 'service_date': day} for day in ('2027-01-01', '2027-01-02', '2027-01-04'))
    monkeypatch.setattr(payer_date_window, 'candidates', lambda *_: rows)
    estimate = AsyncMock(side_effect=[RuntimeError('synthetic interruption'), ('estimated', 'case', 1500, None)])
    monkeypatch.setattr(ecw_next_day, '_estimate', estimate)
    assert asyncio.run(payer_date_window.run_rechecks(dry_run=True))['due'] == 2
    estimate.assert_not_awaited()
    summary = asyncio.run(payer_date_window.run_rechecks())
    assert (summary['result'], summary['failed'], summary['estimated']) == ('partial_failure', 1, 1)
    assert [call.kwargs['recheck'] for call in estimate.await_args_list] == rows[:2]


def test_two_day_job_selects_unverified_visits_and_preserves_completed_or_uncertain_checks(monkeypatch):
    zone = ZoneInfo('America/Denver')
    now = datetime(2026, 12, 15, 6, tzinfo=zone)
    monkeypatch.setattr(ecw_next_day, 'datetime', Mock(now=Mock(return_value=now)))
    monkeypatch.setattr(ecw_next_day, '_config', lambda: ('clinic', 'issuer', {'office-1'}, zone.key))
    monkeypatch.setattr(ecw_next_day, '_lock', Mock())
    names = ['new', 'empty', 'date-window', 'rejected', 'active', 'self-pay', 'pending', 'held']
    visits = [visit(name, name) for name in names] + [visit('other', location='outside')]
    roster = AsyncMock(return_value=visits)
    monkeypatch.setattr(ecw_backend, 'practice_booked_appointments', roster)
    monkeypatch.setattr(staff_store, 'linked_ecw_patient_ids', lambda _: {key: [key] for key in names[1:]})
    cases = {}
    for name in names[1:]:
        source = {'appointment_id': name, '_patient_id': name}
        result = {'service_date': DAY, 'payment_mode': 'insurance'}
        cases[name] = {'id': name, 'source_mode': 'commercial_previsit',
                       'previsit_context': {'source': source, 'result': result}, 'previsit': {'request_state': 'rejected'}}
    cases['empty']['previsit_context']['result']['payment_mode'] = 'cash'
    cases['date-window']['previsit_context']['result']['eligibility_failure'] = {
        'codes': ['62'], 'attempted_at': '2026-11-30T14:00:00Z'}
    cases['active']['previsit_context']['result'].update(
        benefits={'active': True, 'service_date_matches': True},
        identity={'match_version': 2, 'status': 'matched', 'binding': 'matched'})
    cases['self-pay']['previsit_context']['result']['payment_mode'] = 'cash'
    cases['self-pay']['previsit_context']['source']['self_pay_recorded'] = True
    cases['pending']['previsit_discovery'] = {'request_state': 'indeterminate'}
    cases['held']['visit_review'] = {'insurance_check_from': DAY}
    monkeypatch.setattr(ecw_next_day.store, 'patient_checks', lambda _, patient: [
        {'case': cases[patient], 'intake_id': 'original'}] if patient in cases else [])
    patient = AsyncMock(side_effect=lambda identifier: {'id': identifier})
    monkeypatch.setattr(ecw_backend, 'appointment_patient', patient)
    imported = Mock(side_effect=lambda _p, _i, row, _patient: {
        'patient_id': row['patient_id'], 'intake_id': 'intake', 'state': 'imported', 'created': False})
    monkeypatch.setattr(ecw_next_day_store, 'import_visit', imported)
    monkeypatch.setattr(ecw_next_day_store, 'reconcile_missing', Mock(return_value=0))
    monkeypatch.setattr(ecw_next_day_store, 'set_visit_state', Mock())
    estimate = AsyncMock(return_value=('estimated', 'case', 1200, 'active'))
    monkeypatch.setattr(ecw_next_day, '_estimate', estimate)
    preview = asyncio.run(ecw_next_day.run(DAY, two_day=True, dry_run=True))
    assert (preview['due'], preview['new_links'], preview['active'], preview['self_pay'],
            preview['manual_review'], preview['outside_clinic']) == (4, 1, 1, 1, 2, 1)
    patient.assert_not_awaited()
    imported.assert_not_called()
    estimate.assert_not_awaited()
    summary = asyncio.run(ecw_next_day.run(two_day=True))
    assert summary['workflows_executed'] == 4
    assert [call.args[2]['id'] for call in estimate.await_args_list] == names[:4]
    assert [call.kwargs['prior'] is None for call in estimate.await_args_list] == [True, False, False, False]
    assert all(call.kwargs['scheduled_coverage'] for call in estimate.await_args_list)
    assert roster.await_args.args[0] == DAY
    with pytest.raises(ValueError):
        asyncio.run(ecw_next_day.run('2026-12-16', two_day=True))


def test_two_day_estimate_does_not_infer_self_pay_from_a_zero_amount():
    case = {'id': 'case', 'previsit_context': {'source': {'coverage_retrieval': {'status': 'empty'}}}}
    result = {'payment_mode': 'cash', 'collection_guidance': {'amount_cents': 0}}
    assert booked_coverage.coverage_status(result, case) == 'unverified'
    assert ecw_next_day._coverage_outcome(case, result) == ('missing_insurance', 'case', None, 'coverage_unverified')


def test_saved_case_deduplicates_paid_work():
    saved_case = {'id': 'case-1', 'created_at': '2026-12-16T12:00:00Z',
        'source_mode': 'commercial_previsit',
        'previsit_context': {'source': {'appointment_id': 'visit-1'}}}
    with patch.object(ecw_next_day.store, 'patient_checks', return_value=[{'case': saved_case}]), \
         patch('app.api.routers.commercial_estimator._previsit_result', return_value={
             'collection_guidance': {'amount_cents': 2500}}):
        assert ecw_next_day._saved_visit('clinic', 'patient', {'id': 'visit-1'}) == ('estimated', 'case-1', 2500, None)
        assert ecw_next_day._saved_visit('clinic', 'patient', {'id': 'visit-2'}) is None


def test_job_uses_existing_previsit_flow_and_waits_for_saved_result():
    completed = []
    intake = {'id': 'intake', 'patient': {'id': 'patient', 'ecw_patient_id': 'ecw-1'},
              'fields': {}, 'updated_at': '2026-12-16T12:00:00Z'}

    async def previsit(value, session, _request, background):
        assert value.appointment_id == 'visit-1'
        assert session['practice_id'] == 'clinic' and session['patient_id'] == 'patient'
        background.add_task(lambda: completed.append('finished'))
        return {'check_id': 'case-1'}

    with patch.object(staff_store, 'get_intake', return_value=intake), \
         patch('app.api.routers.commercial_flow.commercial_estimate_route.previsit_for_session', side_effect=previsit), \
         patch.object(ecw_next_day.store, 'get_case', return_value={'id': 'case-1', 'source_mode': 'commercial_previsit'}), \
         patch('app.api.routers.commercial_estimator._previsit_result', return_value={
             'collection_guidance': {'amount_cents': 1800}}):
        result = asyncio.run(ecw_next_day._estimate('clinic', 'synthetic-issuer',
            {'id': 'visit-1'}, {'patient_id': 'patient', 'intake_id': 'intake'}))
    assert completed == ['finished']
    assert result == ('estimated', 'case-1', 1800, None)


def test_retry_recovers_definite_failure_but_holds_uncertain_case(monkeypatch):
    monkeypatch.setattr(ecw_next_day, '_config', lambda: ('clinic', 'https://ehr.test/fhir', {'office-1'}, 'America/New_York'))
    monkeypatch.setattr(ecw_backend, 'practice_booked_appointments', AsyncMock(return_value=[visit('retry'), visit('uncertain')]))
    monkeypatch.setattr(ecw_backend, 'appointment_patient', AsyncMock(return_value={
        'id': 'ecw-1', 'given_name': 'Synthetic', 'family_name': 'Test', 'birth_date': '1980-01-01'}))
    monkeypatch.setattr(ecw_next_day_store, 'import_visit', lambda _p, _i, row, _patient: {
        'patient_id': 'patient', 'intake_id': 'intake', 'created': False, 'state': 'failed' if row['id'] == 'retry' else 'imported'})
    monkeypatch.setattr(ecw_next_day_store, 'reconcile_missing', lambda *_: 0)
    states = []
    monkeypatch.setattr(ecw_next_day_store, 'set_visit_state', lambda _p, _i, identifier, state, **kw: states.append((identifier, state)))
    monkeypatch.setattr(ecw_next_day, '_saved_visit', lambda _p, _patient, row:
        ('manual_review', 'pending-case', None, 'payer_result_uncertain') if row['id'] == 'uncertain' else None)
    estimate = AsyncMock(return_value=('estimated', 'case', 1000, None))
    monkeypatch.setattr(ecw_next_day, '_estimate', estimate)

    class Lock:
        def execute(self, *_):
            pass

        def close(self):
            pass

    monkeypatch.setattr(ecw_next_day, '_lock', lambda *_: Lock())
    result = asyncio.run(ecw_next_day.run(DAY))
    assert result['workflows_executed'] == 1 and result['skipped_duplicate'] == 1
    assert result['estimated'] == 1 and result['manual_review'] == 1
    assert estimate.await_count == 1
    assert ('retry', 'estimated') in states and ('uncertain', 'manual_review') in states


def test_interrupted_workflow_without_saved_case_is_held_for_review(monkeypatch):
    monkeypatch.setattr(ecw_next_day, '_config', lambda: ('clinic', 'https://ehr.test/fhir', {'office-1'}, 'America/Denver'))
    monkeypatch.setattr(ecw_backend, 'practice_booked_appointments', AsyncMock(return_value=[visit('interrupted')]))
    monkeypatch.setattr(ecw_backend, 'appointment_patient', AsyncMock(return_value={
        'id': 'ecw-1', 'given_name': 'Synthetic', 'family_name': 'Test', 'birth_date': '1980-01-01'}))
    monkeypatch.setattr(ecw_next_day_store, 'import_visit', lambda *_: {
        'patient_id': 'patient', 'intake_id': 'intake', 'created': True, 'state': 'imported'})
    monkeypatch.setattr(ecw_next_day_store, 'reconcile_missing', lambda *_: 0)
    states = []
    monkeypatch.setattr(ecw_next_day_store, 'set_visit_state', lambda _p, _i, _v, state, **_kw: states.append(state))
    monkeypatch.setattr(ecw_next_day, '_saved_visit', lambda *_: None)
    monkeypatch.setattr(ecw_next_day, '_estimate', AsyncMock(side_effect=RuntimeError('synthetic interruption')))

    class Lock:
        def execute(self, *_):
            pass

        def close(self):
            pass

    monkeypatch.setattr(ecw_next_day, '_lock', lambda *_: Lock())
    summary = asyncio.run(ecw_next_day.run(DAY))
    assert summary['result'] == 'partial_failure'
    assert states == ['processing', 'manual_review']


@pytest.mark.skipif(not os.getenv('STAFF_TEST_DATABASE_URL'), reason='Disposable PostgreSQL required')
def test_import_receipts_are_idempotent_and_authoritatively_linked():
    database = os.environ['STAFF_TEST_DATABASE_URL']
    schema = 'ecwnext_' + uuid4().hex
    with psycopg.connect(database, autocommit=True) as db:
        db.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
    try:
        with patch.object(patient_store, 'DATABASE_URL', make_conninfo(database, options=f'-csearch_path={schema}')), \
             patch.object(patient_store, '_schema_initialized', False), \
             patch.object(staff_store, '_schema_initialized', False):
            identity = {'id': 'ecw-new', 'given_name': 'Synthetic', 'family_name': 'Test',
                        'birth_date': '1980-01-01', 'ecw_account_number': 'TEST-001'}
            first = ecw_next_day_store.import_visit('clinic', 'synthetic-issuer', visit('visit-1', 'ecw-new'), identity)
            repeated = ecw_next_day_store.import_visit('clinic', 'synthetic-issuer', visit('visit-1', 'ecw-new'), identity)
            second = ecw_next_day_store.import_visit('clinic', 'synthetic-issuer', visit('visit-2', 'ecw-new'), identity)
            assert first['created'] is True and repeated['created'] is False and second['created'] is False
            assert first['patient_id'] == repeated['patient_id'] == second['patient_id']
            assert first['intake_id'] == repeated['intake_id'] == second['intake_id']
            scope = {'practice_id': 'clinic', 'intake_id': first['intake_id'],
                     'staff_actor': {'id': 'staff', 'display_name': 'Synthetic staff'}}
            for name, codes, state in [('visit-1', ['62'], 'rejected'), ('visit-2', ['62', '72'], 'rejected'),
                                       ('visit-3', ['62'], 'pending'), ('visit-4', ['62'], 'rejected'),
                                       ('visit-4', [], 'complete')]:
                workflow = {'source_mode': 'commercial_previsit', 'previsit': {'request_state': state},
                            'previsit_context': {'source': {'appointment_id': name},
                                'result': {'service_date': DAY, 'eligibility_failure': {
                                    'codes': codes, 'attempted_at': '2026-11-30T19:00:00Z'}}}}
                ecw_next_day.store.create_case(first['patient_id'], '', 'synthetic', workflow,
                                               workflow_slot='commercial-previsit:' + uuid4().hex, **scope)
            rows = payer_date_window.candidates('clinic', date(2026, 12, 15))
            assert [row['appointment_id'] for row in rows] == ['visit-1']
            for day in (14, 16, 17):
                assert not payer_date_window.candidates('clinic', date(2026, 12, day))
            assert not payer_date_window.candidates('other', date(2026, 12, 15))
            with staff_store._connection() as db:
                patient = db.execute('SELECT identity_status,ecw_link_source,ecw_patient_id FROM staff_patients WHERE id=%s',
                                     (first['patient_id'],)).fetchone()
                count = db.execute('SELECT count(*) AS count FROM staff_ecw_automation_visits WHERE practice_id=%s',
                                   ('clinic',)).fetchone()['count']
            assert patient == {'identity_status': 'confirmed', 'ecw_link_source': 'ecw_schedule', 'ecw_patient_id': 'ecw-new'}
            assert count == 2
            assert ecw_next_day_store.reconcile_missing('clinic', 'synthetic-issuer', DAY, {'visit-2'}) == 1
            with staff_store._connection() as db:
                removed = db.execute('SELECT state,amount_cents,reason_code FROM staff_ecw_automation_visits WHERE encounter_id=%s',
                                     ('visit-1',)).fetchone()
            assert removed == {'state': 'manual_review', 'amount_cents': None,
                               'reason_code': 'appointment_not_on_schedule'}
            restored = ecw_next_day_store.import_visit('clinic', 'synthetic-issuer', visit('visit-1', 'ecw-new'), identity)
            assert restored['state'] == 'manual_review'
            with staff_store._connection() as db:
                reason = db.execute('SELECT reason_code FROM staff_ecw_automation_visits WHERE encounter_id=%s',
                                    ('visit-1',)).fetchone()['reason_code']
            assert reason == 'appointment_restored'
            with pytest.raises(ecw_next_day_store.AutomationConflict):
                ecw_next_day_store.import_visit('clinic', 'synthetic-issuer', visit('visit-1', 'other'),
                    {**identity, 'id': 'other'})
    finally:
        with psycopg.connect(database, autocommit=True) as db:
            db.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))
