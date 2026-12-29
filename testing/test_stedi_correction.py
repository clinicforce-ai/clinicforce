"""Synthetic payer corrections, including failure and replay boundaries."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.api.routers.commercial_flow.commercial_previsit_correction import corrected_post
from app.insurance import prebooking_identity, prebooking_transaction_lookup, stedi_correction


PAYER = {'stediId': 'KMQTZ', 'primaryPayerId': '87726'}
BODY = {
    'payerId': 'KMQTZ', 'provider': {'npi': '1234567890'},
    'encounter': {'dates': {'service': {'start': '2026-12-01'}}, 'services': [{'system': 'STC', 'value': '98'}]},
    'subscriber': {'name': {'person': {'firstName': 'Pat', 'lastName': 'Example'}},
                   'dateOfBirth': '1980-01-01', 'memberId': 'M123'},
}
REPLY = {'payerId': '87726', 'subscriber': {'firstName': 'Pat', 'lastName': 'Example Smith',
                                          'dateOfBirth': '19800101', 'memberId': 'M123'}}


def test_corrected_payload_keeps_provider_and_visit_and_combines_changes():
    body = deepcopy(BODY)
    body['subscriber'].update(gender='MALE', address={'city': 'Oldtown'},
                              additionalInformation={'groupNumber': 'A', 'planNumber': 'B'})
    original = deepcopy(body)
    reply = deepcopy(REPLY)
    reply['subscriber'].update(gender='FEMALE', address={'city': 'Newtown'},
                               groupNumber='C', planNumber='D')
    change = stedi_correction.correction(body, reply, PAYER)
    assert body == original
    assert change.body['provider'] == body['provider']
    assert change.body['encounter'] == body['encounter']
    assert change.body['subscriber']['additionalInformation'] == {'groupNumber': 'C', 'planNumber': 'D'}
    assert change.body['subscriber']['address'] == {'city': 'Newtown'}
    assert change.body['subscriber']['gender'] == 'FEMALE'
    assert stedi_correction.confirms(change, reply, PAYER)
    assert not stedi_correction.confirms(change, REPLY, PAYER)


@pytest.mark.parametrize('field,value', [('firstName', 'Other'), ('memberId', 'OTHER'),
                                         ('dateOfBirth', '1990-02-02'), ('dateOfBirth', 'invalid')])
def test_no_cross_patient_correction(field, value):
    reply = deepcopy(REPLY)
    reply['subscriber'][field] = value
    assert stedi_correction.correction(BODY, reply, PAYER) is None


@pytest.mark.parametrize('field,value', [('payerId', 'OTHER'), ('provider', {'npi': '123'}),
                                         ('_ecw_response', True), ('errors', [{'code': '72'}]),
                                         ('dependents', [{}]), ('subscriber', None)])
def test_reject_unbound_sources(field, value):
    assert stedi_correction.correction(BODY, {**REPLY, field: value}, PAYER) is None


def test_no_new_request_for_formatting():
    reply = deepcopy(REPLY)
    reply['subscriber'].update(lastName='EXAMPLE', memberId='M-123')
    assert stedi_correction.correction(BODY, reply, PAYER) is None


@pytest.mark.parametrize('field,value', [('memberId', 'M456'), ('dateOfBirth', '1981-01-01'),
                                         ('firstName', 'Patrick')])
def test_one_changed_identifier_with_other_anchors(field, value):
    reply = deepcopy(REPLY)
    reply['subscriber'].update(lastName='Example')
    reply['subscriber'][field] = value
    change = stedi_correction.correction(BODY, reply, PAYER)
    assert stedi_correction.confirms(change, reply, PAYER)


def test_dependent_correction_preserves_subscriber():
    body = deepcopy(BODY)
    body['dependent'] = body['subscriber'].copy()
    body['subscriber'] = {'name': {'person': {'firstName': 'Sam', 'lastName': 'Parent'}},
                          'memberId': 'M123', 'dateOfBirth': '1950-02-01'}
    reply = {'payerId': '87726', 'subscriber': body['subscriber'], 'dependent': REPLY['subscriber']}
    change = stedi_correction.correction(body, reply, PAYER)
    assert change.fields == ('dependent.lastName',)
    assert change.body['subscriber'] == body['subscriber']
    assert stedi_correction.confirms(change, reply, PAYER)


def test_disagreement_on_followup_stops_before_collection():
    change = stedi_correction.correction(BODY, REPLY, PAYER)
    client = SimpleNamespace(post=AsyncMock(return_value=httpx.Response(200, json=BODY)))
    api = SimpleNamespace(STEDI_URL='https://example.invalid', run_in_threadpool=AsyncMock(return_value={'revision': 2}), _save=None)
    case = {'previsit': {'request_state': 'pending'}, 'previsit_raw_object_key': 'original', 'previsit_raw_sha256': 'hash'}
    result = {}
    _, payload = asyncio.run(corrected_post(api, client, {}, change, PAYER, case, {}, result, None))
    assert payload['status'] == 'REJECTED'
    assert not result
    assert case['revision'] == 2
    assert client.post.await_count == 1
    assert case['previsit']['correction']['request_sha256'] == change.fingerprint


def test_prebooking_fresh_request_bypasses_retained_ecw_identity():
    chart = {'member_id': 'M123', 'birth_date': '1980-01-01', 'given_name': 'Pat', 'family_name': 'Example'}
    details = {**chart, '_recovered_ecw_policy': chart}
    client = SimpleNamespace(check=AsyncMock(return_value={'outcome': 'complete', 'payload': REPLY}))
    reply = asyncio.run(prebooking_transaction_lookup.check_eligibility(
        client, BODY, details, PAYER, '2026-12-01', enabled=True, targeted=False,
        preloaded={'outcome': 'complete', 'payload': {**REPLY, 'id': 'original'}}, retry_number=0))
    assert reply['outcome'] == 'complete'
    assert reply['receipt_ids'] == ['original']
    assert details['family_name'] == 'Example Smith'
    assert chart['family_name'] == 'Example'
    assert client.check.await_count == 1
    assert client.check.await_args.args[0]['subscriber']['name']['person']['lastName'] == 'Example Smith'
    assert prebooking_identity.registration_mismatch(details, chart, details)
    assert not prebooking_identity.registration_mismatch(details, {**chart, 'member_id': 'OTHER'}, details)
