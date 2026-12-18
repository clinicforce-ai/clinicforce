"""Representative eCW Coverage reads for the patient-list warning."""

import asyncio
from collections import OrderedDict
import json
from unittest.mock import AsyncMock

from fastapi import Request
import httpx
import pytest

from app.api.application import app
from app.api.routers.staff_flow import staff_appointments
from app.insurance import ecw_backend
from app.insurance.ecw import ecw_coverage_status


@pytest.mark.parametrize(('reply', 'expected'), [
    ({'total': 0}, 'empty'),
    ({'entry': []}, 'empty'),
    ({'entry': [{'resource': {'resourceType': 'Coverage', 'beneficiary': {
        'reference': 'Patient/synthetic'}}}]}, 'on_file'),
    ({'entry': [{'resource': {'resourceType': 'Coverage', 'beneficiary': {
        'reference': 'Patient/different'}}}]}, 'unavailable'),
    ({'entry': [{'resource': {'resourceType': 'OperationOutcome'}}]}, 'unavailable'),
    ({'resourceType': 'OperationOutcome'}, 'unavailable'),
    ({'total': 1}, 'unavailable'),
    ({'total': 0, 'link': [{'relation': 'next'}]}, 'unavailable'),
    (None, 'unavailable'),
    (503, 'unavailable'),
])
def test_patient_coverage_read(monkeypatch, reply, expected):
    monkeypatch.setattr(ecw_coverage_status, '_cache', OrderedDict())
    monkeypatch.setattr(ecw_backend, 'settings', lambda: ('client', 'https://ehr.test/fhir'))
    token = AsyncMock(return_value='synthetic-token')
    monkeypatch.setattr(ecw_backend, '_access_token', token)

    def request(req):
        assert req.url.path == '/fhir/Coverage' and dict(req.url.params) == {'patient': 'synthetic'}
        if reply is None:
            raise httpx.ReadTimeout('Synthetic timeout')
        if isinstance(reply, int):
            return httpx.Response(reply)
        return httpx.Response(200, json={'resourceType': 'Bundle', 'type': 'searchset', **reply})

    found = asyncio.run(ecw_coverage_status.statuses(
        'clinic-a', {'synthetic'}, transport=httpx.MockTransport(request)))
    assert found == {'synthetic': expected}
    assert token.await_args.args[3] == ('system/Coverage.read',)


def test_patient_coverage_route_uses_confirmed_clinic_ids_only(monkeypatch):
    assert '/api/staff/patients/ecw-coverage-status' in app.openapi()['paths']
    monkeypatch.setattr(staff_appointments._staff, 'require_staff',
                        AsyncMock(return_value={'practice_id': 'clinic-a'}))
    monkeypatch.setattr(staff_appointments.staff_store, 'linked_ecw_patient_ids',
                        lambda practice_id: {'ecw-a': ['patient-a', 'same-chart'], 'ecw-b': ['patient-b']}
                        if practice_id == 'clinic-a' else {})
    read = AsyncMock(return_value={'ecw-a': 'empty'})
    monkeypatch.setattr(ecw_coverage_status, 'statuses', read)
    response = asyncio.run(staff_appointments.patient_coverage_status(
        staff_appointments.CoverageStatusRequest(
            patient_ids=['patient-a', 'same-chart', 'patient-a', 'unknown-link']),
        Request({'type': 'http'})))
    read.assert_awaited_once_with('clinic-a', {'ecw-a'})
    assert json.loads(response.body) == {
        'statuses': {'patient-a': 'empty', 'same-chart': 'empty'},
        'self_pay_declared': {'patient-a': None, 'same-chart': None},
    }
    assert response.headers['cache-control'] == 'no-store'
