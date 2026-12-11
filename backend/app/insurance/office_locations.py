"""Practice-approved eCW office locations, independent of payer networks."""
from __future__ import annotations

import os
from copy import deepcopy
from datetime import date, datetime, timezone
from uuid import uuid4

from app.core import patient_store
from app.core.patient_store import _connection


def _available() -> bool:
    return bool(patient_store.DATABASE_URL or (os.getenv('DB_HOST') and os.getenv('DATABASE_PASSWORD')))


def active(practice_id: str, as_of: str) -> dict[str, dict]:
    """Use only each location's latest dated administrator decision."""
    if not _available():
        return {}
    with _connection() as db:
        rows = db.execute('''SELECT DISTINCT ON (ecw_location_id)
                ecw_location_id,effective_from,status,source_reference
            FROM practice_office_locations WHERE practice_id=%s AND effective_from<=%s
            ORDER BY ecw_location_id,effective_from DESC,recorded_at DESC,id DESC''',
            (practice_id, as_of)).fetchall()
    return {row['ecw_location_id']: {**dict(row), 'place_of_service': '11'}
            for row in rows if row['status'] == 'active'}


def mapped(practice_id: str, location_id: str, service_date: str) -> dict | None:
    if not location_id or not service_date:
        return None
    try:
        date.fromisoformat(service_date)
    except ValueError:
        return None
    row = active(practice_id, service_date).get(location_id)
    if not row:
        return None
    from app.insurance import commercial_store
    if any(network.get('status') == 'verified'
           and network.get('location_id') == location_id
           and network.get('effective_from', '') <= service_date
           and (not network.get('effective_to') or service_date <= network['effective_to'])
           and network.get('place_of_service') != '11'
           for network in commercial_store.list_networks(practice_id)):
        return None
    return row


def apply_saved_office(case: dict, practice_id: str) -> dict:
    """Apply an exact approved office POS to a saved insured visit in memory."""
    context = case.get('previsit_context') or {}
    inputs, source = context.get('inputs') or {}, context.get('source') or {}
    result = context.get('result') or {}
    result_pos = (result.get('appointment_context') or {}).get('place_of_service')
    day = str(inputs.get('service_date') or '')[:10]
    location_id = str(source.get('location_id') or '')
    if (not practice_id or result.get('payment_mode') == 'cash'
            or inputs.get('place_of_service') or result_pos not in (None, '', '11')
            or not location_id or not mapped(practice_id, location_id, day)):
        return case
    projected = deepcopy(case)
    projected['previsit_context']['inputs']['place_of_service'] = '11'
    result = projected['previsit_context']['result']
    result.setdefault('appointment_context', {})['place_of_service'] = '11'
    result['office_location_source'] = 'clinic_approved_exact_ecw_location'
    return projected


def record(practice_id: str, location_id: str, effective_from: date,
           mode: str, reference: str, actor_id: str) -> dict:
    """Record a dated, auditable POS 11 decision; never infer it from a name."""
    if mode not in {'active', 'revoked'}:
        raise ValueError('Office location decision must be active or revoked.')
    timestamp = datetime.now(timezone.utc).isoformat()
    with _connection() as db:
        row = db.execute('''INSERT INTO practice_office_locations
            (id,practice_id,ecw_location_id,effective_from,status,source_reference,actor_id,recorded_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING ecw_location_id,effective_from,status,source_reference,recorded_at''',
            (str(uuid4()), practice_id, location_id, effective_from, mode, reference, actor_id,
             timestamp)).fetchone()
    return {**dict(row), 'place_of_service': '11'}
