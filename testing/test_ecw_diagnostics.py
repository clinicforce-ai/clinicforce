"""Trace stalled eCW reads without disclosing identity, URLs, or credentials."""

import asyncio
import base64
from contextlib import contextmanager
import io
import json
import logging
from uuid import uuid4
from unittest.mock import AsyncMock, patch

import httpx
import fitz
import pytest
from fastapi import HTTPException
from PIL import Image

from app.insurance import ecw_backend as ecw, golden
from app.insurance.ecw.ecw_card_packets import scanned_card_pages
from app.insurance.ecw.ecw_card_vision import visual_card_pages
from app.api.routers import commercial_estimator as api
from app.logs.collection_audit import logger, request_id
from app.main import app


@pytest.mark.parametrize('oauth_reason,expected', [
    ('oauth_invalid_scope', 'grant CoverageEligibilityResponse read access'),
    ('oauth_unauthorized_client', 'check app activation and credentials'),
    ('ecw_resource_not_advertised', 'does not advertise saved eligibility responses'),
])
def test_saved_ecw_eligibility_names_the_rejected_optional_scope_without_erasing_stedi(oauth_reason, expected):
    source = {'_patient_id': 'synthetic-patient', 'coverage_id': 'synthetic-coverage'}
    with patch.object(ecw, 'settings', return_value=('synthetic-client', 'https://ehr.example.test/fhir')), \
         patch.object(ecw, '_access_token', new=AsyncMock(side_effect=ecw.EcwBackendError(
             'Synthetic OAuth rejection', reason_code=oauth_reason))):
        saved = asyncio.run(ecw.fetch_saved_eligibility(source, '2026-10-15'))
    assert saved['status'] == 'check_with_stedi'
    assert saved['reason_code'] == oauth_reason
    assert expected in saved['message']
    assert 'Stedi benefits already returned' in saved['message']


def test_unadvertised_saved_eligibility_resource_stops_before_signing_or_token_request():
    def handler(request):
        assert request.url.path == '/fhir/metadata'
        return httpx.Response(200, json={'resourceType': 'CapabilityStatement',
            'rest': [{'resource': [{'type': 'Patient'}, {'type': 'DocumentReference'}]}]})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch.object(ecw.ecw, '_client_assertion', side_effect=AssertionError('token request started')):
                with pytest.raises(ecw.EcwBackendError) as error:
                    await ecw._access_token(client, 'synthetic-client', 'https://ehr.example.test/fhir',
                                            ('system/CoverageEligibilityResponse.read',),
                                            required_resource='CoverageEligibilityResponse')
        assert error.value.reason_code == 'ecw_resource_not_advertised'
    asyncio.run(run())


def test_inline_insurance_card_does_not_request_binary_scope():
    async def run():
        document = {'resourceType': 'DocumentReference', 'id': 'card', 'status': 'current',
            'subject': {'reference': 'Patient/synthetic'}, 'description': 'Insurance card',
            'content': [{'attachment': {'contentType': 'image/png', 'data': base64.b64encode(b'synthetic-card').decode()}}]}
        def handler(request):
            assert request.url.path == '/fhir/DocumentReference'
            return httpx.Response(200, json={'resourceType': 'Bundle', 'entry': [{'resource': document}]})
        with patch.object(ecw, 'settings', return_value=('client', 'https://ehr.example.test/fhir')), \
             patch.object(ecw, '_access_token', AsyncMock(return_value='synthetic-token')) as token:
            cards = await ecw.insurance_cards('synthetic', transport=httpx.MockTransport(handler))
            ready = await ecw.insurance_cards('synthetic', include_bytes=True,
                                               transport=httpx.MockTransport(handler))
            data, mime = await ecw.insurance_cards('synthetic', document_id=cards[0]['id'], transport=httpx.MockTransport(handler))
        assert data == b'synthetic-card' and mime == 'image/png'
        assert ready[0]['_content'] == data
        assert all('system/Binary.read' not in call.args[3] for call in token.call_args_list)
    asyncio.run(run())


def test_generic_ecw_patient_pdf_is_returned_only_when_its_bytes_are_a_card():
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_text((40, 40), 'Member ID Card\nSubscriber Name: SAMPLE PATIENT\n'
                         'Identification Number: ABC123456\nGroup Number: G12345\nRxBIN: 123456')
        card_bytes = pdf.tobytes()
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_text((40, 40), 'Member ID Card\nSubscriber Name: SAMPLE PATIENT\n'
                         'Identification Number: ABC123456\nGroup Number: G12345')
        note_bytes = pdf.tobytes()

    def document(identifier, binary):
        return {'resourceType': 'DocumentReference', 'id': identifier, 'status': 'current',
                'subject': {'reference': 'Patient/synthetic'},
                'type': {'coding': [{'system': 'http://loinc.org', 'code': '103140-0'}]},
                'content': [{'attachment': {'contentType': 'application/pdf', 'url': 'Binary/' + binary}}]}

    async def run():
        documents = [document('card', 'card-file'), document('note', 'note-file')]
        def handler(request):
            if request.url.path == '/fhir/Binary/card-file':
                payload = card_bytes
            elif request.url.path == '/fhir/Binary/note-file':
                payload = note_bytes
            else:
                rows = [] if request.url.params.get('type') == '64290-0' else documents
                return httpx.Response(200, json={'resourceType': 'Bundle',
                    'entry': [{'resource': row} for row in rows]})
            return httpx.Response(200, json={'resourceType': 'Binary', 'contentType': 'application/pdf',
                                            'data': base64.b64encode(payload).decode()})
        with patch.object(ecw, 'settings', return_value=('client', 'https://ehr.example.test/fhir')), \
             patch.object(ecw, '_access_token', AsyncMock(return_value='synthetic-token')):
            cards = await ecw.insurance_cards('synthetic', transport=httpx.MockTransport(handler))
            assert [item['id'] for item in cards] == ['card:0']
            content, mime = await ecw.insurance_cards('synthetic', document_id='card:0',
                                                       transport=httpx.MockTransport(handler))
            assert content == card_bytes and mime == 'application/pdf'
            with pytest.raises(ecw.EcwBackendError):
                await ecw.insurance_cards('synthetic', document_id='note:0',
                                          transport=httpx.MockTransport(handler))
    asyncio.run(run())


