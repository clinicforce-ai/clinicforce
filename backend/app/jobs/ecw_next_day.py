"""Run commercial previsit estimates for tomorrow's roster or saved payer date rejections."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from zoneinfo import ZoneInfo

from fastapi import BackgroundTasks, Request
from fastapi.concurrency import run_in_threadpool

from app.core import ecw_next_day_store, staff_store
from app.insurance import ecw_backend, store
from app.jobs import booked_coverage
from app.jobs.payer_date_window import RECHECK_LEAD


def target_day(value: str | None, zone: str) -> date:
    return date.fromisoformat(value) if value else datetime.now(ZoneInfo(zone)).date() + timedelta(days=1)


def _clinic_zone() -> str:
    zone = os.getenv('COMMERCIAL_PRACTICE_TIMEZONE', '').strip()
    if not zone:
        raise ValueError('The eCW next-day clinic timezone is not configured.')
    ZoneInfo(zone)
    return zone


def _config() -> tuple[str, str, set[str], str]:
    practice_id = os.getenv('ECW_NEXT_DAY_PRACTICE_ID', '').strip()
    location_ids = {part.strip() for part in os.getenv('ECW_NEXT_DAY_LOCATION_IDS', '').split(',') if part.strip()}
    zone = _clinic_zone()
    issuer = os.getenv('ECW_BACKEND_ISSUER', '').strip().rstrip('/')
    if not practice_id or not location_ids or not issuer or not ecw_backend.configured():
        raise ValueError('The eCW next-day practice, locations, or backend connection is not configured.')
    return practice_id, issuer, location_ids, zone


def _lock(practice_id: str, day: str):
    connection = staff_store._connection()
    acquired = connection.execute('SELECT pg_try_advisory_lock(hashtext(%s),hashtext(%s)) AS acquired',
                                  (practice_id, day)).fetchone()['acquired']
    if not acquired:
        connection.close()
        return None
    connection.commit()
    return connection


async def _estimate(practice_id: str, issuer: str, visit: dict, imported: dict, *,
                    recheck: dict | None = None, scheduled_coverage: bool = False,
                    prior: dict | None = None) -> tuple[str, str | None, int | None, str | None]:
    """Reuse the same saved-case and payer logic as the staff previsit POST."""
    from app.api.routers.commercial_flow.commercial_estimate_route import previsit_for_session
    from app.api.routers.commercial_estimator import PrevisitInput, _previsit_result
    intake_id = prior['intake_id'] if prior else imported['intake_id']
    intake = await run_in_threadpool(staff_store.get_intake, intake_id, practice_id)
    if not intake or not intake.get('patient') or (
            (recheck or scheduled_coverage) and intake['patient'].get('id') != imported['patient_id']):
        return 'failed', None, None, 'intake_unavailable'
    session = {'practice_id': practice_id, 'intake_id': intake['id'], 'patient_id': imported['patient_id'],
               'share_manifest_id': '', 'intake': intake, 'direct_stedi_origin': True,
               'staff': {'id': 'ecw-next-day-job', 'display_name': 'eCW next-day job',
                         'practice_name': practice_id, 'role': 'staff'}}
    if scheduled_coverage:
        session['staff'].update(id='two-day-coverage-job', display_name='Two-day coverage check')
        session['scheduled_coverage'] = {'service_date': visit['date'], 'ecw_patient_id': visit['patient_id']}
        if prior:
            saved = prior['case']
            latest = await run_in_threadpool(store.get_case, saved['id'], imported['patient_id'], '',
                                             practice_id=practice_id, intake_id=intake_id, staff_actor=session['staff'])
            if not latest or latest.get('revision') != saved.get('revision'):
                return 'manual_review', None, None, 'saved_visit_changed'
            session['scheduled_coverage'].update(id=saved['id'], revision=saved.get('revision', 0))
    if recheck:
        case = await run_in_threadpool(store.get_case, recheck['id'], imported['patient_id'], '',
                                       practice_id=practice_id, intake_id=intake['id'], staff_actor=session['staff'])
        if not case or str(case.get('revision', 0)) != recheck['revision']:
            return 'manual_review', None, None, 'saved_visit_changed'
        current = await run_in_threadpool(_previsit_result, case, practice_id)
        if ((current.get('benefits') or {}).get('active') is True or current.get('availity_visit_reference')
                or (current.get('eligibility_failure') or {}).get('codes') != ['62']):
            return 'manual_review', case['id'], None, 'saved_visit_changed'
        session['date_window_recheck'] = recheck
        session['staff'].update(id='date-window-job', display_name='Payer date window recheck')
    request = Request({'type': 'http', 'method': 'POST', 'path': '/internal/ecw-next-day',
                       'headers': [], 'client': None})
    background = BackgroundTasks()
    value = PrevisitInput(appointment_id=visit['id'], refresh_benefits=bool(recheck or prior))
    result = await previsit_for_session(value, session, request, background)
    if background.tasks:
        await background()
    if not isinstance(result, dict):
        return 'manual_review', None, None, 'estimate_response_unavailable'
    case_id = result.get('check_id')
    if case_id:
        case = await run_in_threadpool(store.get_case, case_id, imported['patient_id'], '',
                                       practice_id=practice_id, intake_id=intake_id,
                                       staff_actor=session['staff'])
        if case and case.get('source_mode') == 'commercial_previsit':
            result = _previsit_result(case, practice_id)
    if scheduled_coverage:
        if not case_id or not case or not case.get('previsit_context'):
            return 'manual_review', case_id, None, 'estimate_response_unavailable'
        return _coverage_outcome(case, result)
    amount = (result.get('collection_guidance') or {}).get('amount_cents')
    if type(amount) is int and amount >= 0:
        return 'estimated', case_id, amount, None
    if result.get('eligibility_request_state') in {'pending', 'indeterminate'} or (result.get('recovery') or {}).get('state') in {'pending', 'indeterminate'}:
        return 'manual_review', case_id, None, 'payer_result_uncertain'
    if not result.get('ecw_coverage_active'):
        return 'missing_insurance', case_id, None, 'coverage_unavailable'
    return 'manual_review', case_id, None, 'amount_unresolved'


def _coverage_outcome(case: dict, result: dict) -> tuple[str, str, int | None, str]:
    """A numeric estimate alone cannot establish eligibility or self-pay."""
    if result.get('eligibility_request_state') in {'pending', 'indeterminate'} or (
            result.get('recovery') or {}).get('state') in {'pending', 'indeterminate'}:
        return 'manual_review', case['id'], None, 'payer_result_uncertain'
    status = booked_coverage.coverage_status(result, case)
    amount = (result.get('collection_guidance') or {}).get('amount_cents')
    if status in {'active', 'self_pay'}:
        if type(amount) is int and amount >= 0:
            return 'estimated', case['id'], amount, status
        return 'manual_review', case['id'], None, status
    if result.get('eligibility_timing'):
        return 'manual_review', case['id'], None, 'staff_hold'
    if not result.get('ecw_coverage_active'):
        return 'missing_insurance', case['id'], None, 'coverage_unverified'
    return 'manual_review', case['id'], None, 'coverage_unverified'


def _saved_visit(practice_id: str, patient_id: str, visit: dict) -> tuple[str, str, int | None, str | None] | None:
    """Protect previously completed or uncertain payer work in any intake."""
    from app.api.routers.commercial_estimator import _previsit_result
    rows = store.patient_checks(practice_id, patient_id)
    matches = [row['case'] for row in rows if row['case'].get('source_mode') == 'commercial_previsit'
               and (row['case'].get('previsit_context') or {}).get('source', {}).get('appointment_id') == visit['id']]
    if not matches:
        return None
    case = max(matches, key=lambda row: str(row.get('created_at') or ''))
    state = (case.get('previsit') or {}).get('request_state')
    if state in {'pending', 'indeterminate'} or (case.get('previsit_discovery') or {}).get('request_state') in {'pending', 'indeterminate'}:
        return 'manual_review', case['id'], None, 'payer_result_uncertain'
    result = _previsit_result(case, practice_id)
    amount = (result.get('collection_guidance') or {}).get('amount_cents')
    if type(amount) is int and amount >= 0:
        return 'estimated', case['id'], amount, None
    return 'manual_review', case['id'], None, 'saved_estimate_requires_review'


async def run(day_value: str | None = None, *, dry_run: bool = False, two_day: bool = False) -> dict:
    zone = _clinic_zone()
    today = datetime.now(ZoneInfo(zone)).date()
    if two_day and day_value and not dry_run:
        raise ValueError('A two-day coverage run can only target a different date in dry-run mode.')
    day = today + RECHECK_LEAD if two_day and not day_value else target_day(day_value, zone)
    started = time.monotonic()
    summary = {'target_date': day.isoformat(), 'discovered': 0, 'new_patients': 0,
               'reused_patients': 0, 'visits_synchronized': 0, 'workflows_executed': 0,
               'estimated': 0, 'manual_review': 0, 'failed': 0, 'skipped_duplicate': 0,
               'outside_clinic': 0, 'removed_from_schedule': 0, 'dry_run': dry_run}
    if two_day:
        summary.update(active=0, self_pay=0)
    if not two_day and day.weekday() == 6:
        summary['result'] = 'closed_sunday'
        summary['duration_ms'] = int((time.monotonic() - started) * 1000)
        return summary
    practice_id, issuer, locations, zone = _config()
    lock = None if dry_run else await run_in_threadpool(_lock, practice_id, day.isoformat())
    if not dry_run and lock is None:
        summary['result'] = 'overlapping_run_skipped'
        summary['duration_ms'] = int((time.monotonic() - started) * 1000)
        return summary
    try:
        visits = await ecw_backend.practice_booked_appointments(day.isoformat(), clinic_timezone=zone)
        summary['discovered'] = len(visits)
        scoped = [row for row in visits if locations.intersection(row['location_ids'])]
        summary['outside_clinic'] = len(visits) - len(scoped)
        if dry_run:
            if two_day:
                summary.update(await run_in_threadpool(
                    booked_coverage.preview, practice_id, scoped, day - RECHECK_LEAD, ZoneInfo(zone)))
            summary['visits_synchronized'] = len(scoped)
            summary['result'] = 'dry_run_complete'
            return summary
        imported_visits = []
        seen_patients = set()
        patient_cache = {}
        for visit in scoped:
            try:
                patient = patient_cache.get(visit['patient_id'])
                if patient is None:
                    patient = await ecw_backend.appointment_patient(visit['patient_id'])
                    patient_cache[visit['patient_id']] = patient
                imported = await run_in_threadpool(ecw_next_day_store.import_visit, practice_id, issuer, visit, patient)
                if imported['patient_id'] not in seen_patients:
                    summary['new_patients' if imported['created'] else 'reused_patients'] += 1
                    seen_patients.add(imported['patient_id'])
                summary['visits_synchronized'] += 1
                imported_visits.append((visit, imported))
            except Exception:
                # An identity or transport failure never turns a partial roster into
                # an inferred patient, and patient details never enter logs.
                summary['failed'] += 1
        summary['removed_from_schedule'] = await run_in_threadpool(
            ecw_next_day_store.reconcile_missing, practice_id, issuer, day.isoformat(),
            {visit['id'] for visit in scoped})
        for visit, imported in imported_visits:
            if imported['state'] not in {'imported', 'failed'}:
                summary['manual_review' if imported['state'] in {'manual_review', 'missing_insurance', 'failed'}
                        else 'skipped_duplicate'] += 1
                continue
            try:
                prior = None
                if two_day:
                    action, prior = await run_in_threadpool(
                        booked_coverage.decision, practice_id, imported['patient_id'], visit, today, ZoneInfo(zone))
                    saved = None
                    if action in {'active', 'self_pay'}:
                        case = prior['case']
                        saved = _coverage_outcome(case, case['previsit_context']['result'])
                    elif action != 'check':
                        saved = ('manual_review', prior['case']['id'], None, action)
                else:
                    saved = await run_in_threadpool(_saved_visit, practice_id, imported['patient_id'], visit)
                if saved:
                    state, case_id, amount, reason = saved
                    summary['skipped_duplicate'] += 1
                else:
                    await run_in_threadpool(ecw_next_day_store.set_visit_state, practice_id, issuer, visit['id'], 'processing')
                    summary['workflows_executed'] += 1
                    options = {'scheduled_coverage': True, 'prior': prior} if two_day else {}
                    state, case_id, amount, reason = await _estimate(practice_id, issuer, visit, imported, **options)
                await run_in_threadpool(ecw_next_day_store.set_visit_state, practice_id, issuer, visit['id'], state,
                                        case_id=case_id, amount_cents=amount, reason_code=reason)
                if two_day and reason in {'active', 'self_pay'}:
                    summary[reason] += 1
                summary['estimated' if state == 'estimated' else 'failed' if state == 'failed'
                        else 'manual_review'] += 1
            except Exception:
                try:
                    saved_after_error = await run_in_threadpool(
                        _saved_visit, practice_id, imported['patient_id'], visit)
                except Exception:
                    saved_after_error = None
                # The absence of a saved case cannot prove that an outbound
                # payer request never started. Hold the visit instead of
                # automatically repeating a potentially paid transaction.
                await run_in_threadpool(ecw_next_day_store.set_visit_state, practice_id, issuer, visit['id'],
                                        'manual_review',
                                        case_id=saved_after_error[1] if saved_after_error else None,
                                        reason_code='processing_interrupted')
                summary['failed'] += 1
        summary['result'] = 'complete' if not summary['failed'] else 'partial_failure'
        return summary
    finally:
        if lock is not None:
            await run_in_threadpool(lock.execute, 'SELECT pg_advisory_unlock(hashtext(%s),hashtext(%s))',
                                    (practice_id, day.isoformat()))
            lock.close()
        summary['duration_ms'] = int((time.monotonic() - started) * 1000)


def main() -> None:
    parser = argparse.ArgumentParser(description='Import an eCW roster or check upcoming coverage.')
    parser.add_argument('--date', help='Target appointment day (YYYY-MM-DD); default is tomorrow locally.')
    parser.add_argument('--two-day-coverage', action='store_true',
                        help='Check coverage for the booked roster two calendar days ahead.')
    parser.add_argument('--recheck-date-windows', action='store_true',
                        help='Recheck saved payer date rejections for the current month instead of importing visits.')
    parser.add_argument('--dry-run', action='store_true', help='Count visits only; no patient writes or paid calls.')
    options = parser.parse_args()
    if options.recheck_date_windows and (options.date or options.two_day_coverage):
        parser.error('Date-window rechecks use the current clinic date.')
    started = time.monotonic()
    # The shared backend ECS task definition checks localhost:8000/healthz.
    # Serve that endpoint while this one-shot command runs, then terminate.
    class HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == '/healthz' else 404)
            self.end_headers()
        def log_message(self, *_args):
            pass
    health = HTTPServer(('127.0.0.1', 8000), HealthHandler) if os.getenv('ECS_CONTAINER_METADATA_URI_V4') else None
    if health:
        Thread(target=health.serve_forever, daemon=True).start()
    try:
        try:
            if options.recheck_date_windows:
                from app.jobs.payer_date_window import run_rechecks
                result = asyncio.run(run_rechecks(dry_run=options.dry_run))
            else:
                result = asyncio.run(run(options.date, dry_run=options.dry_run, two_day=options.two_day_coverage))
        except Exception as exc:
            try:
                requested_day = None if options.recheck_date_windows else target_day(options.date, _clinic_zone()).isoformat()
            except (ValueError, KeyError):
                requested_day = options.date
            print(json.dumps({'result': 'failed', 'reason_code': type(exc).__name__,
                              'target_date': requested_day, 'dry_run': options.dry_run,
                              'duration_ms': int((time.monotonic() - started) * 1000)}))
            raise SystemExit(1) from None
        print(json.dumps(result, sort_keys=True))
        if result['result'] == 'partial_failure':
            raise SystemExit(1)
    finally:
        if health:
            health.shutdown()
            health.server_close()


if __name__ == '__main__':
    main()
