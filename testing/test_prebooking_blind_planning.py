"""Unresolved clinical scope must not suppress independent eligibility."""
import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from app.api.routers.staff_flow import staff_prebooking
from app.api.schemas.prebooking import PrebookingEstimateResponse
from test_prebooking_financial_agent import REQUEST, fixture_app


@pytest.mark.parametrize('selected,reason', [( [], 'Treatment'), ([{'code': '99204', 'units': 5}], 'Treatment'), ([{'code': '99204'}], 'Treatment'), ([{'code': '99204', 'units': 0}], 'Treatment'), ([{'code': '99204', 'units': '2'}], 'Treatment'), ([{'code': '99204', 'units': 1.5}], 'Treatment'), ([{'code': '99204', 'units': '1'}, {'code': '95909', 'units': '2'}, {'code': '95886', 'units': None}, {'code': '95887', 'units': None}, {'code': '95885', 'units': None}], 'Treatment'), ([{'code': '99204', 'units': 1}], 'Telehealth consultation')])
def test_scope_question_keeps_active_general_eligibility(monkeypatch, selected, reason):
    app, calls, _ = fixture_app(monkeypatch)
    async def unchanged(_practice, details, payer, *_args, **_kwargs):
        return details, payer

    monkeypatch.setattr(staff_prebooking.prebooking_payer_selection, 'reconcile_patient_route', unchanged)
    monkeypatch.setattr(staff_prebooking, '_plan', lambda *_: {
        'groups': [], 'planning': {'question': 'Which specific treatment is planned?', 'source': 'reason'}})

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            reply = await client.post('/api/staff/prebooking-estimate/check', json={
                **REQUEST, 'reason': reason, 'selected_services': selected})
        assert reply.status_code == 200, reply.text
        return reply.json()

    result = asyncio.run(run())
    PrebookingEstimateResponse.model_validate(result)
    assert result['planning_question']
    assert result['coverage']['status'] == 'active_today'
    assert result['eligibility_verification'] == 'verified_active'
    assert result['collection']['decision'] == 'hold'
    assert result['collection']['estimated_patient_responsibility_cents'] is None
    assert result['lines'] == []
    assert result['patient_given_name'] == 'Pat'
    assert calls == ['30']


def test_dob_only_offers_scoped_patient_link_without_payer_inquiry(monkeypatch):
    app, calls, _ = fixture_app(monkeypatch)
    monkeypatch.setattr(staff_prebooking.prebooking_payer_selection, 'resolve', AsyncMock(return_value=None))

    async def unchanged(_practice, details, payer, *_args, **_kwargs):
        return details, payer

    monkeypatch.setattr(staff_prebooking.prebooking_payer_selection, 'reconcile_patient_route', unchanged)
    monkeypatch.setattr(staff_prebooking.prebooking_recovery, 'discover', AsyncMock(return_value=None))
    monkeypatch.setattr(staff_prebooking.prebooking_card_resume, 'begin', lambda *_: {
        'link_id': 'synthetic-link', 'url': 'https://example.com/synthetic'})

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            reply = await client.post('/api/staff/prebooking-estimate/check', json={
                **REQUEST, 'payer_id': '', 'member_id': ''})
        assert reply.status_code == 200, reply.text
        return reply.json()

    result = asyncio.run(run())
    assert result['offer_patient_card']
    assert result['card_recovery']['link_id'] == 'synthetic-link'
    assert result['patient_question']
    assert result['collection']['decision'] == 'hold'
    assert result['collection']['estimated_patient_responsibility_cents'] is None
    assert calls == []


@pytest.mark.parametrize("member,expected_coverage", [("SYNTHETIC-AETNA", "verified_active"), ("", "unverified")])
def test_patient_owned_question_keeps_independent_coverage_and_card_dependency(monkeypatch, member, expected_coverage):
    from types import SimpleNamespace
    from app.api.routers import patient_prebooking
    from test_prebooking_financial_agent import PRACTICE, NPI
    import json

    _, calls, _ = fixture_app(monkeypatch)
    scenario = lambda *_: {'groups': [], 'planning': {'question': 'Which specific treatment is planned?', 'source': 'reason'}}
    monkeypatch.setattr(staff_prebooking, '_plan', scenario)
    monkeypatch.setattr(patient_prebooking, 'plan', scenario)
    monkeypatch.setattr(patient_prebooking, '_linked_card', lambda *_: {})
    if not member:
        monkeypatch.setattr(staff_prebooking.prebooking_payer_selection, 'resolve', AsyncMock(return_value=None))
    request = patient_prebooking.PatientPrebookingRequest(clinic_npi=NPI, reason='Treatment', visit_type='new',
        insurer='Aetna' if member else '', member_id=member)
    profile = SimpleNamespace(patient_id='synthetic-portal', given_name='Pat', family_name='Example', birth_date='1980-01-01')
    reply = asyncio.run(patient_prebooking._check(request, profile, {'id': PRACTICE, 'name': 'Example'}, None))
    result = json.loads(reply.body)
    assert result['question'] == 'Which specific treatment is planned?'
    assert result['question_kind'] == 'visit'
    assert result['eligibility_verification'] == expected_coverage
    assert result['decision'] == 'hold'
    assert result['estimated_patient_responsibility_cents'] is None
    assert bool(result['card_question']) == (not member)
    assert calls == (['30'] if member else [])


