"""Card continuation and durable recovery reservation share one transaction."""
import json
from datetime import datetime, timezone

import pytest

from app.core import clinic_store, intake_links_store, patient_store, prebooking_card_resume_store as card, prebooking_recovery_store as jobs, staff_store
from test_prebooking_recovery_jobs import isolated


@pytest.fixture
def card_link(isolated, monkeypatch):
    monkeypatch.setattr(staff_store, '_schema_initialized', False)
    monkeypatch.setattr(staff_store, '_bootstrap_initialized', False)
    monkeypatch.setattr(clinic_store, '_schema_initialized', False)
    monkeypatch.setattr(intake_links_store, '_schema_initialized', False)
    monkeypatch.setenv('STAFF_BOOTSTRAP_CREDENTIALS', json.dumps({'username': 'durable-card', 'password': 'synthetic-upload-password',
        'practice_id': 'card-clinic', 'practice_name': 'Synthetic Clinic', 'display_name': 'Operator'}))
    staff_store.ensure_bootstrap()
    actor, _ = staff_store.authenticate('durable-card', 'synthetic-upload-password', 'fixture-address')
    clinic_store.get_for_practice(actor['practice_id'], 'Synthetic Clinic')
    clinic_store.set_npi(actor['practice_id'], '1234567893')
    clinic = clinic_store.get_for_practice(actor['practice_id'], 'Synthetic Clinic')
    request = {'birth_date': '1980-01-01', 'payer_id': 'QDTRP', 'member_id': 'SYNTHETIC'}
    link, _ = intake_links_store.create_link(clinic, actor, prebooking_request=request)
    with intake_links_store._connection() as db:
        db.execute("UPDATE insurance_upload_links SET status='received',submitted_at=now()::text WHERE id=%s", (link['id'],))
    return actor, request, link['id']


def age_claim(link_id):
    with intake_links_store._connection() as db:
        db.execute("""UPDATE insurance_upload_links SET prebooking_resume=prebooking_resume ||
            jsonb_build_object('started_at',now()-INTERVAL '4 minutes') WHERE id=%s""", (link_id,))


def test_reclaim_before_reservation_and_linked_job_remains_visible(card_link):
    actor, request, link_id = card_link
    old = card.ready()[0]
    assert card.claim(old, durable=True)
    assert old['prebooking_resume']['request'] == request
    old_actor = {**actor, 'prebooking_resume_link': link_id, 'prebooking_resume_claim': old['prebooking_resume']['claim_token']}
    age_claim(link_id)
    assert not card.ready()
    recovered = card.ready(allow_reclaim=True)[0]
    assert card.claim(recovered, durable=True)
    assert recovered['prebooking_resume']['claim_token'] != old_actor['prebooking_resume_claim']
    with pytest.raises(RuntimeError):
        jobs.reserve(request, old_actor, 'stale')
    new_actor = {**actor, 'prebooking_resume_link': link_id, 'prebooking_resume_claim': recovered['prebooking_resume']['claim_token']}
    job, created = jobs.reserve(request, new_actor, 'corrected')
    assert created
    linked = intake_links_store.owned_request(link_id, actor['practice_id'])
    assert linked['prebooking_resume']['recovery_job_id'] == job['id']
    assert 'request' not in linked['prebooking_resume']
    age_claim(link_id)
    assert not card.ready(allow_reclaim=True)
    assert card.status(intake_links_store.owned_request(link_id, actor['practice_id']))['state'] == 'checking'
    assert jobs.reserve(request, new_actor, 'corrected')[0]['id'] == job['id']
    # Neither the previous claim nor a failing continuation can publish while the durable job owns it.
    card.finish(old, 'checking', 'review_submission')
    card.finish(recovered, 'checking', 'review_submission')
    assert card.status(intake_links_store.owned_request(link_id, actor['practice_id']))['state'] == 'checking'
    result = {'collection': {'amount_cents': 6000}}
    assert jobs.finish(job, result)
    assert card.status(intake_links_store.owned_request(link_id, actor['practice_id'])) == {'state': 'complete', 'result': result}
    card.finish({'id': link_id, 'practice_id': actor['practice_id'], 'recovery_job_id': 'other-job'}, 'checking', 'review_submission')
    assert card.status(intake_links_store.owned_request(link_id, actor['practice_id'])) == {'state': 'complete', 'result': result}


def test_legacy_uncertain_claim_is_not_reclaimed(card_link):
    actor, request, link_id = card_link
    row = card.ready()[0]
    assert card.claim(row)
    age_claim(link_id)
    assert not card.ready(allow_reclaim=True)
    link = intake_links_store.owned_request(link_id, actor['practice_id'])
    assert 'request' not in link['prebooking_resume']
    assert card.status(link) == {'state': 'review_submission', 'result': None}


