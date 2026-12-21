"""Prospective payer reconciliation uses exact practice-owned policy evidence."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from app.insurance import prebooking_payer_selection

DETAILS = dict(member_id='W123456789', birth_date='1980-01-01', given_name='', family_name='', relationship='self')
SELECTED = {'stediId': 'BLUE', 'displayName': 'Blue Cross'}
ALTERNATE = {'stediId': 'AETNA', 'displayName': 'Aetna', 'primaryPayerId': '60054', 'transactionSupport': {'eligibilityCheck': 'SUPPORTED'}}


def test_preflight_exact_receipt_under_another_payer(monkeypatch):
    from app.insurance import prebooking_patient_route as evidence
    monkeypatch.setattr(evidence, 'retained_matches', lambda *_: [evidence.Candidate('60054', None, {'given_name': 'Jane', 'family_name': 'Example', 'relationship': 'self'})])
    directory = AsyncMock(return_value=ALTERNATE)
    monkeypatch.setattr(evidence.stedi_payers, 'search_payer', directory)
    details, payer = asyncio.run(prebooking_payer_selection.reconcile_patient_route('clinic', DETAILS, SELECTED, 'key'))
    assert payer == ALTERNATE
    assert details['given_name'] == 'Jane' and details['payer_id'] == 'AETNA'
    assert DETAILS['given_name'] == ''


@pytest.mark.parametrize('kind', ['no_match', 'conflicting_people', 'conflicting_routes'])
def test_preflight_does_not_infer_payer_from_format_or_conflict(monkeypatch, kind):
    from app.insurance import prebooking_patient_route as evidence
    same = evidence.Candidate('60054', None, {'given_name': 'Jane', 'family_name': 'Example', 'relationship': 'self'})
    alternate = (evidence.Candidate('60054', None, {'given_name': 'Other', 'family_name': 'Example', 'relationship': 'self'})
                 if kind == 'conflicting_people' else evidence.Candidate('BLUE', None, same.details))
    monkeypatch.setattr(evidence, 'retained_matches', lambda *_: [] if kind == 'no_match' else [same, alternate])
    directory = AsyncMock(side_effect=lambda _, ids, __: ALTERNATE if ids == ['60054'] else SELECTED)
    monkeypatch.setattr(evidence.stedi_payers, 'search_payer', directory)
    details, payer = asyncio.run(prebooking_payer_selection.reconcile_patient_route('clinic', DETAILS, SELECTED, 'key'))
    assert details == DETAILS and payer == SELECTED
    if kind == 'no_match':
        directory.assert_not_called()


@pytest.mark.parametrize('distinct,mixed,expected', [(5, False, True), (4, False, False), (6, True, False)])
def test_route_hypothesis_requires_distinct_successes_and_no_competing_pattern(monkeypatch, distinct, mixed, expected):
    import httpx
    from app.insurance import prebooking_patient_route as evidence
    directory = AsyncMock(return_value=ALTERNATE)
    monkeypatch.setattr(evidence.stedi_payers, 'search_payer', directory)
    rows = [{'id': f'ec_{i}', 'payerId': '60054', 'subscriberMemberId': f'W{100000000+i}', 'provider': {'npi': '1234567890'}}
            for i in range(distinct)]
    if mixed:
        rows.append({'id': 'ec_other', 'payerId': 'OTHER', 'subscriberMemberId': 'W999999999', 'provider': {'npi': '1234567890'}})
    # A repeated transaction for the same member must not increase the evidence threshold.
    rows += [{**rows[0], 'id': 'ec_repeat'}]
    def handler(request):
        if request.url.path.endswith('/eligibility-checks'):
            return httpx.Response(200, json={'items': rows})
        receipt = request.url.path.split('/')[-3]
        row = next(item for item in rows if item['id'] == receipt)
        document = {'payerId': '60054', 'provider': {'npi': '1234567890'},
                    'subscriber': {'memberId': row['subscriberMemberId'], 'dateOfBirth': '1980-01-01',
                                   'name': {'person': {'firstName': 'Jane', 'lastName': 'Example'}}}, 'plans': [{}]}
        return httpx.Response(200, json={'document': document})
    original = httpx.AsyncClient
    monkeypatch.setattr(evidence.httpx, 'AsyncClient', lambda **options: original(transport=httpx.MockTransport(handler), **options))
    result = asyncio.run(evidence.recent_receipts(DETAILS, SELECTED, 'key', {'1234567890'}, allow_pattern=True))
    if expected:
        details, payer = result
        assert payer == ALTERNATE and details['member_id'] == DETAILS['member_id'] and details['given_name'] == ''
        assert details['_prebooking_route_recovery_outcome'] == 'historical_format_corroborated'
    else:
        assert result is None


def test_current_chart_policy_does_not_require_expired_member_number(monkeypatch):
    from app.insurance import prebooking_patient_route as evidence
    bound = {**DETAILS, 'given_name': 'Jane', 'family_name': 'Example'}
    chart = {'member_id': 'ABC123456789', 'insurer_text': 'Blue Cross', 'given_name': 'Jane',
             'family_name': 'Example', 'relationship': 'self', 'source': {'_patient_id': 'patient'}}
    monkeypatch.setattr(evidence.prebooking_identity.network_participation, 'is_nmct_practice', lambda _: True)
    monkeypatch.setattr(evidence.prebooking_ecw.ecw_backend, 'configured', lambda: True)
    search = AsyncMock(return_value=chart)
    monkeypatch.setattr(evidence.prebooking_ecw, '_demographic_policy', search)
    selected = {**SELECTED, 'transactionSupport': {'eligibilityCheck': 'SUPPORTED'}}
    monkeypatch.setattr(evidence.stedi_payers, 'search_payer', AsyncMock(return_value=selected))
    prior = {'outcome': 'complete', 'payload': {'id': 'ec_prior'}}
    async def retained(details, payer, *_args, **_kwargs):
        assert details['member_id'] == chart['member_id'] and payer == selected
        return {**details, '_prebooking_prior_general_reply': prior}, payer
    monkeypatch.setattr(evidence, 'recent_receipts', retained)
    result = asyncio.run(evidence.current_chart_candidate('clinic', bound, ALTERNATE, 'key', '2026-12-20', '1234567890', None))
    assert search.await_args.args[0]['member_id'] == ''
    assert search.await_args.args[1] is None  # do not restrict search to expired payer
    assert result[0]['member_id'] == chart['member_id']
    assert result[0]['_prebooking_prior_general_reply'] == prior


def test_exact_current_alternate_receipt_retains_inactive_identity_without_new_charge(monkeypatch):
    from app.insurance import prebooking_patient_route as evidence, prebooking_recovery, prebooking
    patient = {**DETAILS, 'given_name': 'Jane', 'family_name': 'Example'}
    response = {'id': 'ec_safe', 'payerId': '60054', 'provider': {'npi': '1234567893'},
                'subscriber': {'memberId': DETAILS['member_id'], 'dateOfBirth': DETAILS['birth_date'],
                               'name': {'person': {'firstName': 'Jane', 'lastName': 'Example'}}}, 'plans': [{}]}
    original = prebooking.request_body(DETAILS, ALTERNATE, {'npi': '1234567893'}, service_date='2026-12-20')
    candidate = evidence._receipt_candidate(response, DETAILS, {'request': original, 'payload': response})
    monkeypatch.setattr(evidence.stedi_payers, 'search_payer', AsyncMock(return_value=ALTERNATE))
    revised, payer = asyncio.run(evidence._resolve_candidate([candidate], DETAILS, SELECTED, 'key', npi='1234567893', day='2026-12-20'))
    assert revised['given_name'] == patient['given_name'] and revised['_prebooking_prior_general_reply']['payload']['id'] == 'ec_safe'
    client = AsyncMock()
    ids = []
    provider, result = asyncio.run(prebooking_recovery.general_check(client, revised, payer, '1234567893', None, 'key', '2026-12-20', ids))
    assert ids == ['ec_safe'] and result['submission_state'] == 'reconciled'
    client.check.assert_not_called()


@pytest.mark.parametrize("payer_name", ["Blue Cross", "Aetna", "UnitedHealthcare", "Cigna", "Humana", "Wellpoint", "HealthSmart", "HPI", "Baylor Scott & White", "MultiPlan", "Medicare", "Medicare Advantage", "Medicaid"])
def test_documented_payer_families_supply_advisory_not_patient_identity(payer_name):
    from app.insurance.prebooking_patient_route import routing_hypotheses

    facts = routing_hypotheses({"member_id": "SYNTHETIC123", "birth_date": "1980-01-01"}, {"displayName": payer_name})
    assert facts and all(row['hypothesis'] and row['source'].startswith('https://') for row in facts)
    assert all('SYNTHETIC123' not in str(row) and '1980-01-01' not in str(row) for row in facts)


@pytest.mark.parametrize('evidence_source,confirmed,name_matches,expected', [
    ('card_ocr', True, True, True), ('patient_fields', True, True, False),
    ('card_ocr', False, True, False), ('card_ocr', True, False, False),
])
def test_cross_payer_preflight_can_use_exact_confirmed_card_evidence(monkeypatch, evidence_source, confirmed, name_matches, expected):
    from app.insurance import prebooking_patient_route as evidence

    monkeypatch.setattr(evidence, 'retained_matches', lambda *_: [])
    monkeypatch.setattr(evidence.store, 'intake_candidates', lambda *_: [{
        'id': 'confirmed-chart' if confirmed else None,
        'given_name': 'Jane', 'family_name': 'Example', 'evidence_source': evidence_source,
        'fields': {'member_id': DETAILS['member_id'], 'member_name': 'Jane Example' if name_matches else 'Other Person', 'payer': 'Aetna'},
    }])
    monkeypatch.setattr(evidence.stedi_payers, 'search_payer', AsyncMock(return_value=ALTERNATE))
    details, payer = asyncio.run(prebooking_payer_selection.reconcile_patient_route('clinic', DETAILS, SELECTED, 'key'))
    assert (payer == ALTERNATE) is expected
    assert (details['given_name'] == 'Jane') is expected
