"""Synthetic staff-sender card requests; no patient record or real email is used."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.api.routers import patient_uploads, staff
from app.core import clinic_card_email, clinic_store, intake_links_store as links
from app.insurance import ecw_backend


ACTOR = {'id': 'staff-1', 'username': 'staff@clinicforce.ai',
         'practice_id': 'practice-1', 'practice_name': 'Example Clinic'}
CLINIC = {'id': 'practice-1', 'npi': '1234567893', 'name': 'Example Clinic'}
ROW = {'id': 'link-1', 'clinic_code': '1234567893', 'clinic_name': 'Example Clinic',
       'expires_at': '2099-01-01T00:00:00Z', 'email_status': 'accepted',
       'email_recipient': 'alex@example.test'}


def test_staff_sender_must_use_verified_domain():
    with patch.dict('os.environ', {'CLINIC_CARD_EMAIL_DOMAIN': 'clinicforce.ai'}):
        assert clinic_card_email.staff_sender('Staff@ClinicForce.AI') == 'staff@clinicforce.ai'
        with pytest.raises(clinic_card_email.CardEmailError):
            clinic_card_email.staff_sender('other@example.test')


def test_ses_sends_from_staff_once_with_plain_and_html_link():
    client = MagicMock()
    client.send_email.return_value = {'MessageId': 'ses-accepted'}
    config = {'CLINIC_CARD_EMAIL_DOMAIN': 'clinicforce.ai',
              'PUBLIC_BASE_URL': 'https://app.clinicforce.ai'}
    with patch.dict('os.environ', config), patch.object(clinic_card_email.boto3, 'client', return_value=client):
        message_id = clinic_card_email.send(sender='staff@clinicforce.ai', recipient='alex@example.test',
                                            clinic_name='Example Clinic',
                                            link_url='https://app.clinicforce.ai/1234567893/private-token')
    assert message_id == 'ses-accepted'
    sent = client.send_email.call_args.kwargs
    assert sent['FromEmailAddress'] == 'staff@clinicforce.ai'
    assert sent['Destination']['ToAddresses'] == ['alex@example.test']
    assert 'private-token' in sent['Content']['Simple']['Body']['Text']['Data']
    assert 'Upload insurance card' in sent['Content']['Simple']['Body']['Html']['Data']
    client.send_email.assert_called_once()


def test_ses_timeout_is_uncertain_and_never_retried():
    from botocore.exceptions import ConnectTimeoutError
    client = MagicMock()
    client.send_email.side_effect = ConnectTimeoutError(endpoint_url='https://email.us-east-1.amazonaws.com')
    with patch.dict('os.environ', {'CLINIC_CARD_EMAIL_DOMAIN': 'clinicforce.ai',
                                   'PUBLIC_BASE_URL': 'https://app.clinicforce.ai'}), \
         patch.object(clinic_card_email.boto3, 'client', return_value=client):
        with pytest.raises(clinic_card_email.CardEmailError) as raised:
            clinic_card_email.send(sender='staff@clinicforce.ai', recipient='alex@example.test',
                                   clinic_name='Example Clinic',
                                   link_url='https://app.clinicforce.ai/1234567893/private-token')
    assert raised.value.uncertain
    client.send_email.assert_called_once()


def test_ecw_reader_requires_one_email_on_the_same_patient():
    patient = {'identity_status': 'confirmed', 'ecw_patient_id': 'synthetic-1',
               'given_name': 'Alex', 'family_name': 'Example', 'birth_date': '1990-01-01'}
    resource = {'resourceType': 'Patient', 'id': 'synthetic-1',
                'name': [{'given': ['Alex'], 'family': 'Example'}], 'birthDate': '1990-01-01',
                'telecom': [{'system': 'email', 'value': 'alex@example.test'}]}

    async def read(value):
        with patch.object(ecw_backend, 'settings', return_value=('client', 'https://example.test/fhir')), \
             patch.object(ecw_backend, '_access_token', new_callable=AsyncMock, return_value='synthetic-token'), \
             patch.object(ecw_backend, '_bounded_read', new_callable=AsyncMock, return_value=(value, None)):
            return await ecw_backend.patient_email_for_card_request(patient)

    assert asyncio.run(read(resource)) == 'alex@example.test'
    with pytest.raises(ecw_backend.EcwBackendError):
        asyncio.run(read({**resource, 'id': 'another-patient'}))
    with pytest.raises(ecw_backend.EcwBackendError):
        asyncio.run(read({**resource, 'telecom': resource['telecom'] +
                          [{'system': 'email', 'value': 'other@example.test'}]}))


def test_new_caller_sends_one_idempotent_generic_link():
    request_id = uuid4()
    saved = []

    def previous(_practice, _key):
        return {'id': 'link-1', 'created_by': ACTOR['id'], 'expected_patient_id': None,
                'email_status': 'accepted', 'email_recipient': 'alex@example.test'} if saved else None

    def create(_clinic, _actor, patient_id, recipient, key):
        assert patient_id is None
        assert recipient == 'alex@example.test'
        assert key == str(request_id)
        saved.append(True)
        return ROW, 'synthetic-private-code'

    async def scenario():
        body = patient_uploads.PrebookingCardRequest(request_id=request_id, recipient='alex@example.test')
        return (await patient_uploads.request_prebooking_card(body, None),
                await patient_uploads.request_prebooking_card(body, None))

    with patch.dict('os.environ', {'CLINIC_CARD_EMAIL_DOMAIN': 'clinicforce.ai'}), \
         patch.object(staff, 'require_staff', new_callable=AsyncMock, return_value=ACTOR), \
         patch.object(clinic_store, 'allow_action', return_value=True), \
         patch.object(clinic_store, 'get_for_practice', return_value=CLINIC), \
         patch.object(links, 'email_request', side_effect=previous), \
         patch.object(links, 'create_email_link', side_effect=create), \
         patch.object(links, 'finish_email_request') as finish, \
         patch.object(clinic_card_email, 'send', return_value='ses-accepted') as send:
        first, second = asyncio.run(scenario())
    assert json.loads(first.body)['status'] == 'accepted'
    assert json.loads(second.body)['status'] == 'accepted'
    send.assert_called_once()
    finish.assert_called_once_with('link-1', 'practice-1', 'accepted', 'ses-accepted')


def test_provisional_ecw_request_rereads_email_without_appointment():
    record = {'source': 'ecw_lookup', 'patient': None,
              'fields': {'ecw_patient_id': 'synthetic-1', 'given_name': 'Alex',
                         'family_name': 'Example', 'birth_date': '1990-01-01'}}
    body = patient_uploads.PrebookingCardRequest(request_id=uuid4(), intake_id='intake-1')
    with patch.dict('os.environ', {'CLINIC_CARD_EMAIL_DOMAIN': 'clinicforce.ai'}), \
         patch.object(staff, 'require_staff', new_callable=AsyncMock, return_value=ACTOR), \
         patch.object(staff, 'owned_intake', new_callable=AsyncMock, return_value=record) as owned, \
         patch.object(ecw_backend, 'patient_email_for_card_request', new_callable=AsyncMock,
                      return_value='alex@example.test') as read_email, \
         patch.object(clinic_store, 'allow_action', return_value=True), \
         patch.object(clinic_store, 'get_for_practice', return_value=CLINIC), \
         patch.object(links, 'email_request', return_value=None), \
         patch.object(links, 'create_email_link', return_value=(ROW, 'synthetic-private-code')) as create, \
         patch.object(links, 'finish_email_request'), \
         patch.object(clinic_card_email, 'send', return_value='ses-accepted'):
        reply = asyncio.run(patient_uploads.request_prebooking_card(body, None))
    owned.assert_awaited_once_with('intake-1', ACTOR)
    assert read_email.await_args.args[0]['ecw_patient_id'] == 'synthetic-1'
    assert create.call_args.args[2:4] == (None, 'alex@example.test')
    assert json.loads(reply.body)['status'] == 'accepted'


def test_unmatched_ecw_intake_does_not_create_email_link():
    body = patient_uploads.PrebookingCardRequest(request_id=uuid4(), intake_id='intake-1')
    with patch.dict('os.environ', {'CLINIC_CARD_EMAIL_DOMAIN': 'clinicforce.ai'}), \
         patch.object(staff, 'require_staff', new_callable=AsyncMock, return_value=ACTOR), \
         patch.object(staff, 'owned_intake', new_callable=AsyncMock,
                      return_value={'source': 'manual_entry', 'fields': {}}), \
         patch.object(clinic_store, 'allow_action', return_value=True), \
         patch.object(links, 'email_request', return_value=None), \
         patch.object(links, 'create_email_link') as create:
        with pytest.raises(HTTPException) as raised:
            asyncio.run(patient_uploads.request_prebooking_card(body, None))
    assert raised.value.status_code == 409
    create.assert_not_called()