def test_discovery_receipt_reservation_is_scoped_persistent_and_non_overwriting(isolated, monkeypatch):
    from app.core import prebooking_discovery_receipts as cache
    monkeypatch.setenv('COMMERCIAL_EVIDENCE_HMAC_KEY', 'fixture-secret')
    body = {'provider': {'npi': '1234567893'}, 'subscriber': {'firstName': 'Synthetic', 'lastName': 'Patient', 'dateOfBirth': '19800101'},
            'encounter': {'dateOfService': '20261220', 'serviceTypeCodes': ['30']}}
    key = cache.scope_key('clinic', body)
    assert key and 'Synthetic' not in key
    assert cache.reserve('clinic', key) == (True, None)
    assert cache.reserve('clinic', key) == (False, None)
    assert cache.remember('clinic', key, 'receipt-one')
    assert cache.reserve('clinic', key) == (False, 'receipt-one')
    assert not cache.seed_verified('clinic', body, 'receipt-two', {'discoveryId': 'receipt-two', 'status': 'COMPLETE'})
    assert cache.reserve('clinic', key) == (False, 'receipt-one')
    assert cache.scope_key('other-clinic', body) != key
    with patient_store._connection() as db:
        db.execute("UPDATE prebooking_discovery_receipts SET expires_at=now()-INTERVAL '1 second' WHERE practice_id=%s AND request_key=%s", ('clinic', key))
    assert cache.reserve('clinic', key) == (True, None)


def test_postgres_timestamp_with_trimmed_fraction_is_valid():
    from datetime import datetime, timezone, timedelta
    from app.core import prebooking_card_resume_store as card

    assert card._timestamp('2026-12-20T23:27:17.14568-05:00') == datetime(
        2026, 12, 20, 23, 27, 17, 145680, tzinfo=timezone(timedelta(hours=-5)))


def pending_medicare_names(actor):
    clinic = clinic_store.get_for_practice(actor['practice_id'], actor['practice_name'])
    request = {'birth_date': '1980-01-01', 'payer_id': 'JDNSN', 'insurer_text': 'Original Medicare',
               'member_id': '1AA2DD3CC45', 'given_name': '', 'family_name': '', 'relationship': 'self',
               'service_date': '2026-12-21', 'selected_services': [{'code': '99204', 'units': 1}]}
    link, _ = intake_links_store.create_link(clinic, actor, prebooking_request=request)
    return request, link['id']


def test_staff_missing_medicare_names_claims_same_link_and_one_durable_job(card_link):
    actor, _, _ = card_link
    original, link_id = pending_medicare_names(actor)
    supplied = {'given_name': 'Jane', 'family_name': 'Example'}
    with pytest.raises(intake_links_store.UploadLinkError):
        card.submit_staff_names(link_id, {**actor, 'id': 'not-owner'}, supplied, '203.0.113.1')
    with pytest.raises(intake_links_store.UploadLinkError):
        card.submit_staff_names(link_id, actor, {'given_name': 'Jane'}, '203.0.113.1')
    row, created = card.submit_staff_names(link_id, actor, supplied, '203.0.113.1')
    assert created and row['prebooking_resume']['request'] == {**original, **supplied}
    assert row['status'] == 'revoked' and row['intake_id'] is None
    assert card.status(row) == {'state': 'checking', 'result': None}
    assert not card.submit_staff_names(link_id, actor, supplied, '203.0.113.1')[1]
    claim = {**actor, 'prebooking_resume_link': link_id, 'prebooking_resume_claim': row['prebooking_resume']['claim_token']}
    job, new = jobs.reserve(row['prebooking_resume']['request'], claim, 'staff-name-correction')
    assert new and jobs.reserve(row['prebooking_resume']['request'], claim, 'staff-name-correction')[0]['id'] == job['id']
    linked = intake_links_store.owned_request(link_id, actor['practice_id'])
    assert linked['prebooking_resume']['input_source'] == 'staff_names'
    assert linked['prebooking_resume']['recovery_job_id'] == job['id']
    assert card.status(linked)['state'] == 'checking'
    result = {'collection': {'amount_cents': 1400}}
    assert jobs.finish(job, result)
    card.finish({'id': link_id, 'practice_id': actor['practice_id'], 'recovery_job_id': job['id']}, 'checking', 'complete', result)
    completed, again = card.submit_staff_names(link_id, actor, supplied, '203.0.113.1')
    assert not again and completed['prebooking_resume']['input_source'] == 'staff_names'
    assert card.status(completed) == {'state': 'complete', 'result': result}