def test_generic_card_at_end_of_patient_documents_finishes_within_preview_budget():
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_text((40, 40), 'Member ID Card\nSubscriber Name: SAMPLE PATIENT\n'
                         'Identification Number: ABC123456\nGroup Number: G12345\nRxBIN: 123456')
        card_bytes = pdf.tobytes()

    documents = [
        {'resourceType': 'DocumentReference', 'id': f'doc-{index}', 'status': 'current',
         'subject': {'reference': 'Patient/synthetic'},
         'content': [{'attachment': {'contentType': 'application/pdf', 'url': f'Binary/file-{index}'}}]}
        for index in range(7)
    ]
    active = 0
    maximum_active = 0

    async def handler(request):
        nonlocal active, maximum_active
        if request.url.path.startswith('/fhir/Binary/'):
            active += 1
            maximum_active = max(maximum_active, active)
            await asyncio.sleep(.2)
            active -= 1
            index = int(request.url.path.rsplit('-', 1)[-1])
            return httpx.Response(200, json={'resourceType': 'Binary', 'contentType': 'application/pdf',
                                             'data': base64.b64encode(card_bytes if index == 6 else b'not-a-pdf').decode()})
        rows = [] if request.url.params.get('type') == '64290-0' else documents
        return httpx.Response(200, json={'resourceType': 'Bundle',
                                         'entry': [{'resource': row} for row in rows]})

    async def run():
        with patch.object(ecw, 'settings', return_value=('client', 'https://ehr.example.test/fhir')), \
             patch.object(ecw, '_access_token', AsyncMock(return_value='synthetic-token')):
            cards = await asyncio.wait_for(
                ecw.insurance_cards('synthetic', transport=httpx.MockTransport(handler)), timeout=1.1)
        assert [item['id'] for item in cards] == ['doc-6:0']
        assert 1 < maximum_active <= 3
    asyncio.run(run())


def test_short_generic_card_is_checked_before_unrelated_long_pdf_ocr():
    with fitz.open() as pdf:
        for _ in range(20):
            pdf.new_page().insert_text((40, 40), 'Unrelated synthetic clinical document')
        long_pdf = pdf.tobytes()
    with fitz.open() as pdf:
        pdf.new_page().insert_text((40, 40), 'Member ID Card\nSubscriber Name: SAMPLE PATIENT\n'
                                   'Identification Number: ABC123456\nGroup Number: G12345\nRxBIN: 123456')
        pdf.new_page()
        card_pdf = pdf.tobytes()

    documents = [
        {'resourceType': 'DocumentReference', 'id': identifier, 'status': 'current',
         'subject': {'reference': 'Patient/synthetic'},
         'content': [{'attachment': {'contentType': 'application/pdf',
                                     'data': base64.b64encode(content).decode()}}]}
        for identifier, content in [(f'long-{index}', long_pdf) for index in range(6)] + [('card', card_pdf)]
    ]

    async def run():
        def handler(request):
            rows = [] if request.url.params.get('type') == '64290-0' else documents
            return httpx.Response(200, json={'resourceType': 'Bundle',
                                             'entry': [{'resource': row} for row in rows]})
        original_pdf_text = golden._pdf_text

        def checked_pdf_text(content):
            with fitz.open(stream=content, filetype='pdf') as pdf:
                assert not any('Unrelated synthetic clinical document' in page.get_text() for page in pdf), 'long PDF OCR started'
            return original_pdf_text(content)

        with patch.object(ecw, 'settings', return_value=('client', 'https://ehr.example.test/fhir')), \
             patch.object(ecw, '_access_token', AsyncMock(return_value='synthetic-token')), \
             patch('app.insurance.golden._pdf_text', side_effect=checked_pdf_text):
            cards = await ecw.insurance_cards('synthetic', transport=httpx.MockTransport(handler))
        assert [item['id'] for item in cards] == ['card:0']
    asyncio.run(run())


def test_generic_patient_documents_return_both_drug_and_medical_card_pdfs():
    image = io.BytesIO()
    Image.new('RGB', (400, 250), 'white').save(image, format='PNG')

    def packet(pages):
        with fitz.open() as pdf:
            for text in pages:
                page = pdf.new_page()
                page.insert_text((40, 40), text)
                page.insert_image(fitz.Rect(40, 70, 440, 320), stream=image.getvalue())
            return pdf.tobytes()

    documents = [
        ('drug', 'Drug plan card.pdf', packet([
            'Prescription Drug Plan PDP\nMember ID 123456789\nRx BIN 987654',
            'Prescription Drug Plan PDP card back',
        ])),
        ('medical', 'Medical and secondary cards.pdf', packet([
            'Original Medicare\nMedicare Number 1AB2CD3EF45\nPart A Part B',
            'Original Medicare card back',
            'Secondary health plan\nMember ID 987654321',
            'Secondary health plan card back',
        ])),
    ]
    rows = [
        {'resourceType': 'DocumentReference', 'id': identifier, 'status': 'current',
         'subject': {'reference': 'Patient/synthetic'},
         'type': {'coding': [{'system': 'http://loinc.org', 'code': '103140-0'}]},
         'content': [{'attachment': {'title': title, 'contentType': 'application/pdf',
                                     'data': base64.b64encode(content).decode()}}]}
        for identifier, title, content in documents
    ]

    def handler(request):
        found = rows if request.url.params.get('type') == '103140-0' else []
        return httpx.Response(200, json={'resourceType': 'Bundle',
                                         'entry': [{'resource': row} for row in found]})

    async def run():
        with patch.object(ecw, 'settings', return_value=('client', 'https://ehr.example.test/fhir')), \
             patch.object(ecw, '_access_token', AsyncMock(return_value='synthetic-token')):
            cards = await ecw.insurance_cards('synthetic', include_bytes=True,
                                              transport=httpx.MockTransport(handler))
            assert [(card['id'], card['title']) for card in cards] == [
                ('drug:0', 'Drug plan card.pdf'), ('medical:0', 'Medical and secondary cards.pdf')]
            assert [card['_content'] for card in cards] == [documents[0][2], documents[1][2]]
    asyncio.run(run())


def test_card_document_searches_overlap_and_keep_patient_wide_results():
    document = {'resourceType': 'DocumentReference', 'id': 'card', 'status': 'current',
                'date': '2026-09-08T00:00:00-05:00',
                'subject': {'reference': 'Patient/synthetic'}, 'description': 'Insurance card',
                'content': [{'attachment': {'contentType': 'image/png',
                                            'data': base64.b64encode(b'synthetic-card').decode()}}]}
    active = maximum_active = 0

    async def handler(request):
        nonlocal active, maximum_active
        active += 1
        maximum_active = max(maximum_active, active)
        await asyncio.sleep(.1)
        active -= 1
        rows = [document] if request.url.params.get('type') is None else []
        return httpx.Response(200, json={'resourceType': 'Bundle',
                                         'entry': [{'resource': row} for row in rows]})

    async def run():
        with patch.object(ecw, 'settings', return_value=('client', 'https://ehr.example.test/fhir')), \
             patch.object(ecw, '_access_token', AsyncMock(return_value='synthetic-token')):
            cards = await ecw.insurance_cards('synthetic', transport=httpx.MockTransport(handler))
        assert [item['id'] for item in cards] == ['card:0']
        assert maximum_active == 2

        with patch.object(ecw, 'settings', return_value=('client', 'https://ehr.example.test/fhir')), \
             patch.object(ecw, '_access_token', AsyncMock(return_value='synthetic-token')):
            cards_with_bytes = await ecw.insurance_cards('synthetic', include_bytes=True,
                                                         transport=httpx.MockTransport(handler))
        assert cards_with_bytes[0]['_document_date'] == document['date']
    asyncio.run(run())


