"""A payer correction needs an exact visit and a unique returned policy."""
import asyncio
from copy import deepcopy
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from app.api.routers import commercial_estimator  # noqa: F401
from app.api.routers.commercial_flow.commercial_recent_stedi import (
    CHECKS_URL, _corrected_inputs, _policy_keys, _recent_candidates,
    _verified_documents, recover_recent_stedi_check,
)


NOW = datetime(2026, 12, 7, 5, 0, tzinfo=timezone.utc)
PROVIDER = {'rendering_npi': '1234567890', 'rendering_first': 'Ada',
            'rendering_last': 'Clinician', 'billing_npi': '0000000000'}
CASE = {'previsit_context': {
    'payer_id': 'KMQTZ',
    'inputs': {'service_date': '2026-12-08', 'member_id': 'OLD123',
               'patient': {'patient_first_name': 'Jane', 'patient_last_name': 'Smit',
                           'patient_birth_date': '1977-04-11'},
               'subscriber': {'firstName': 'Jane', 'lastName': 'Smit', 'birthDate': '1977-04-11'},
               'relationship': '18'},
    'source': {'rendering_provider': {'npi': '1234567890'}}}}


def _metadata(**changes):
    return {'id': 'ec_550e8400-e29b-41d4-a716-446655440000',
            'createdAt': '2026-12-07T04:50:00Z', 'outcome': {'checkResult': 'ACTIVE'},
            'provider': {'npi': '1234567890'}, 'dateOfService': '20261208',
            'subscriberDateOfBirth': '19770411', 'subscriberFirstName': 'Jane',
            'subscriberLastName': 'Smith', 'payerId': 'KMQTZ',
            'requestPayerId': '87726', 'responsePayerId': '87726',
            'serviceCodes': ['73'], **changes}


def _documents():
    request = {'tradingPartnerServiceId': '87726', 'provider': {'npi': '1234567890'},
               'encounter': {'dateOfService': '20261208', 'serviceTypeCodes': ['73']},
               'subscriber': {'firstName': 'Jane', 'lastName': 'Smith',
                              'dateOfBirth': '19770411'}}
    response = {'tradingPartnerServiceId': '87726', 'errors': [],
                'subscriber': {'firstName': 'Jane', 'lastName': 'Smith',
                               'dateOfBirth': '19770411', 'memberId': 'NEW456'}}
    return request, response


def test_recent_stedi_check_uses_one_surname_edit_and_visit_anchors():
    assert _recent_candidates([_metadata()], CASE, PROVIDER, NOW)
    for change in ({'subscriberFirstName': 'Other'}, {'subscriberDateOfBirth': '19770412'},
                   {'dateOfService': '20261209'},
                   {'outcome': {'checkResult': 'INACTIVE'}},
                   {'subscriberLastName': 'SomeoneElse'}):
        assert not _recent_candidates([_metadata(**change)], CASE, PROVIDER, NOW)
    assert not _recent_candidates([_metadata(provider={'npi': '2222222222'})], CASE, PROVIDER, NOW)
    assert _recent_candidates([_metadata(provider={'npi': '2222222222'})], CASE,
                              {**PROVIDER, 'billing_npi': '2222222222'}, NOW)
    assert _recent_candidates([_metadata(createdAt='2026-12-05T05:00:00Z')], CASE, PROVIDER, NOW)
    assert not _recent_candidates([_metadata(createdAt='2026-12-04T04:59:59Z')], CASE, PROVIDER, NOW)


def test_full_stedi_documents_bind_corrected_member_before_use():
    request, response = _documents()
    assert _verified_documents(request, response, CASE, PROVIDER)
    assert not _verified_documents(request, {**response, 'subscriber': {
        **response['subscriber'], 'dateOfBirth': '19770412'}}, CASE, PROVIDER)
    assert not _verified_documents({**request, 'subscriber': {
        **request['subscriber'], 'memberId': 'OTHER'}}, response, CASE, PROVIDER)
    assert not _verified_documents({**request, 'encounter': {'dateOfService': '20261209'}},
                                   response, CASE, PROVIDER)
    corrected = _corrected_inputs(CASE['previsit_context']['inputs'], response)
    assert corrected['member_id'] == 'NEW456'
    assert corrected['patient']['patient_last_name'] == 'Smith'
    assert CASE['previsit_context']['inputs']['member_id'] == 'OLD123'
    with_stale_hints = {**CASE['previsit_context']['inputs'],
                        'group_number': 'OLDGROUP', 'plan_number': 'OLDPLAN'}
    assert 'group_number' not in _corrected_inputs(with_stale_hints, response)
    assert 'plan_number' not in _corrected_inputs(with_stale_hints, response)
    with_group = {**response, 'subscriber': {**response['subscriber'], 'groupNumber': 'NEWGROUP'}}
    assert _corrected_inputs(with_stale_hints, with_group)['group_number'] == 'NEWGROUP'


