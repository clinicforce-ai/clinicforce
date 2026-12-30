"""Synthetic card-status cases at the dashboard response boundary."""

import unittest
from datetime import datetime, timedelta, timezone

from app.core.staff_dashboard import patient_dashboard


class _Connection:
    def __init__(self, patients, intakes, scans, automation=None):
        self.patients, self.intakes, self.scans = patients, intakes, scans
        self.automation = automation or []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def execute(self, query, params):
        if 'FROM staff_ecw_automation_visits' in query:
            assert params[0] == 'synthetic-practice' and len(params) == 2
            return _Result(self.automation)
        assert params == ('synthetic-practice',)
        if 'FROM staff_patients' in query:
            return _Result(self.patients)
        if 'FROM staff_deletions' in query:
            return _Result([{'count': 0}])
        if 'FROM staff_intakes' in query:
            return _Result(self.intakes)
        if 'FROM staff_ecw_card_refresh' in query:
            return _Result(self.scans)
        raise AssertionError(query)


class _Result:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0]


class DashboardCardTests(unittest.TestCase):
    def test_ecw_card_status_uses_patient_bound_fresh_scan_and_upload(self):
        now = datetime.now(timezone.utc)
        def patient(identifier, ecw_id=None):
            return {'id': identifier, 'practice_id': 'synthetic-practice',
                    'given_name': 'Synthetic', 'family_name': identifier,
                    'birth_date': '1990-01-01', 'created_at': '2026-12-01',
                    'identity_status': 'confirmed', 'ecw_patient_id': ecw_id,
                    'ecw_visit_cache_patient_id': None, 'ecw_account_number': None}
        patients = [patient('ecw-card', 'ecw-1'), patient('ecw-empty', 'ecw-2'),
                    patient('ecw-pending', 'ecw-3'), patient('ecw-stale', 'ecw-4'),
                    patient('upload', 'ecw-5'), patient('unlinked')]
        scans = [
            {'ecw_patient_id': 'ecw-1', 'checked_at': now, 'has_cards': True},
            {'ecw_patient_id': 'ecw-2', 'checked_at': now, 'has_cards': False},
            {'ecw_patient_id': 'ecw-3', 'checked_at': None, 'has_cards': False},
            {'ecw_patient_id': 'ecw-4', 'checked_at': now - timedelta(hours=19), 'has_cards': True},
            {'ecw_patient_id': 'other-person', 'checked_at': now, 'has_cards': True},
        ]
        intake = {'id': 'upload-intake', 'patient_id': 'upload', 'auto_patient_id': None,
                  'expected_patient_id': None, 'source_portal_patient_id': None,
                  'fields': {}, 'status': 'ready', 'source': 'patient_upload',
                  'created_at': '2026-12-01', 'updated_at': '2026-12-01', 'has_card': True}
        connection = _Connection(patients, [intake], scans)
        result = patient_dashboard('synthetic-practice', connection=lambda: connection,
                                   hash_value=lambda value: value)
        statuses = {row['clinic_patient_id']: row['card_status'] for row in result['patients']}
        self.assertEqual(statuses, {
            'ecw-card': 'available', 'ecw-empty': 'missing',
            'ecw-pending': 'not_checked', 'ecw-stale': 'not_checked',
            'upload': 'received', 'unlinked': 'missing',
        })

    def test_multiple_automated_visits_remain_separate(self):
        patient = {'id': 'clinic-patient', 'practice_id': 'synthetic-practice',
                   'given_name': 'Synthetic', 'family_name': 'Test', 'birth_date': '1990-01-01',
                   'created_at': '2026-12-01', 'identity_status': 'confirmed',
                   'ecw_patient_id': 'ecw-1', 'ecw_visit_cache_patient_id': None,
                   'ecw_account_number': None, 'ecw_link_source': 'ecw_schedule'}
        day = datetime.now(timezone.utc).date().isoformat()
        automation = [
            {'patient_id': 'clinic-patient', 'encounter_id': 'visit-1', 'service_date': day,
             'state': 'estimated', 'amount_cents': 1000, 'reason_code': None},
            {'patient_id': 'clinic-patient', 'encounter_id': 'visit-2', 'service_date': day,
             'state': 'manual_review', 'amount_cents': None, 'reason_code': 'coverage_unavailable'},
        ]
        connection = _Connection([patient], [], [], automation)
        result = patient_dashboard('synthetic-practice', connection=lambda: connection,
                                   hash_value=lambda value: value)
        row = result['patients'][0]
        self.assertEqual(row['ecw_link_source'], 'ecw_schedule')
        self.assertEqual([visit['encounter_id'] for visit in row['next_day_processing']], ['visit-1', 'visit-2'])


if __name__ == '__main__':
    unittest.main()