def test_unlabelled_scanned_card_with_standard_member_fields_is_previewed():
    image = io.BytesIO()
    Image.new('RGB', (400, 240), 'white').save(image, format='PNG')
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_text((40, 40), 'Name: SAMPLE PATIENT\nMember ID: ABC123456\n'
                         'Group Number: G12345\nPPO\nRxBIN: 123456')
        page.insert_image(fitz.Rect(40, 90, 440, 330), stream=image.getvalue())
        card_bytes = pdf.tobytes()
    document = {'resourceType': 'DocumentReference', 'id': 'generic-card', 'status': 'current',
                'subject': {'reference': 'Patient/synthetic'},
                'type': {'coding': [{'system': 'http://loinc.org', 'code': '103140-0'}]},
                'content': [{'attachment': {'contentType': 'application/pdf',
                                           'data': base64.b64encode(card_bytes).decode()}}]}

    def handler(request):
        rows = [] if request.url.params.get('type') == '64290-0' else [document]
        return httpx.Response(200, json={'resourceType': 'Bundle',
                                         'entry': [{'resource': row} for row in rows]})

    async def run():
        with patch.object(ecw, 'settings', return_value=('client', 'https://ehr.example.test/fhir')), \
             patch.object(ecw, '_access_token', AsyncMock(return_value='synthetic-token')):
            cards = await ecw.insurance_cards('synthetic', transport=httpx.MockTransport(handler))
            assert [item['id'] for item in cards] == ['generic-card:0']
            data, mime = await ecw.insurance_cards('synthetic', document_id=cards[0]['id'],
                                                   transport=httpx.MockTransport(handler))
        assert (data, mime) == (card_bytes, 'application/pdf')
    asyncio.run(run())


def test_async_ecw_card_timeout_is_reported_as_timeout_before_payer_check():
    session = {'practice_id': 'synthetic-practice', 'patient_id': 'synthetic-patient'}
    with patch('app.api.routers.commercial_estimator.staff_store.patient_card_intakes', return_value=[]), \
         patch.object(ecw, 'insurance_cards', AsyncMock(side_effect=asyncio.TimeoutError)):
        result = asyncio.run(api._read_card_hints(session, 'synthetic-ecw'))
    assert result['status'] == 'unavailable'
    assert result['failure_reason'] == 'card_read_timeout'


def test_ecw_generic_pdf_ocr_failure_does_not_claim_no_card():
    image = io.BytesIO()
    Image.new('RGB', (400, 240), 'white').save(image, format='PNG')
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_image(page.rect, stream=image.getvalue())
        payload = base64.b64encode(pdf.tobytes()).decode()
    document = {'resourceType': 'DocumentReference', 'id': 'unknown', 'status': 'current',
                'subject': {'reference': 'Patient/synthetic'},
                'content': [{'attachment': {'contentType': 'application/pdf', 'data': payload}}]}

    def handler(request):
        rows = [] if request.url.params.get('type') else [document]
        return httpx.Response(200, json={'resourceType': 'Bundle',
                                         'entry': [{'resource': row} for row in rows]})

    async def run():
        with patch.object(ecw, 'settings', return_value=('client', 'https://ehr.example.test/fhir')), \
             patch.object(ecw, '_access_token', AsyncMock(return_value='synthetic-token')), \
             patch('app.insurance.golden._image_text', side_effect=golden.OCRServiceError('synthetic failure')):
            with pytest.raises(ecw.EcwBackendError, match='discovery is incomplete'):
                await ecw.insurance_cards('synthetic', transport=httpx.MockTransport(handler))
    asyncio.run(run())


def test_card_inside_ecw_patient_packet_returns_only_its_page():
    image = io.BytesIO()
    Image.new('RGB', (400, 240), 'white').save(image, format='PNG')
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_text((40, 40), 'Member ID Cards\nMember ID: ABC123456\nGroup Number: G12345')
        page.insert_image(fitz.Rect(40, 90, 240, 210), stream=image.getvalue())
        page.insert_image(fitz.Rect(250, 90, 450, 210), stream=image.getvalue())
        for _ in range(8):
            pdf.new_page().insert_text((40, 40), 'Private clinical summary, not an insurance card')
        packet = pdf.tobytes()

    document = {'resourceType': 'DocumentReference', 'id': 'packet', 'status': 'current',
                'subject': {'reference': 'Patient/synthetic'},
                'type': {'coding': [{'system': 'http://loinc.org', 'code': '103140-0'}]},
                'content': [{'attachment': {'contentType': 'application/pdf',
                                            'data': base64.b64encode(packet).decode()}}]}

    async def run():
        def handler(request):
            rows = [document] if request.url.params.get('type') != '64290-0' else []
            return httpx.Response(200, json={'resourceType': 'Bundle',
                                             'entry': [{'resource': row} for row in rows]})
        with patch.object(ecw, 'settings', return_value=('client', 'https://ehr.example.test/fhir')), \
             patch.object(ecw, '_access_token', AsyncMock(return_value='synthetic-token')):
            cards = await ecw.insurance_cards('synthetic', transport=httpx.MockTransport(handler))
            assert [item['id'] for item in cards] == ['packet:0:0']
            content, mime = await ecw.insurance_cards('synthetic', document_id='packet:0:0',
                                                       transport=httpx.MockTransport(handler))
            assert mime == 'application/pdf'
            with fitz.open(stream=content, filetype='pdf') as card:
                assert card.page_count == 2
                assert all(page.get_images() for page in card)
                assert 'Private clinical summary' not in card[0].get_text()
    asyncio.run(run())


