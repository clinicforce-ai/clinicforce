"""Idempotent, practice-scoped eCW schedule imports and processing receipts."""
from __future__ import annotations

import json
from uuid import uuid4

from app.core import staff_store


class AutomationConflict(RuntimeError):
    pass


def import_visit(practice_id: str, issuer: str, visit: dict, patient: dict) -> dict:
    """Create a clinic patient only from a direct eCW Patient reference.

    The advisory transaction lock serializes imports for one eCW identity. It
    does not merge unrelated records by name or date of birth.
    """
    if visit['patient_id'] != patient['id']:
        raise AutomationConflict('appointment_patient_mismatch')
    stamp = staff_store.now()
    with staff_store._connection() as db:
        db.execute('SELECT pg_advisory_xact_lock(hashtext(%s),hashtext(%s))',
                   (practice_id, patient['id']))
        rows = db.execute('''SELECT * FROM staff_patients
            WHERE practice_id=%s AND ecw_patient_id=%s FOR UPDATE''',
            (practice_id, patient['id'])).fetchall()
        if len(rows) > 1:
            raise AutomationConflict('duplicate_existing_ecw_links')
        existing = dict(rows[0]) if rows else None
        created = existing is None
        if existing:
            patient_id = existing['id']
            if (str(existing['birth_date']) != patient['birth_date']
                    or str(existing['given_name']).strip().casefold() != patient['given_name'].strip().casefold()
                    or str(existing['family_name']).strip().casefold() != patient['family_name'].strip().casefold()):
                # Keep the patient visible, but require staff to reconcile a
                # changed EHR identity before automatic paid processing.
                review = 'ecw_demographics_changed'
            else:
                review = None
            if existing['identity_status'] != 'confirmed' and not review:
                db.execute("UPDATE staff_patients SET identity_status='confirmed',ecw_link_source='ecw_schedule' WHERE id=%s AND practice_id=%s",
                           (patient_id, practice_id))
        else:
            patient_id = str(uuid4())
            review = None
            db.execute('''INSERT INTO staff_patients
                (id,practice_id,given_name,family_name,birth_date,ecw_patient_id,
                 ecw_account_number,identity_status,ecw_link_source,created_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,'confirmed','ecw_schedule',%s)''',
                (patient_id, practice_id, patient['given_name'], patient['family_name'],
                 patient['birth_date'], patient['id'], patient.get('ecw_account_number'), stamp))
        intake = db.execute('''SELECT id FROM staff_intakes WHERE practice_id=%s AND patient_id=%s
            AND source IN ('ecw_lookup','ecw_automatic') ORDER BY updated_at DESC LIMIT 1''',
            (practice_id, patient_id)).fetchone()
        intake_id = intake['id'] if intake else str(uuid4())
        if not intake:
            fields = {key: patient.get(key) for key in ('given_name', 'family_name', 'birth_date',
                                                      'ecw_patient_id', 'ecw_account_number')}
            db.execute('''INSERT INTO staff_intakes
                (id,practice_id,created_by,patient_id,status,fields,field_sources,
                 source,created_at,updated_at)
                VALUES (%s,%s,NULL,%s,'ready',%s::jsonb,%s::jsonb,'ecw_automatic',%s,%s)''',
                (intake_id, practice_id, patient_id, json.dumps(fields),
                 json.dumps({key: 'ecw_schedule' for key in fields}), stamp, stamp))
        previous = db.execute('''SELECT * FROM staff_ecw_automation_visits
            WHERE practice_id=%s AND ecw_issuer=%s AND encounter_id=%s FOR UPDATE''',
            (practice_id, issuer, visit['id'])).fetchone()
        if previous and previous['ecw_patient_id'] != patient['id']:
            raise AutomationConflict('encounter_patient_changed')
        if not previous:
            db.execute('''INSERT INTO staff_ecw_automation_visits
                (practice_id,ecw_issuer,encounter_id,ecw_patient_id,patient_id,intake_id,
                 service_date,start_at,state,reason_code,updated_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
                (practice_id, issuer, visit['id'], patient['id'], patient_id, intake_id,
                 visit['date'], visit['start'], 'manual_review' if review else 'imported', review, stamp))
        else:
            changed = previous['service_date'] != visit['date'] or previous['start_at'] != visit['start']
            restored = previous['reason_code'] == 'appointment_not_on_schedule'
            needs_review = bool(changed or review or restored or previous['state'] == 'processing')
            review_reason = review or ('appointment_rescheduled' if changed else
                                       'appointment_restored' if restored else
                                       'processing_interrupted' if previous['state'] == 'processing' else None)
            db.execute('''UPDATE staff_ecw_automation_visits SET service_date=%s,start_at=%s,updated_at=%s,
                state=CASE WHEN %s THEN 'manual_review' ELSE state END,
                amount_cents=CASE WHEN %s THEN NULL ELSE amount_cents END,
                reason_code=COALESCE(%s,reason_code)
                WHERE practice_id=%s AND ecw_issuer=%s AND encounter_id=%s''',
                (visit['date'], visit['start'], stamp, needs_review, needs_review, review_reason,
                 practice_id, issuer, visit['id']))
    return {'patient_id': patient_id, 'intake_id': intake_id, 'created': created,
            'state': 'manual_review' if review or (previous and needs_review) else previous['state'] if previous else 'imported',
            'reason_code': review}


def set_visit_state(practice_id: str, issuer: str, encounter_id: str, state: str, *,
                    case_id: str | None = None, amount_cents: int | None = None,
                    reason_code: str | None = None) -> None:
    with staff_store._connection() as db:
        db.execute('''UPDATE staff_ecw_automation_visits SET state=%s,case_id=COALESCE(%s,case_id),
            amount_cents=%s,reason_code=%s,updated_at=%s
            WHERE practice_id=%s AND ecw_issuer=%s AND encounter_id=%s''',
            (state, case_id, amount_cents, reason_code, staff_store.now(),
             practice_id, issuer, encounter_id))


def upcoming_statuses(practice_id: str) -> dict[str, dict]:
    """Return only minimal status metadata for the clinic patient directory."""
    with staff_store._connection() as db:
        rows = db.execute('''SELECT DISTINCT ON (patient_id) patient_id,service_date,state,amount_cents,reason_code
            FROM staff_ecw_automation_visits WHERE practice_id=%s AND service_date >= %s
            ORDER BY patient_id,service_date,updated_at DESC''',
            (practice_id, staff_store.now()[:10])).fetchall()
    return {row['patient_id']: dict(row) for row in rows if row['patient_id']}


def reconcile_missing(practice_id: str, issuer: str, day: str, encounter_ids: set[str]) -> int:
    """Mark removed bookings for review while retaining cases and history."""
    with staff_store._connection() as db:
        rows = db.execute('''SELECT encounter_id FROM staff_ecw_automation_visits
            WHERE practice_id=%s AND ecw_issuer=%s AND service_date=%s''',
            (practice_id, issuer, day)).fetchall()
        missing = [row['encounter_id'] for row in rows if row['encounter_id'] not in encounter_ids]
        for encounter_id in missing:
            db.execute('''UPDATE staff_ecw_automation_visits
                SET state='manual_review',amount_cents=NULL,
                    reason_code='appointment_not_on_schedule',updated_at=%s
                WHERE practice_id=%s AND ecw_issuer=%s AND encounter_id=%s''',
                (staff_store.now(), practice_id, issuer, encounter_id))
    return len(missing)