def test_staff_names_claim_can_recover_without_card_or_intake(card_link):
    actor, _, _ = card_link
    original, link_id = pending_medicare_names(actor)
    row, _ = card.submit_staff_names(link_id, actor, {'given_name': 'Jane', 'family_name': 'Example'}, '203.0.113.1')
    age_claim(link_id)
    stale = row['prebooking_resume']['claim_token']
    ready = next(item for item in card.ready(allow_reclaim=True) if item['id'] == link_id)
    assert card.claim(ready, durable=True)
    assert ready['prebooking_resume']['claim_token'] != stale
    assert ready['prebooking_resume']['input_source'] == 'staff_names'
    assert ready['intake_id'] is None


def test_staff_inline_name_endpoint_continues_original_workflow_and_reuses_result(card_link, monkeypatch):
    import asyncio
    import httpx
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse
    from unittest.mock import AsyncMock
    from app.api.routers import patient_uploads, staff
    from app.api.routers.staff_flow import staff_prebooking
    from app.api.services import prebooking_jobs
    from app.insurance import prebooking_bootstrap

    actor, _, _ = card_link
    original, link_id = pending_medicare_names(actor)
    dates = []
    async def calculate(value, scope, *, job_id):
        dates.append((value.model_dump(mode='json'), scope, job_id))
        return JSONResponse({'collection': {'amount_cents': 1400, 'decision': 'insured', 'basis': 'anticipated_services'}})
    monkeypatch.setattr(staff, 'require_staff', AsyncMock(return_value=actor))
    monkeypatch.setattr(prebooking_jobs, 'enabled', lambda: True)
    monkeypatch.setattr(prebooking_bootstrap, 'today', lambda: '2026-12-21')
    monkeypatch.setattr(staff_prebooking, 'execute_prebooking', calculate)
    monkeypatch.setattr('app.api.routers.staff_flow.staff_prebooking_eligibility.origin_ip_chain', lambda _: '203.0.113.1')
    app = FastAPI()
    app.include_router(patient_uploads.router)
    path = f'/api/staff/prebooking/card-recovery/{link_id}'
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://synthetic.example') as client:
            response = await client.post(path + '/identity', json={'given_name': 'Jane', 'family_name': 'Example'})
            assert response.status_code == 200 and response.json()['state'] == 'checking'
            await asyncio.gather(*list(prebooking_jobs._tasks))
            resumed = (await client.get(path)).json()
            assert resumed['state'] == 'complete' and resumed['result']['collection']['amount_cents'] == 1400
            again = await client.post(path + '/identity', json={'given_name': 'Jane', 'family_name': 'Example'})
            assert again.status_code == 200 and again.json() == resumed
    asyncio.run(run())
    assert len(dates) == 1
    request, scope, job_id = dates[0]
    assert {key: request[key] for key in ('payer_id', 'member_id', 'birth_date', 'service_date')} == {key: original[key] for key in ('payer_id', 'member_id', 'birth_date', 'service_date')}
    assert request['given_name'] == 'Jane' and request['family_name'] == 'Example'
    assert scope['prebooking_resume_link'] == link_id and scope.get('prebooking_verified_card') is None
    assert scope['origin_ip_chain'] == '203.0.113.1'
    assert intake_links_store.owned_request(link_id, actor['practice_id'])['intake_id'] is None


def test_staff_commercial_name_dependency_resumes_without_card(card_link):
    actor, _, _ = card_link
    clinic = clinic_store.get_for_practice(actor['practice_id'], actor['practice_name'])
    request = {'birth_date': '1980-01-01', 'payer_id': 'QDTRP', 'insurer_text': 'Example Insurance',
        'member_id': 'SYNTHETIC', 'given_name': '', 'family_name': '', 'relationship': 'self',
        'service_date': '2026-12-30', 'selected_services': [{'code': '95907', 'units': 1}]}
    unrestricted, _ = intake_links_store.create_link(clinic, actor, prebooking_request=request)
    names = {'given_name': 'Jane', 'family_name': 'Example'}
    with pytest.raises(intake_links_store.UploadLinkError):
        card.submit_staff_names(unrestricted['id'], actor, names, None)
    link, _ = intake_links_store.create_link(clinic, actor, prebooking_request=request,
        prebooking_required_names=['given_name', 'family_name'])
    row, created = card.submit_staff_names(link['id'], actor, names, None)
    assert created and row['prebooking_resume']['request'] == {**request, **names}
    assert row['status'] == 'revoked' and row['intake_id'] is None
    assert not card.submit_staff_names(link['id'], actor, names, None)[1]