def test_unlabeled_scanned_card_with_participant_and_group_ids_is_listed():
    def scan():
        image = Image.new('RGB', (1400, 900), 'white')
        output = io.BytesIO()
        image.save(output, format='PNG')
        return output.getvalue()

    with fitz.open() as pdf:
        front = pdf.new_page(width=700, height=450)
        front.insert_image(front.rect, stream=scan())
        back = pdf.new_page(width=700, height=450)
        back.insert_image(back.rect, stream=scan())
        card_bytes = pdf.tobytes()
    with fitz.open() as pdf:
        pdf.new_page().insert_text((40, 40), 'Group ID No.: G12345\nName: SAMPLE PATIENT\n'
                                   'Participant ID#: ABC123456\nType of Coverage\nRxBIN: 123456')
        plain_text_bytes = pdf.tobytes()

    def document(identifier, content):
        return {'resourceType': 'DocumentReference', 'id': identifier, 'status': 'current',
                'subject': {'reference': 'Patient/synthetic'},
                'type': {'coding': [{'system': 'http://loinc.org', 'code': '103140-0'}]},
                'content': [{'attachment': {'contentType': 'application/pdf',
                                            'data': base64.b64encode(content).decode()}}]}

    async def run():
        def handler(request):
            rows = [] if request.url.params.get('type') == '64290-0' else [
                document('plain', plain_text_bytes), document('scanned', card_bytes)]
            return httpx.Response(200, json={'resourceType': 'Bundle',
                                             'entry': [{'resource': row} for row in rows]})
        recognized = ('Medical Network\nGroup ID No.: G12345\nName: SAMPLE PATIENT\n'
                      'Participant ID#: ABC123456\nType of Coverage\nPharmacy Plan\nRxBIN: 123456')
        with patch.object(ecw, 'settings', return_value=('client', 'https://ehr.example.test/fhir')), \
             patch.object(ecw, '_access_token', AsyncMock(return_value='synthetic-token')), \
             patch('app.insurance.golden._image_text', return_value=recognized):
            cards = await ecw.insurance_cards('synthetic', transport=httpx.MockTransport(handler))
            assert [item['id'] for item in cards] == ['scanned:0']
            assert '_content' not in cards[0]
            ready = await ecw.insurance_cards('synthetic', include_bytes=True,
                                               transport=httpx.MockTransport(handler))
            assert ready[0]['_content'] == card_bytes
            content, mime = await ecw.insurance_cards('synthetic', document_id='scanned:0',
                                                       transport=httpx.MockTransport(handler))
            assert content == card_bytes and mime == 'application/pdf'
    asyncio.run(run())


def test_full_page_four_page_scan_returns_only_visually_confirmed_card_page():
    image = io.BytesIO()
    Image.new('RGB', (700, 900), 'white').save(image, format='PNG')
    with fitz.open() as packet:
        for _ in range(4):
            page = packet.new_page(width=700, height=900)
            page.insert_image(page.rect, stream=image.getvalue())
        content = packet.tobytes()
    with patch.dict('os.environ', {'INSURANCE_CARD_VISION': 'bedrock'}), \
         patch('app.insurance.ecw.ecw_card_vision.boto3.client'), \
         patch('app.insurance.ecw.ecw_card_vision._answer', side_effect=[
             {'card_pages': [3]}, {'insurance_id_card': True, 'page_kind': 'card'}]):
        found = visual_card_pages('application/pdf', content)
    assert found and len(found) == 1 and found[0][0] == 2
    with fitz.open(stream=found[0][1], filetype='pdf') as preview:
        assert preview.page_count == 1


def test_full_page_insurance_id_form_qualifies_but_eligibility_response_does_not():
    image = io.BytesIO()
    Image.new('RGB', (700, 900), 'white').save(image, format='PNG')
    with fitz.open() as packet:
        page = packet.new_page(width=700, height=900)
        page.insert_image(page.rect, stream=image.getvalue())
        content = packet.tobytes()
    with fitz.open(stream=content, filetype='pdf') as packet, \
         patch('app.insurance.golden._image_text', return_value='Insurance Card\nMember Number\nHealth Insurance'):
        assert scanned_card_pages(packet, content, hint=False) == [(None, content)]
    with fitz.open(stream=content, filetype='pdf') as packet, \
         patch('app.insurance.golden._image_text', return_value='Eligibility Response\nMember Number\nHealth Insurance Card'):
        assert scanned_card_pages(packet, content, hint=True) == []
    with fitz.open(stream=content, filetype='pdf') as packet, \
         patch('app.insurance.golden._image_text', return_value='Health Insurance Information'):
        assert scanned_card_pages(packet, content, hint=True) == []
    with patch.dict('os.environ', {'INSURANCE_CARD_VISION': 'bedrock'}), \
         patch('app.insurance.ecw.ecw_card_vision.boto3.client'), \
         patch('app.insurance.ecw.ecw_card_vision._answer', side_effect=[
             {'card_pages': [1]}, {'insurance_id_card': False, 'page_kind': 'insurance_form'}]):
        assert visual_card_pages('application/pdf', content) == []


def test_full_page_image_can_be_an_insurance_id_preview():
    image = io.BytesIO()
    Image.new('RGB', (700, 900), 'white').save(image, format='JPEG')
    with patch.dict('os.environ', {'INSURANCE_CARD_VISION': 'bedrock'}), \
         patch('app.insurance.ecw.ecw_card_vision.boto3.client'), \
         patch('app.insurance.ecw.ecw_card_vision._answer', side_effect=[
             {'insurance_id_card': True, 'page_kind': 'card'},
             {'insurance_id_card': False, 'page_kind': 'clinical'}]):
        assert visual_card_pages('image/jpeg', image.getvalue()) == [(None, image.getvalue())]
        assert visual_card_pages('image/jpeg', image.getvalue()) == []


def test_scan_continues_after_ocr_timeout_on_unrelated_page():
    image = io.BytesIO()
    Image.new('RGB', (700, 900), 'white').save(image, format='PNG')
    with fitz.open() as packet:
        for _ in range(3):
            page = packet.new_page(width=700, height=900)
            page.insert_image(page.rect, stream=image.getvalue())
        content = packet.tobytes()
    with fitz.open(stream=content, filetype='pdf') as packet, \
         patch('app.insurance.golden._image_text', side_effect=[
             golden.OCRServiceError('synthetic timeout'), 'Clinical page',
             'Name: SAMPLE PATIENT\nParticipant ID#: ABC123456\nGroup ID No.: G12345\n'
             'Type of Coverage\nMedical Network\nPharmacy Plan']):
        found = scanned_card_pages(packet, content, hint=False)
    assert found and [index for index, _ in found] == [2]


