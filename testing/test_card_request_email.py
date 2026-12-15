"""Synthetic eCW contact and Gmail message checks; no network or patient data."""

import asyncio
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
from fastapi import FastAPI

from app.core import clinic_gmail
from app.core import clinic_store, intake_links_store, staff_store
from app.api.routers import patient_uploads, staff
from app.insurance import ecw_backend


PATIENT = {
    'identity_status': 'confirmed', 'ecw_patient_id': 'ecw-synthetic-1',
    'given_name': 'Alex', 'family_name': 'Example', 'birth_date': '1990-01-01',
    'ecw_account_number': 'ACC-123',
}


def resource(telecom):
    return {'resourceType': 'Patient', 'id': 'ecw-synthetic-1', 'active': True,
            'name': [{'given': ['Alex'], 'family': 'Example'}], 'birthDate': '1990-01-01',
            'identifier': [{'use': 'secondary', 'value': 'ACC-123'}], 'telecom': telecom}


class CardEmailTests(unittest.TestCase):
    def test_gmail_message_has_logo_cta_and_plain_text(self):
        with patch.dict(os.environ, {'PUBLIC_BASE_URL': 'https://app.clinicforce.ai'}):
            mail = clinic_gmail.message(sender='staff@clinicforce.ai', recipient='alex@example.test',
                                        clinic_name='Example Clinic', link_url='https://app.clinicforce.ai/1234567893/private-token')
        self.assertEqual(mail['To'], 'alex@example.test')
        self.assertIn('staff@clinicforce.ai', mail['From'])
        self.assertIn('private-token', mail.get_body(preferencelist=('plain',)).get_content())
        markup = mail.get_body(preferencelist=('html',)).get_content()
        self.assertIn('clinicforce-logo.png', markup)
        self.assertIn('Upload insurance card', markup)
        self.assertIn('width="100%"', markup)
        self.assertNotIn('Alex', markup)

    def test_sender_must_match_workspace_domain(self):
        with patch.dict(os.environ, {'CLINIC_GMAIL_DOMAIN': 'clinicforce.ai',
                                     'CLINIC_GMAIL_SERVICE_ACCOUNT_JSON': '{"type":"service_account","client_email":"synthetic@example.test","private_key":"synthetic"}'}):
            self.assertEqual(clinic_gmail.sender_for_staff('staff@clinicforce.ai'), 'staff@clinicforce.ai')
            with self.assertRaises(clinic_gmail.GmailSendError):
                clinic_gmail.sender_for_staff('other@example.test')

    def test_gmail_send_uses_staff_identity_once(self):
        credential = MagicMock()
        credential.with_subject.return_value = credential
        credential.token = 'synthetic-access-token'
        config = {'CLINIC_GMAIL_DOMAIN': 'clinicforce.ai', 'PUBLIC_BASE_URL': 'https://app.clinicforce.ai',
                  'CLINIC_GMAIL_SERVICE_ACCOUNT_JSON': '{"type":"service_account","client_email":"synthetic@example.test","private_key":"synthetic"}'}
        with (patch.dict(os.environ, config),
              patch.object(clinic_gmail.service_account.Credentials, 'from_service_account_info', return_value=credential) as auth,
              patch.object(clinic_gmail.httpx, 'post', return_value=httpx.Response(200, json={'id': 'gmail-accepted'})) as post):
            result = clinic_gmail.send(sender='staff@clinicforce.ai', recipient='alex@example.test',
                                       clinic_name='Example Clinic', link_url='https://app.clinicforce.ai/1234567893/private-token')
        self.assertEqual(result, 'gmail-accepted')
        auth.assert_called_once()
        credential.with_subject.assert_called_once_with('staff@clinicforce.ai')
        credential.refresh.assert_called_once()
        post.assert_called_once()
        self.assertEqual(post.call_args.args[0], 'https://gmail.googleapis.com/gmail/v1/users/me/messages/send')

    def test_gmail_timeout_is_unknown_and_never_retried(self):
        credential = MagicMock()
        credential.with_subject.return_value = credential
        credential.token = 'synthetic-access-token'
        config = {'CLINIC_GMAIL_DOMAIN': 'clinicforce.ai', 'PUBLIC_BASE_URL': 'https://app.clinicforce.ai',
                  'CLINIC_GMAIL_SERVICE_ACCOUNT_JSON': '{"type":"service_account","client_email":"synthetic@example.test","private_key":"synthetic"}'}
        with (patch.dict(os.environ, config),
              patch.object(clinic_gmail.service_account.Credentials, 'from_service_account_info', return_value=credential),
              patch.object(clinic_gmail.httpx, 'post', side_effect=httpx.ReadTimeout('synthetic timeout')) as post):
            with self.assertRaises(clinic_gmail.GmailSendError) as raised:
                clinic_gmail.send(sender='staff@clinicforce.ai', recipient='alex@example.test',
                                  clinic_name='Example Clinic', link_url='https://app.clinicforce.ai/1234567893/private-token')
        self.assertTrue(raised.exception.uncertain)
        post.assert_called_once()

    def test_ecw_unique_current_email_and_unsafe_cases(self):
        async def lookup(contact):
            with (patch.object(ecw_backend, 'settings', return_value=('client', 'https://example.test/fhir')),
                  patch.object(ecw_backend, '_access_token', new_callable=AsyncMock, return_value='synthetic-token'),
                  patch.object(ecw_backend, '_bounded_read', new_callable=AsyncMock, return_value=(contact, None))):
                return await ecw_backend.patient_email_for_card_request(PATIENT)
        self.assertEqual(asyncio.run(lookup(resource([{'system': 'email', 'value': 'alex@example.test'}]))), 'alex@example.test')
        with self.assertRaises(ecw_backend.EcwBackendError):
            asyncio.run(lookup(resource([])))
        with self.assertRaises(ecw_backend.EcwBackendError):
            asyncio.run(lookup(resource([{'system': 'email', 'value': 'a@example.test'},
                                         {'system': 'email', 'value': 'b@example.test'}])))
        wrong = resource([{'system': 'email', 'value': 'alex@example.test'}])
        wrong['id'] = 'different-patient'
        with self.assertRaises(ecw_backend.EcwBackendError):
            asyncio.run(lookup(wrong))

    def test_route_sends_once_and_repeated_key_does_not_resend(self):
        async def scenario():
            actor = {'id': 'staff-1', 'username': 'staff@clinicforce.ai', 'practice_id': 'practice-1',
                     'practice_name': 'Example Clinic'}
            row = {'id': 'link-1', 'clinic_code': '1234567893', 'clinic_name': 'Example Clinic',
                   'expires_at': '2099-01-01T00:00:00Z', 'email_status': 'accepted',
                   'email_recipient': 'alex@example.test'}
            saved = []
            def previous(_practice, _key):
                return {'id': 'link-1', 'created_by': actor['id'], 'expected_patient_id': 'patient-1',
                        'email_status': 'accepted', 'email_recipient': 'alex@example.test'} if saved else None
            def create(_clinic, _actor, _patient_id, _recipient, _key):
                saved.append(True)
                return row, 'synthetic-private-code'
            app = FastAPI(); app.include_router(patient_uploads.router)
            with (patch.object(staff, 'require_staff', new_callable=AsyncMock, return_value=actor),
                  patch.object(staff_store, 'get_patient', return_value={**PATIENT, 'id': 'patient-1'}),
                  patch.object(clinic_store, 'allow_action', return_value=True),
                  patch.object(clinic_store, 'get_for_practice', return_value={'id': 'practice-1', 'name': 'Example Clinic', 'npi': '1234567893'}),
                  patch.object(clinic_gmail, 'sender_for_staff', return_value='staff@clinicforce.ai'),
                  patch.object(ecw_backend, 'patient_email_for_card_request', new_callable=AsyncMock, return_value='alex@example.test') as read,
                  patch.object(intake_links_store, 'email_request', side_effect=previous),
                  patch.object(intake_links_store, 'create_email_link', side_effect=create),
                  patch.object(intake_links_store, 'finish_email_request'),
                  patch.object(clinic_gmail, 'send', return_value='gmail-message-1') as send):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                    path = '/api/staff/patients/patient-1/request-insurance-card'
                    body = {'request_id': str(uuid4())}
                    first = await client.post(path, json=body)
                    second = await client.post(path, json=body)
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(first.json()['status'], 'accepted')
            self.assertEqual(second.json()['link_id'], 'link-1')
            read.assert_awaited_once()
            send.assert_called_once()
        asyncio.run(scenario())


if __name__ == '__main__':
    unittest.main()
