"""Synthetic identity recovery checks; no paid payer requests."""

import asyncio
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI

from app.api.routers import staff
from app.api.routers.staff_flow import staff_prebooking_recovery as recovery
from app.insurance import stedi


DETAILS = {'payer_id': 'SYNTHETIC', 'given_name': 'Pat', 'family_name': 'Example',
           'birth_date': '1980-01-01', 'member_id': 'MEM123'}


def payload(member='MEM123', birth='1980-01-01'):
    return {'id': 'ec_synthetic-123', 'subscriber': {'memberId': member,
            'name': {'person': {'firstName': 'Pat', 'lastName': 'Example'}}, 'dateOfBirth': birth},
            'plans': [{'benefits': {'statuses': [{'status': 'ACTIVE_COVERAGE',
                'service': {'system': 'STC', 'value': '30'}}]}}]}


def test_recovery_accepts_only_original_member_and_birth_date():
    with patch.object(recovery, 'today', return_value='2026-10-27'):
        assert recovery.recovery_result(payload(), DETAILS, 'complete')['status'] == 'matched'
        assert recovery.recovery_result(payload(member='OTHER'), DETAILS, 'complete')['status'] == 'unresolved'
        assert recovery.recovery_result(payload(birth='1981-01-01'), DETAILS, 'complete')['status'] == 'unresolved'
        assert recovery.recovery_result({**payload(), 'errors': [{'code': '75'}]}, DETAILS, 'payer_error')['error_codes'] == ['75']


def test_recovery_variants_send_only_the_selected_identity_fields():
    async def scenario():
        app = FastAPI()
        app.include_router(staff.router)
        actor = {'id': 'staff-1', 'practice_id': 'clinic-1', 'practice_name': 'Example Clinic'}
        sent = []

        async def check(_self, body):
            sent.append(body)
            return {'outcome': 'complete', 'payload': payload()}

        with (patch.dict('os.environ', {'STEDI_EXECUTION_MODE': 'commercial_pilot', 'STEDI_LIVE_ELIGIBILITY_ENABLED': 'true'}),
              patch.object(staff, 'require_staff', new_callable=AsyncMock, return_value=actor),
              patch.object(recovery.stedi_financial, 'credentials', return_value='synthetic-test-key'),
              patch.object(recovery.clinic_store, 'get_for_practice', return_value={'npi': '1234567893'}),
              patch.object(recovery.stedi_payers, 'search_payer', new_callable=AsyncMock,
                           return_value={'stediId': 'SYNTHETIC', 'transactionSupport': {'eligibilityCheck': 'SUPPORTED'}}),
              patch.object(stedi.Client, 'check', check),
              patch.object(recovery, 'today', return_value='2026-10-27')):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                for variant in ('full', 'without_member', 'without_birth_date'):
                    response = await client.post('/api/staff/prebooking-estimate/recovery-check', json={**DETAILS, 'variant': variant})
                    assert response.status_code == 200, response.text
                    assert response.json()['status'] == 'matched'
        assert set(sent[0]['subscriber']) == {'memberId', 'dateOfBirth', 'name'}
        assert set(sent[1]['subscriber']) == {'dateOfBirth', 'name'}
        assert set(sent[2]['subscriber']) == {'memberId', 'name'}
    asyncio.run(scenario())