def test_image_only_long_packet_returns_only_late_visual_card_page():
    image = io.BytesIO()
    Image.new('RGB', (700, 900), 'white').save(image, format='PNG')
    with fitz.open() as packet:
        for _ in range(21):
            page = packet.new_page(width=700, height=900)
            page.insert_image(page.rect, stream=image.getvalue())
        content = packet.tobytes()
    with patch.dict('os.environ', {'INSURANCE_CARD_VISION': 'bedrock'}), \
         patch('app.insurance.ecw.ecw_card_vision.boto3.client'), \
         patch('app.insurance.ecw.ecw_card_vision._answer', side_effect=[
             {'card_pages': [21]}, {'insurance_id_card': True, 'page_kind': 'card'}]):
        found = visual_card_pages('application/pdf', content)
    assert found and [index for index, _ in found] == [20]
    with fitz.open(stream=found[0][1], filetype='pdf') as preview:
        assert preview.page_count == 1


def test_insurance_labeled_scan_is_checked_before_unrelated_image_documents():
    image = io.BytesIO()
    Image.new('RGB', (700, 900), 'white').save(image, format='PNG')
    with fitz.open() as pdf:
        page = pdf.new_page(width=700, height=900)
        page.insert_image(page.rect, stream=image.getvalue())
        content = base64.b64encode(pdf.tobytes()).decode()
    rows = [
        {'resourceType': 'DocumentReference', 'id': f'note-{index}', 'status': 'current',
         'subject': {'reference': 'Patient/synthetic'},
         'content': [{'attachment': {'contentType': 'application/pdf', 'data': content}}]}
        for index in range(7)
    ]
    rows.append({**rows[0], 'id': 'card', 'description': 'Insurance scan'})

    def handler(request):
        found = [] if request.url.params.get('type') == '64290-0' else rows
        return httpx.Response(200, json={'resourceType': 'Bundle',
                                         'entry': [{'resource': row} for row in found]})

    async def run():
        with patch.object(ecw, 'settings', return_value=('client', 'https://ehr.example.test/fhir')), \
             patch.object(ecw, '_access_token', AsyncMock(return_value='synthetic-token')), \
             patch('app.insurance.golden._image_text', return_value='Member Number\nHealth Plan') as ocr, \
             patch('app.insurance.ecw.ecw_insurance_evidence.visual_card_pages',
                   side_effect=lambda mime, data: [(None, data)]) as visual:
            cards = await ecw.insurance_cards('synthetic', transport=httpx.MockTransport(handler))
        assert [card['id'] for card in cards] == ['card:0']
        assert visual.call_count == 1
        assert ocr.call_count == 0
    asyncio.run(run())


def test_card_lookup_inspects_all_patient_documents_even_after_a_typed_card():
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_text((40, 40), 'Member ID Card\nSubscriber Name: SAMPLE PATIENT\n'
                         'Identification Number: ABC123456\nGroup Number: G12345\nRxBIN: 123456')
        card_bytes = pdf.tobytes()

    def document(identifier, code, data, *, patient='synthetic'):
        return {'resourceType': 'DocumentReference', 'id': identifier, 'status': 'current',
                'subject': {'reference': 'Patient/' + patient},
                'type': {'coding': [{'system': 'http://loinc.org', 'code': code}]},
                'content': [{'attachment': {'contentType': 'application/pdf',
                                            'data': base64.b64encode(data).decode()}}]}

    async def run():
        typed = document('typed', '64290-0', b'synthetic-typed-card')
        untyped = [document(f'note-{index}', '99999-9', b'not-a-pdf') for index in range(5)]
        untyped += [document('other-patient', '99999-9', card_bytes, patient='different'),
                    document('unlabeled-card', '99999-9', card_bytes)]
        untyped[-1]['type'] = None
        queries = []
        def handler(request):
            queries.append(request.url.params.get('type'))
            rows = [typed] if request.url.params.get('type') == '64290-0' else [] if request.url.params.get('type') else untyped
            return httpx.Response(200, json={'resourceType': 'Bundle',
                                             'entry': [{'resource': row} for row in rows]})
        with patch.object(ecw, 'settings', return_value=('client', 'https://ehr.example.test/fhir')), \
             patch.object(ecw, '_access_token', AsyncMock(return_value='synthetic-token')):
            cards = await ecw.insurance_cards('synthetic', transport=httpx.MockTransport(handler))
        assert [item['id'] for item in cards] == ['typed:0', 'unlabeled-card:0']
        assert queries == ['64290-0', '103140-0', None]
    asyncio.run(run())


def test_unreadable_patient_document_is_not_reported_as_no_card():
    async def run():
        document = {'resourceType': 'DocumentReference', 'id': 'unknown', 'status': 'current',
                    'subject': {'reference': 'Patient/synthetic'},
                    'content': [{'attachment': {'contentType': 'application/pdf', 'url': 'Binary/file'}}]}
        def handler(request):
            if request.url.path == '/fhir/Binary/file':
                return httpx.Response(403)
            rows = [document] if request.url.params.get('type') is None else []
            return httpx.Response(200, json={'resourceType': 'Bundle',
                                             'entry': [{'resource': row} for row in rows]})
        with patch.object(ecw, 'settings', return_value=('client', 'https://ehr.example.test/fhir')), \
             patch.object(ecw, '_access_token', AsyncMock(return_value='synthetic-token')):
            with pytest.raises(ecw.EcwBackendError, match='discovery is incomplete'):
                await ecw.insurance_cards('synthetic', transport=httpx.MockTransport(handler))
    asyncio.run(run())


def test_card_bytes_require_same_issuer_binary_and_clinical_documents_are_not_cards():
    async def run():
        document = {'resourceType': 'DocumentReference', 'id': 'card', 'status': 'current',
            'subject': {'reference': 'Patient/synthetic'},
            'type': {'coding': [{'system': 'http://loinc.org', 'code': '64290-0'}]},
            'content': [{'attachment': {'contentType': 'image/png', 'url': 'Binary/image'}}]}
        requests = []
        def handler(request):
            requests.append(request)
            if request.url.path == '/fhir/Binary/image':
                return httpx.Response(200, json={'resourceType': 'Binary', 'id': 'image', 'contentType': 'image/png',
                                                'data': base64.b64encode(b'synthetic-card-bytes').decode()})
            return httpx.Response(200, json={'resourceType': 'Bundle', 'entry': [{'resource': document}]})
        with patch.object(ecw, 'settings', return_value=('client', 'https://ehr.example.test/fhir')), \
             patch.object(ecw, '_access_token', AsyncMock(return_value='synthetic-token')) as token:
            data, _ = await ecw.insurance_cards('synthetic', document_id='card:0', transport=httpx.MockTransport(handler))
            assert data == b'synthetic-card-bytes'
            assert 'system/Binary.read' in token.call_args.args[3]
            assert sum(r.url.path == '/fhir/Binary/image' for r in requests) == 1
            requests.clear()
            document['type']['coding'][0]['code'] = '34133-9'
            document['content'][0]['attachment']['contentType'] = 'application/xml'
            assert await ecw.insurance_cards('synthetic', transport=httpx.MockTransport(handler)) == []
            assert not any('/Binary/' in r.url.path for r in requests)
    asyncio.run(run())


