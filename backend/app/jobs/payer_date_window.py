"""Refresh booked visits rejected outside the payer's inquiry window."""
from __future__ import annotations

import os
from datetime import date, datetime
from zoneinfo import ZoneInfo

from fastapi.concurrency import run_in_threadpool

from app.insurance import ecw_backend, store
from app.jobs import ecw_next_day


def candidates(practice_id: str, today: date) -> list[dict]:
    """Select the latest linked review per appointment before filtering for AAA 62."""
    with store._connection() as connection:
        return connection.execute(
            """WITH visits AS (
                SELECT c.id, c.intake_id, c.practice_patient_id AS patient_id, c.created_at,
                       c.workflow_json::jsonb AS workflow,
                       c.workflow_json::jsonb #>> '{previsit_context,source,appointment_id}' AS appointment_id
                FROM insurance_cases c
                JOIN staff_intakes i ON i.practice_id=c.practice_id AND i.id=c.intake_id
                    AND i.patient_id=c.practice_patient_id
                WHERE c.practice_id=%s AND c.workflow_json::jsonb->>'source_mode'='commercial_previsit'
            ), latest AS (
                SELECT DISTINCT ON (patient_id, appointment_id) id, intake_id, patient_id, workflow, appointment_id
                FROM visits
                WHERE appointment_id <> ''
                ORDER BY patient_id, appointment_id, created_at DESC, id DESC
            )
            SELECT id, intake_id, patient_id, appointment_id,
                   COALESCE(workflow->>'revision', '0') AS revision,
                   workflow #>> '{previsit_context,result,service_date}' AS service_date,
                   workflow #>> '{previsit_context,result,eligibility_failure,attempted_at}' AS attempted_at
            FROM latest
            WHERE workflow #>> '{previsit,request_state}'='rejected'
                AND workflow #> '{previsit_context,result,eligibility_failure,codes}'='["62"]'::jsonb
                AND workflow #>> '{previsit_context,result,service_date}' >= %s
                AND workflow #>> '{previsit_context,result,service_date}' LIKE %s
                AND workflow #>> '{previsit_context,result,benefits,active}' IS DISTINCT FROM 'true'
                AND COALESCE(workflow #>> '{previsit_discovery,request_state}', '') NOT IN ('pending', 'indeterminate')
            ORDER BY service_date, id""",
            (practice_id, today.isoformat(), today.isoformat()[:7] + '-%'),
        ).fetchall()


def due(row: dict, today: date, zone: ZoneInfo) -> bool:
    """A second rejection in the visit month needs staff review, even after a restart."""
    try:
        attempted = datetime.fromisoformat(row['attempted_at'].replace('Z', '+00:00'))
        visit = date.fromisoformat(row['service_date'])
    except (AttributeError, ValueError, TypeError):
        return False
    return (attempted.tzinfo is not None and attempted.astimezone(zone).date() < today.replace(day=1)
            and visit >= today and visit.replace(day=1) == today.replace(day=1))


async def run_rechecks(*, dry_run: bool = False) -> dict:
    zone = ZoneInfo(os.getenv('COMMERCIAL_PRACTICE_TIMEZONE', 'America/New_York'))
    today = datetime.now(zone).date()
    practices = {value.strip() for value in os.getenv('STAFF_INTEGRATION_PRACTICE_IDS', '').split(',')
                 if value.strip()}
    if not practices or (not dry_run and not ecw_backend.configured()):
        raise ValueError('Configure the practice list and eCW backend before rechecking coverage.')
    summary = {'result': 'complete', 'date': today.isoformat(), 'dry_run': dry_run,
               'due': 0, 'estimated': 0, 'manual_review': 0, 'failed': 0, 'overlapping': 0}
    for practice_id in sorted(practices):
        lock = None if dry_run else await run_in_threadpool(ecw_next_day._lock, practice_id, 'payer-date-window')
        if not dry_run and lock is None:
            summary['overlapping'] += 1
            continue
        try:
            rows = await run_in_threadpool(candidates, practice_id, today)
            for row in rows:
                if not due(row, today, zone):
                    continue
                summary['due'] += 1
                if dry_run:
                    continue
                try:
                    state, _, _, _ = await ecw_next_day._estimate(
                        practice_id, '', {'id': row['appointment_id']}, row, recheck=row)
                    summary[state if state in {'estimated', 'failed'} else 'manual_review'] += 1
                except Exception:
                    # Keep processing the other visits. The previsit path persists pending
                    # before submission, so an interrupted transaction cannot be replayed.
                    summary['failed'] += 1
        finally:
            if lock is not None:
                lock.close()
    if summary['failed']:
        summary['result'] = 'partial_failure'
    return summary