def test_dob_only_card_continuation_accepts_patient_corrected_details_without_guessing(monkeypatch):
    from app.api.schemas.prebooking import PrebookingEstimateRequest
    from app.api.services import prebooking_card_resume
    from unittest.mock import Mock

    value = PrebookingEstimateRequest(birth_date='1980-01-01', service_date='2026-12-17',
        selected_services=[{'code': '99203', 'units': 1}], reason='Office consultation')
    create = Mock(return_value=({'id': 'synthetic-link', 'clinic_code': 'example'}, 'synthetic-code'))
    monkeypatch.setattr(prebooking_card_resume.intake_links_store, 'check_rate', Mock())
    monkeypatch.setattr(prebooking_card_resume.intake_links_store, 'create_link', create)
    prebooking_card_resume.begin({'id': 'staff', 'practice_id': 'clinic'}, {}, value,
                                 {'stediId': '', 'displayName': 'No insurer entered'})
    original = create.call_args.kwargs['prebooking_request']
    assert original['payer_id'] == original['insurer_text'] == original['member_id'] == ''
    assert original['selected_services'][0]['code'] == '99203'
    corrected = {'given_name': 'Pat', 'family_name': 'Example', 'birth_date': '1980-01-01',
                 'insurer': 'Example Insurance', 'member_id': 'SYNTHETIC-MEMBER'}
    correction = prebooking_card_resume._patient_details(corrected, original)
    assert correction['_patient_provided_only'] is True
    assert correction['payer_id'] == '' and correction['member_id'] == 'SYNTHETIC-MEMBER'
    assert prebooking_card_resume._patient_details({**corrected, 'birth_date': '1980-01-02'}, original) is None


@pytest.mark.parametrize('corrected', [False, True])
def test_contradictory_retained_receipts_stop_before_pricing(monkeypatch, corrected):
    app, calls, _ = fixture_app(monkeypatch)
    conflict = {'outcome': 'retained_receipt_conflict', 'http_status': 409,
                'submission_state': 'confirmed_failure', 'receipt_ids': ['ec_fixture_a', 'ec_fixture_b']}
    provider = {'npi': '1234567893'}
    async def unchanged(_practice, details, payer, *_args, **_kwargs):
        return details, payer
    monkeypatch.setattr(staff_prebooking.prebooking_payer_selection, 'reconcile_patient_route', unchanged)
    monkeypatch.setattr(staff_prebooking.prebooking_recovery, 'general_check', AsyncMock(return_value=(provider,
        {'outcome': 'payer_error', 'payload': {'errors': [{'code': '79'}]}} if corrected else conflict)))
    async def recover(_client, details, _trial, payer, *_args, **_kwargs):
        return details, payer, provider, conflict
    recovery = AsyncMock(side_effect=recover)
    monkeypatch.setattr(staff_prebooking.prebooking_recovery, 'recover', recovery)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            reply = await client.post('/api/staff/prebooking-estimate/check', json=REQUEST)
        assert reply.status_code == 200, reply.text
        return reply.json()

    result = asyncio.run(run())
    assert result['collection']['decision'] == 'hold' and result['collection']['estimated_patient_responsibility_cents'] is None
    assert result['recovery_reason'] == 'retained_receipt_conflict'
    assert result['check_ids'] == conflict['receipt_ids'] and calls == []
    assert recovery.await_count == int(corrected)


if __name__ == '__main__':
    import os
    import uvicorn
    from app.api.services import prebooking_jobs
    from app.core import patient_store
    from app.insurance import prebooking_bootstrap
    from test_prebooking_financial_agent import DAY

    patch = pytest.MonkeyPatch()
    app, _, _ = fixture_app(patch)
    patch.setattr(patient_store, 'DATABASE_URL', os.environ['STAFF_TEST_DATABASE_URL'])
    patch.setattr(patient_store, '_schema_initialized', False)
    patch.setattr(prebooking_jobs, 'enabled', lambda: True)
    patch.setattr(prebooking_bootstrap, 'today', lambda: DAY)

    async def unchanged(_practice, details, payer, *_args, **_kwargs):
        return details, payer

    patch.setattr(staff_prebooking.prebooking_payer_selection, 'reconcile_patient_route', unchanged)

    def scenario(reason, *_):
        code = {'code': '99204', 'label': 'Office consultation', 'role': 'consultation',
                'selected_by_default': True, 'default_units': 1}
        groups = [{'label': 'Office visit', 'description': 'Confirmed consultation',
                   'selection_mode': 'single', 'codes': [code]}] if 'Office consultation' in reason else []
        return {'groups': groups, 'notes': [], 'message': 'Confirm planned services.',
                'planning': {'question': '' if groups else 'Which specific treatment is planned?',
                             'kind': 'office' if groups else 'unknown', 'source': 'reason', 'assumptions': []}}

    patch.setattr(staff_prebooking, '_plan', scenario)
    uvicorn.run(app, host='127.0.0.1', port=5194)