def test_card_lookup_uses_ecw_type_search_and_patient_bound_included_binary():
    async def run():
        document = {'resourceType': 'DocumentReference', 'id': 'card', 'status': 'current',
            'subject': {'reference': 'Patient/synthetic'},
            'type': {'coding': [{'system': 'http://loinc.org', 'code': '64290-0'}]},
            'content': [{'attachment': {'contentType': 'image/png', 'url': 'Binary/image'}}]}
        binary = {'resourceType': 'Binary', 'id': 'image', 'contentType': 'image/png',
                  'data': base64.b64encode(b'synthetic-card').decode()}
        def handler(request):
            assert request.url.path == '/fhir/DocumentReference'
            assert request.url.params['patient'] == 'synthetic'
            rows = [document, binary] if request.url.params.get('type') == '64290-0' else []
            return httpx.Response(200, json={'resourceType': 'Bundle', 'entry': [{'resource': row} for row in rows]})
        with patch.object(ecw, 'settings', return_value=('client', 'https://ehr.example.test/fhir')), \
             patch.object(ecw, '_access_token', AsyncMock(return_value='synthetic-token')) as token:
            cards = await ecw.insurance_cards('synthetic', transport=httpx.MockTransport(handler))
            data, _ = await ecw.insurance_cards('synthetic', document_id=cards[0]['id'], transport=httpx.MockTransport(handler))
            assert data == b'synthetic-card'
            assert all('system/Binary.read' not in call.args[3] for call in token.call_args_list)
            document['subject']['reference'] = 'Patient/someone-else'
            assert not await ecw.insurance_cards('synthetic', transport=httpx.MockTransport(handler))
    asyncio.run(run())


def test_card_lookup_checks_untyped_patient_view_after_unrelated_patient_documents():
    async def run():
        clinical_note = {'resourceType': 'DocumentReference', 'id': 'note', 'status': 'current',
            'subject': {'reference': 'Patient/synthetic'}, 'description': 'Clinical note',
            'content': [{'attachment': {'contentType': 'application/pdf', 'data': base64.b64encode(b'note').decode()}}]}
        card = {'resourceType': 'DocumentReference', 'id': 'untyped-card', 'status': 'current',
            'subject': {'reference': 'Patient/synthetic'}, 'description': 'Health insurance card',
            'content': [{'attachment': {'contentType': 'image/png', 'data': base64.b64encode(b'card').decode()}}]}
        queries = []
        def handler(request):
            queries.append(request.url.params.get('type'))
            rows = [] if request.url.params.get('type') == '64290-0' else [clinical_note] if request.url.params.get('type') == '103140-0' else [clinical_note, card]
            return httpx.Response(200, json={'resourceType': 'Bundle', 'entry': [{'resource': row} for row in rows]})
        with patch.object(ecw, 'settings', return_value=('client', 'https://ehr.example.test/fhir')), \
             patch.object(ecw, '_access_token', AsyncMock(return_value='synthetic-token')):
            cards = await ecw.insurance_cards('synthetic', transport=httpx.MockTransport(handler))
            data, mime = await ecw.insurance_cards('synthetic', document_id=cards[0]['id'], transport=httpx.MockTransport(handler))
        assert [row['id'] for row in cards] == ['untyped-card:0']
        assert (data, mime) == (b'card', 'image/png')
        assert queries == ['64290-0', '103140-0', None] * 2
    asyncio.run(run())


@pytest.mark.parametrize('filter_status', [400, 404])
def test_card_lookup_recovers_from_rejected_type_filter_using_patient_view(filter_status):
    async def run():
        card = {'resourceType': 'DocumentReference', 'id': 'patient-view-card', 'status': 'current',
            'subject': {'reference': 'Patient/synthetic'}, 'description': 'Insurance card',
            'content': [{'attachment': {'contentType': 'image/png',
                'data': base64.b64encode(b'synthetic-card').decode()}}]}
        queries = []
        def handler(request):
            document_type = request.url.params.get('type')
            queries.append(document_type)
            if document_type == '64290-0':
                return httpx.Response(filter_status, json={'resourceType': 'OperationOutcome'})
            rows = [] if document_type == '103140-0' else [card]
            return httpx.Response(200, json={'resourceType': 'Bundle',
                'entry': [{'resource': row} for row in rows]})
        with patch.object(ecw, 'settings', return_value=('client', 'https://ehr.example.test/fhir')), \
             patch.object(ecw, '_access_token', AsyncMock(return_value='synthetic-token')):
            cards = await ecw.insurance_cards('synthetic', transport=httpx.MockTransport(handler))
            data, mime = await ecw.insurance_cards('synthetic', document_id=cards[0]['id'],
                                                   transport=httpx.MockTransport(handler))
        assert [row['id'] for row in cards] == ['patient-view-card:0']
        assert (data, mime) == (b'synthetic-card', 'image/png')
        assert queries == ['64290-0', '103140-0', None] * 2
    asyncio.run(run())


def test_card_lookup_preserves_denied_primary_document_access():
    async def run():
        queries = []
        def handler(request):
            queries.append(request.url.params.get('type'))
            return httpx.Response(403)
        with patch.object(ecw, 'settings', return_value=('client', 'https://ehr.example.test/fhir')), \
             patch.object(ecw, '_access_token', AsyncMock(return_value='synthetic-token')):
            with pytest.raises(ecw.EcwBackendError):
                await ecw.insurance_cards('synthetic', transport=httpx.MockTransport(handler))
        assert queries == ['64290-0']
    asyncio.run(run())


