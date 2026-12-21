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
