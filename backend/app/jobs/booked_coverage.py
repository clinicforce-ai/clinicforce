"""Decide whether a booked visit still needs eligibility work across all its intakes."""
from __future__ import annotations

from datetime import date
from zoneinfo import ZoneInfo

from app.core import staff_store
from app.insurance import ecw_billing, identity, store
from app.jobs import payer_date_window


def coverage_status(result: dict, case: dict) -> str:
    """Only positive evidence establishes a payment method or active coverage."""
    source = case['previsit_context']['source']
    review = case.get('visit_review') or {}
    note = ecw_billing.collection_note(source.get('appointment_fields') or []) or {}
    if review.get('payment_mode') == 'cash' or (
            review.get('payment_mode') != 'insurance' and result.get('payment_mode') == 'cash'
            and (source.get('self_pay_recorded') or note.get('kind') == 'self_pay')):
        return 'self_pay'
    benefits = result.get('benefits') or {}
    if (not benefits.get('historical_only') and not result.get('reference_only')
            and identity.patient_plan_applies(benefits, result.get('identity') or benefits.get('identity'),
                                             result.get('service_date'))):
        return 'active'
    return 'unverified'


def decision(practice_id: str, patient_id: str, visit: dict, today: date, zone: ZoneInfo) -> tuple[str, dict | None]:
    """Return a scoped prior case for refresh, or a reason to reuse or hold it."""
    from app.api.routers.commercial_estimator import _insurance_check_from
    matches = []
    for row in store.patient_checks(practice_id, patient_id):
        case = row['case']
        context = case.get('previsit_context') or {}
        source = context.get('source') or {}
        if case.get('source_mode') != 'commercial_previsit' or source.get('appointment_id') != visit['id']:
            continue
        if any((case.get(key) or {}).get('request_state') in {'pending', 'indeterminate'}
               for key in ('previsit', 'previsit_discovery')):
            return 'payer_result_uncertain', row
        if (source.get('_patient_id') not in (None, visit['patient_id'])
                or (context.get('result') or {}).get('service_date') != visit['date']):
            return 'appointment_changed', row
        if (_insurance_check_from(case) or '') > today.isoformat():
            return 'staff_hold', row
        matches.append(row)
    if not matches:
        return 'check', None
    # patient_checks is ordered newest first. Reuse only the current visit's evidence.
    row = matches[0]
    case = row['case']
    result = case['previsit_context']['result']
    status = coverage_status(result, case)
    if status != 'unverified':
        return status, row
    failure = result.get('eligibility_failure') or {}
    if failure.get('codes') == ['62'] and not payer_date_window.due(
            {'service_date': visit['date'], 'attempted_at': failure.get('attempted_at')}, today, zone):
        return 'payer_date_window', row
    return 'check', row


def preview(practice_id: str, visits: list[dict], today: date, zone: ZoneInfo) -> dict:
    """Match confirmed patients only. No imports, payer checks or patient details in logs."""
    links = staff_store.linked_ecw_patient_ids(practice_id)
    counts = {'due': 0, 'new_links': 0, 'active': 0, 'self_pay': 0, 'manual_review': 0}
    for visit in visits:
        patients = links.get(visit['patient_id'], [])
        if not patients:
            counts['new_links'] += 1
            counts['due'] += 1
        elif len(patients) > 1:
            counts['manual_review'] += 1
        else:
            action, _ = decision(practice_id, patients[0], visit, today, zone)
            counts[{'check': 'due', 'active': 'active', 'self_pay': 'self_pay'}.get(action, 'manual_review')] += 1
    return counts