def test_card_lookup_reads_unique_ecw_included_binary_with_different_id():
    async def run():
        document = {'resourceType': 'DocumentReference', 'id': 'card', 'status': 'current',
            'subject': {'reference': 'Patient/synthetic'},
            'type': {'coding': [{'system': 'http://loinc.org', 'code': '64290-0'}]},
            'content': [{'attachment': {'contentType': 'image/png', 'url': 'Binary/card'}}]}
        binary = {'resourceType': 'Binary', 'id': 'included-image', 'contentType': 'image/png',
                  'data': base64.b64encode(b'synthetic-card').decode()}
        def handler(request):
            assert request.url.path == '/fhir/DocumentReference'
            rows = [document, binary] if request.url.params.get('type') == '64290-0' else []
            return httpx.Response(200, json={'resourceType': 'Bundle', 'entry': [
                {'resource': row, 'search': {'mode': 'match' if row is document else 'include'}} for row in rows]})
        with patch.object(ecw, 'settings', return_value=('client', 'https://ehr.example.test/fhir')), \
             patch.object(ecw, '_access_token', AsyncMock(return_value='synthetic-token')) as token:
            cards = await ecw.insurance_cards('synthetic', transport=httpx.MockTransport(handler))
            data, mime = await ecw.insurance_cards('synthetic', document_id=cards[0]['id'], transport=httpx.MockTransport(handler))
        assert (data, mime) == (b'synthetic-card', 'image/png')
        assert all('system/Binary.read' not in call.args[3] for call in token.call_args_list)
    asyncio.run(run())


def test_card_lookup_does_not_assign_ambiguous_included_binary():
    async def run():
        documents = [
            {'resourceType': 'DocumentReference', 'id': name, 'status': 'current',
             'subject': {'reference': 'Patient/synthetic'},
             'type': {'coding': [{'system': 'http://loinc.org', 'code': '64290-0'}]},
             'content': [{'attachment': {'contentType': 'image/png', 'url': f'Binary/{name}'}}]}
            for name in ('front', 'back')]
        included = {'resourceType': 'Binary', 'id': 'unrelated', 'contentType': 'image/png',
                    'data': base64.b64encode(b'wrong-image').decode()}
        requested = []
        def handler(request):
            requested.append(request.url.path)
            if request.url.path == '/fhir/Binary/front':
                return httpx.Response(200, json={'resourceType': 'Binary', 'id': 'front',
                    'contentType': 'image/png', 'data': base64.b64encode(b'correct-front').decode()})
            rows = documents + [included] if request.url.params.get('type') == '64290-0' else []
            return httpx.Response(200, json={'resourceType': 'Bundle',
                'entry': [{'resource': row} for row in rows]})
        with patch.object(ecw, 'settings', return_value=('client', 'https://ehr.example.test/fhir')), \
             patch.object(ecw, '_access_token', AsyncMock(return_value='synthetic-token')) as token:
            data, _ = await ecw.insurance_cards('synthetic', document_id='front:0', transport=httpx.MockTransport(handler))
        assert data == b'correct-front'
        assert '/fhir/Binary/front' in requested
        assert 'system/Binary.read' in token.call_args.args[3]
    asyncio.run(run())


def test_card_lookup_does_not_pair_binary_from_another_search():
    async def run():
        document = {'resourceType': 'DocumentReference', 'id': 'card', 'status': 'current',
            'subject': {'reference': 'Patient/synthetic'},
            'type': {'coding': [{'system': 'http://loinc.org', 'code': '64290-0'}]},
            'content': [{'attachment': {'contentType': 'image/png', 'url': 'Binary/card'}}]}
        unrelated = {'resourceType': 'Binary', 'id': 'other', 'contentType': 'image/png',
                     'data': base64.b64encode(b'wrong-image').decode()}
        def handler(request):
            if request.url.path == '/fhir/Binary/card':
                return httpx.Response(200, json={'resourceType': 'Binary', 'id': 'card',
                    'contentType': 'image/png', 'data': base64.b64encode(b'correct-image').decode()})
            row = document if request.url.params.get('type') == '64290-0' else unrelated
            return httpx.Response(200, json={'resourceType': 'Bundle', 'entry': [{'resource': row}]})
        with patch.object(ecw, 'settings', return_value=('client', 'https://ehr.example.test/fhir')), \
             patch.object(ecw, '_access_token', AsyncMock(return_value='synthetic-token')):
            data, _ = await ecw.insurance_cards('synthetic', document_id='card:0', transport=httpx.MockTransport(handler))
        assert data == b'correct-image'
    asyncio.run(run())


def test_enabled_card_read_survives_denied_optional_documents_and_uses_narrow_scope():
    async def run():
        document = {'resourceType': 'DocumentReference', 'id': 'card', 'status': 'current',
            'subject': {'reference': 'Patient/synthetic'},
            'type': {'coding': [{'system': 'http://loinc.org', 'code': '64290-0'}]},
            'content': [{'attachment': {'contentType': 'image/png', 'data': base64.b64encode(b'card').decode()}}]}
        def handler(request):
            if request.url.params.get('type') == '103140-0':
                return httpx.Response(403)
            return httpx.Response(200, json={'resourceType': 'Bundle', 'entry': [{'resource': document}]})
        with patch.object(ecw, 'settings', return_value=('client', 'https://ehr.example.test/fhir')), \
             patch.object(ecw, '_access_token', AsyncMock(return_value='synthetic-token')) as token:
            data, mime = await ecw.insurance_cards('synthetic', document_id='card:0', transport=httpx.MockTransport(handler))
        assert (data, mime) == (b'card', 'image/png')
        assert token.call_args.args[3] == ('system/DocumentReference.read',)
    asyncio.run(run())


@pytest.mark.parametrize('document_type,status', [('53245-7', 'current'), ('64290-0', 'superseded')])
def test_government_ids_and_superseded_cards_are_not_current_insurance(document_type, status):
    async def run():
        document = {'resourceType': 'DocumentReference', 'id': 'doc', 'status': status,
            'subject': {'reference': 'Patient/synthetic'}, 'description': 'Insurance card',
            'type': {'coding': [{'system': 'http://loinc.org', 'code': document_type}]},
            'content': [{'attachment': {'contentType': 'image/png', 'url': 'Binary/image'}}]}
        def handler(request):
            assert request.url.path == '/fhir/DocumentReference'
            return httpx.Response(200, json={'resourceType': 'Bundle', 'entry': [{'resource': document}]})
        with patch.object(ecw, 'settings', return_value=('client', 'https://ehr.example.test/fhir')), \
             patch.object(ecw, '_access_token', AsyncMock(return_value='synthetic-token')):
            assert await ecw.insurance_cards('synthetic', transport=httpx.MockTransport(handler)) == []
    asyncio.run(run())


@contextmanager
def captured():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    token = request_id.set(str(uuid4()))
    logger.addHandler(handler)
    try:
        yield stream
    finally:
        logger.removeHandler(handler)
        request_id.reset(token)