def test_legacy_and_current_route_aliases_are_one_member_policy():
    _, legacy = _documents()
    modern = {**legacy, 'payerId': 'KMQTZ'}
    assert len(_policy_keys([(_metadata(), legacy), (_metadata(), modern)])) == 1
    second = {**modern, 'subscriber': {**modern['subscriber'], 'memberId': 'OTHER'}}
    assert len(_policy_keys([(_metadata(), legacy), (_metadata(), second)])) == 2


def test_completed_empty_discovery_recovers_unique_recent_stedi_policy():
    case = deepcopy(CASE)
    case.update(id='case', previsit={'request_state': 'rejected'},
                previsit_discovery={'request_state': 'complete', 'outcome': 'no_match',
                                    'raw_candidate_count': 0})
    case['previsit_context']['source']['active_coverages'] = 1
    case['previsit_context']['source']['coverage_id'] = 'coverage'
    case['previsit_context']['inputs']['_selected_service_types'] = ['73']
    case['previsit_context']['result'] = {'eligibility_failure': {'codes': ['71']},
                                         'payer': 'UnitedHealthcare'}
    row = _metadata(createdAt=datetime.now(timezone.utc).isoformat())
    request, response = _documents()

    class Reply:
        def __init__(self, value): self.value = value
        def raise_for_status(self): pass
        def json(self): return self.value

    class Client:
        async def __aenter__(self): return self
        async def __aexit__(self, *_): pass
        async def get(self, url, **_):
            return Reply({'items': [row]} if url == CHECKS_URL else
                         {'document': request if url.endswith('/request') else response})

    send = AsyncMock()
    with patch('app.api.routers.commercial_flow.commercial_recent_stedi._api._save',
               side_effect=lambda value, *_: value), \
         patch('app.api.routers.commercial_flow.commercial_recent_stedi._api.stedi_financial.credentials',
               return_value='synthetic-key'), \
         patch('app.api.routers.commercial_flow.commercial_recent_stedi._api.httpx.AsyncClient',
               return_value=Client()), \
         patch('app.api.routers.commercial_flow.commercial_recent_stedi._api._previsit_benefits',
               return_value={'active': True, 'service_date_matches': True}), \
         patch('app.api.routers.commercial_flow.commercial_previsit_submit.submit_previsit_eligibility',
               send):
        asyncio.run(recover_recent_stedi_check(case, {'practice_id': 'clinic'}, PROVIDER))
    assert send.await_count == 1
    assert send.await_args.kwargs['inputs']['member_id'] == 'NEW456'
    assert send.await_args.kwargs['inputs']['patient']['patient_last_name'] == 'Smith'
    assert case['stedi_identity_correction']['state'] == 'review'


def test_general_check_sends_one_new_service_inquiry_with_corrected_identity():
    case = deepcopy(CASE)
    case.update(id='case', previsit={'request_state': 'rejected'},
                previsit_discovery={'request_state': 'complete', 'outcome': 'no_match',
                                    'raw_candidate_count': 0})
    case['previsit_context']['source'].update(active_coverages=1, coverage_id='coverage')
    case['previsit_context']['inputs']['_selected_service_types'] = ['73']
    case['previsit_context']['result'] = {'eligibility_failure': {'codes': ['71']},
                                         'payer': 'UnitedHealthcare'}
    row = _metadata(createdAt=datetime.now(timezone.utc).isoformat(),
                    provider={'npi': '0000000000'})
    request, response = _documents()
    request['provider']['npi'] = '0000000000'

    class Reply:
        def __init__(self, value): self.value = value
        def raise_for_status(self): pass
        def json(self): return self.value

    class Client:
        async def __aenter__(self): return self
        async def __aexit__(self, *_): pass
        async def get(self, url, **_):
            return Reply({'items': [row]} if url == CHECKS_URL else
                         {'document': request if url.endswith('/request') else response})

    send = AsyncMock()
    provider = {**PROVIDER, 'organization_name': 'Example Clinic'}
    with patch('app.api.routers.commercial_flow.commercial_recent_stedi._api._save',
               side_effect=lambda value, *_: value), \
         patch('app.api.routers.commercial_flow.commercial_recent_stedi._api.stedi_financial.credentials',
               return_value='synthetic-key'), \
         patch('app.api.routers.commercial_flow.commercial_recent_stedi._api.httpx.AsyncClient',
               return_value=Client()), \
         patch('app.api.routers.commercial_flow.commercial_recent_stedi._api._previsit_benefits',
               return_value={'active': True, 'service_date_matches': True}), \
         patch('app.api.routers.commercial_flow.commercial_previsit_submit.submit_previsit_eligibility',
               send):
        asyncio.run(recover_recent_stedi_check(case, {'practice_id': 'clinic'}, provider))
    send.assert_awaited_once()
    arguments = send.await_args.kwargs
    assert arguments['body']['subscriber']['memberId'] == 'NEW456'
    assert arguments['body']['provider']['npi'] == '1234567890'
    assert arguments['body']['subscriber']['name']['person']['lastName'] == 'Smith'
    assert {x['value'] for x in arguments['body']['encounter']['services']} == {'73', '30'}
    assert case['stedi_identity_correction']['state'] == 'review'