@pytest.mark.parametrize("failure,reason,status", [
    ("http", "upstream_http_error", 408),
    ("read", "read_timeout", None),
    ("cancel", "cancelled", None),
])
def test_resource_failures_record_cause_and_query_shape_without_values(failure, reason, status):
    async def handler(request):
        if failure == "read":
            raise httpx.ReadTimeout("Pat Example 1990-01-01 secret-token", request=request)
        if failure == "cancel":
            await asyncio.sleep(1)
        return httpx.Response(408, json={"resourceType": "OperationOutcome", "issue": [
            {"diagnostics": "Pat Example 1990-01-01 secret-token"}]})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises((ecw.EcwBackendError, httpx.ReadTimeout, asyncio.TimeoutError)):
                await asyncio.wait_for(ecw._search(client, "https://ehr.example.test/fhir", "secret-token", "Patient",
                    {"given": "Pat", "family": "Example", "birthdate": "1990-01-01"}), 0.01)

    with captured() as stream:
        asyncio.run(run())
    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [row["event"] for row in events] == ["ecw_stage_started", "ecw_stage_failed"]
    failed = events[-1]
    assert failed["reason_code"] == reason
    assert failed.get("http_status") == status
    assert failed["resource"] == "patient" and failed["query_kind"] == "given_family_birthdate"
    assert failed["page"] == 1 and failed["duration_ms"] >= 0
    assert failed["request_id"] == events[0]["request_id"]
    for value in ("Pat", "Example", "1990-01-01", "secret-token", "https://"):
        assert value not in stream.getvalue()


@pytest.mark.parametrize('body,expected', [
    ({'error': 'invalid_scope', 'error_description': 'private patient and token details'}, 'oauth_invalid_scope'),
    ({'error': 'arbitrary-provider-secret', 'error_description': 'private patient and token details'}, 'upstream_http_error'),
])
def test_token_failure_logs_only_an_allowlisted_oauth_reason(body, expected):
    metadata = {'rest': [{'security': {'extension': [{'url': 'oauth-uris', 'extension': [
        {'url': 'token', 'valueUri': 'https://ehr.example.test/token'}]}]}}]}

    async def handler(request):
        return (httpx.Response(200, json=metadata) if request.url.path.endswith('/metadata') else
                httpx.Response(400, json=body))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch.object(ecw.ecw, '_client_assertion', return_value='synthetic'):
                with pytest.raises(ecw.EcwBackendError):
                    await ecw._access_token(client, 'client', 'https://ehr.example.test/fhir',
                                             ('system/CoverageEligibilityResponse.read',))

    with captured() as stream:
        asyncio.run(run())
    failed = [json.loads(line) for line in stream.getvalue().splitlines() if 'ecw_stage_failed' in line]
    assert len(failed) == 1
    assert failed[0]['reason_code'] == expected and failed[0]['http_status'] == 400
    assert 'private patient' not in stream.getvalue()
    assert 'arbitrary-provider-secret' not in stream.getvalue()


def test_overall_deadline_identifies_patient_stage_after_successful_authorization():
    async def handler(request):
        if request.url.path.endswith("/metadata"):
            return httpx.Response(200, json={"rest": [{"security": {"extension": [
                {"url": "oauth-uris", "extension": [{"url": "token", "valueUri": "https://ehr.example.test/token"}]}]}}]})
        if request.url.path == "/token":
            return httpx.Response(200, json={"access_token": "secret-token"})
        await asyncio.sleep(1)
        return httpx.Response(200, json={"entry": []})

    async def run():
        with patch.object(ecw, "settings", return_value=("client", "https://ehr.example.test/fhir")), \
                patch.object(ecw.ecw, "_client_assertion", return_value="secret-assertion"), \
                patch.object(ecw, "LOOKUP_TIMEOUT_SECONDS", 0.05):
            with pytest.raises(ecw.EcwBackendError, match="patient verification") as error:
                await ecw.lookup_patient_and_appointments({}, {}, transport=httpx.MockTransport(handler))
            assert error.value.reason_code == "lookup_deadline"
            assert error.value.stage == "patient_identity"

    with captured() as stream:
        asyncio.run(run())
    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    completed = [row["stage"] for row in events if row["event"] == "ecw_stage_completed"]
    assert completed == ["metadata", "assertion_signing", "token_exchange"]
    assert events[-2]["reason_code"] == "cancelled"
    assert events[-2]["resource"] == "patient"
    assert events[-1]["event"] == "ecw_lookup_deadline"
    assert events[-1]["stage"] == "patient_identity"
    assert "secret-token" not in stream.getvalue() and "secret-assertion" not in stream.getvalue()


def test_commercial_appointment_support_reference_is_logged_on_failure():
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.get("/api/doctor/insurance/commercial/appointments")

    with captured() as stream, patch("app.api.routers.commercial_estimator._session",
                                    new=AsyncMock(side_effect=HTTPException(502, "Synthetic read failure"))):
        response = asyncio.run(run())
    assert response.status_code == 502
    completed = json.loads(stream.getvalue().splitlines()[-1])
    assert completed["stage"] == "appointment_list"
    assert completed["http_status"] == response.status_code
    assert completed["request_id"] == response.headers["X-ClinicForce-Request-ID"]


def test_concurrent_card_discovery_serializes_memory_intensive_inspections():
    import threading
    import time
    from app.insurance.ecw import ecw_insurance_evidence

    lock = threading.Lock()
    active = maximum_active = 0

    def inspect(_mime, data):
        nonlocal active, maximum_active
        with lock:
            active += 1
            maximum_active = max(maximum_active, active)
        time.sleep(.04)
        with lock:
            active -= 1
        return [(None, data)]

    def handler(request):
        patient = request.url.params['patient']
        documents = [{'resourceType': 'DocumentReference', 'id': f'doc-{i}', 'status': 'current',
                      'subject': {'reference': f'Patient/{patient}'}, 'description': 'Insurance information',
                      'content': [{'attachment': {'contentType': 'image/png', 'data': base64.b64encode(b'synthetic').decode()}}]}
                     for i in range(2)] if request.url.params.get('type') != '64290-0' else []
        return httpx.Response(200, json={'resourceType': 'Bundle', 'entry': [{'resource': row} for row in documents]})

    async def run():
        with patch.object(ecw, 'settings', return_value=('client', 'https://ehr.example.test/fhir')), \
             patch.object(ecw, '_access_token', AsyncMock(return_value='synthetic-token')), \
             patch.object(ecw_insurance_evidence, 'visual_card_pages', side_effect=inspect):
            results = await asyncio.gather(*(ecw.insurance_cards(patient, transport=httpx.MockTransport(handler))
                                             for patient in ('synthetic-a', 'synthetic-b')))
        assert all(len(cards) == 2 for cards in results)
        assert maximum_active == 1
    asyncio.run(run())
