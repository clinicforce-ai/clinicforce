"""Current card evidence supports the network designation, never a guessed payer or cost."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from app.insurance import prebooking_plan_identity, prebooking, prebooking_ecw, ecw_backend, v1_sources

DETAILS = {'given_name': 'Jane', 'family_name': 'Example', 'birth_date': '1980-01-01', 'member_id': 'EXAMPLE1234'}
PAYER = {'stediId': 'QDTRP', 'primaryPayerId': '84980', 'displayName': 'Blue Cross and Blue Shield of Texas'}
HOME = {'name': 'Example Blue Home Plan', 'payer_id': '12345', 'evidence_path': 'plan.home'}
TEXT = 'Jane Example\nMember ID: EXAMPLE1234\nMedical Network: BlueCard PPO\nDeductible Family $4500'


@pytest.mark.parametrize('text,expected', [(TEXT, True), (TEXT.replace('EXAMPLE1234', 'WRONG999'), False),
    (TEXT.replace('Jane Example', 'Other Person'), False), (TEXT.replace('Medical Network:', 'Program information:'), False),
    (TEXT + '\nBirth date: 1981-01-01', False)])
def test_exact_card_network_requires_identity_and_labeled_network(text, expected):
    assert prebooking_plan_identity._bluecard_network_on_bound_page(text, DETAILS, PAYER, HOME) == expected


def test_current_bound_chart_primary_ocr_can_corroborate_missing_plan_type(monkeypatch):
    from app.api.routers.commercial_flow import commercial_previsit_card_hints
    from app.insurance import prebooking_bootstrap, prebooking_card_evidence
    monkeypatch.setattr(prebooking_bootstrap, 'today', lambda: '2026-12-21')
    monkeypatch.setattr(prebooking_card_evidence, 'cached_ecw_card_bytes', lambda *_: [])
    monkeypatch.setattr(prebooking_ecw, '_linked_patient', lambda *_: None)
    monkeypatch.setattr(prebooking_plan_identity.commercial, 'plan_details', lambda _: {'verification_payer': HOME})
    monkeypatch.setattr(prebooking, 'plan_type', lambda _: None)
    monkeypatch.setattr(prebooking, 'matches_identity', lambda *_: True)
    monkeypatch.setattr(prebooking, 'evaluate', lambda *_: {'status': 'active_today'})
    monkeypatch.setattr(ecw_backend, 'insurance_cards', AsyncMock(return_value=[{'_content': b'synthetic'}]))
    monkeypatch.setattr(commercial_previsit_card_hints, '_latest_ecw_card_set', lambda cards: cards)
    monkeypatch.setattr(v1_sources, 'read_pages', lambda *_, **options: [(1, TEXT)])
    registered = {'service_date': '2026-12-21', 'member_id': DETAILS['member_id'], 'source': {'_patient_id': 'synthetic-chart'}}
    result = asyncio.run(prebooking_plan_identity.corroborate_bluecard_network('primary', DETAILS, PAYER, {},
                          '2026-12-21', registered, [{'code': '99214'}], portal=False))
    assert result == {'_prebooking_card_bluecard_ppo': 'ecw_card_visible'}
    assert asyncio.run(prebooking_plan_identity.corroborate_bluecard_network('primary', DETAILS, PAYER, {},
                          '2026-12-21', registered, [{'code': '99214'}], portal=True)) == {}


def test_card_proof_reused_only_for_exact_recovery_checkpoint(monkeypatch):
    from app.insurance import prebooking_runtime, prebooking_evidence
    from app.insurance import prebooking_bootstrap, prebooking_card_evidence
    monkeypatch.setattr(prebooking_bootstrap, 'today', lambda: '2026-12-21')
    monkeypatch.setattr(prebooking_card_evidence, 'cached_ecw_card_bytes', lambda *_: [])
    monkeypatch.setattr(prebooking_ecw, '_linked_patient', lambda *_: None)
    monkeypatch.setattr(prebooking_plan_identity.commercial, 'plan_details', lambda _: {'verification_payer': HOME})
    monkeypatch.setattr(prebooking, 'plan_type', lambda _: None)
    monkeypatch.setattr(prebooking, 'matches_identity', lambda *_: True)
    monkeypatch.setattr(prebooking, 'evaluate', lambda *_: {'status': 'active_today'})
    monkeypatch.setattr(ecw_backend, 'insurance_cards', AsyncMock(return_value=[]))
    monkeypatch.setattr(prebooking_ecw, '_linked_patient', lambda *_: None)
    provider, context, payload, day = {'npi': '123'}, {'place_of_service': '11'}, {'id': 'ec_example'}, '2026-12-21'
    service_lines = [{'code': '99214'}]
    registered = {'service_date': day, 'member_id': DETAILS['member_id'], 'source': {'_patient_id': 'chart'}}
    binding = prebooking_evidence.checkpoint_binding('primary', DETAILS, context, PAYER, provider, day, service_lines, payload)
    checkpoint = {**binding, 'evidence': {**payload, '_prebooking_card_bluecard_ppo': 'ecw_card_visible'}}
    token = prebooking_runtime.current.set(prebooking_runtime.Execution({}, job_id='example', checkpoint=checkpoint))
    try:
        reused = asyncio.run(prebooking_plan_identity.corroborate_bluecard_network('primary', DETAILS, PAYER, payload,
            day, registered, service_lines, portal=False, context=context, provider=provider))
        assert reused['_prebooking_card_bluecard_ppo'] == 'ecw_card_visible'
        ecw_backend.insurance_cards.assert_not_awaited()
        changed = asyncio.run(prebooking_plan_identity.corroborate_bluecard_network('primary', DETAILS, PAYER, payload,
            day, registered, [{'code': '99213'}], portal=False, context=context, provider=provider))
        assert '_prebooking_card_bluecard_ppo' not in changed
        ecw_backend.insurance_cards.assert_awaited_once()
    finally:
        prebooking_runtime.current.reset(token)


def test_fresh_bound_card_cache_is_used_even_when_ecw_is_unavailable(monkeypatch):
    from app.insurance import prebooking_bootstrap, prebooking_card_evidence
    monkeypatch.setattr(prebooking_bootstrap, 'today', lambda: '2026-12-21')
    monkeypatch.setattr(prebooking_plan_identity.commercial, 'plan_details', lambda _: {'verification_payer': HOME})
    monkeypatch.setattr(prebooking, 'plan_type', lambda _: None)
    monkeypatch.setattr(prebooking, 'matches_identity', lambda *_: True)
    monkeypatch.setattr(prebooking, 'evaluate', lambda *_: {'status': 'active_today'})
    monkeypatch.setattr(prebooking_ecw, '_linked_patient', lambda *_: {'id': 'patient', 'ecw_patient_id': 'chart'})
    monkeypatch.setattr(prebooking_card_evidence, 'cached_ecw_card_bytes', lambda practice, chart: [b'card'] if (practice, chart)==('primary','chart') else [])
    monkeypatch.setattr(v1_sources, 'read_pages', lambda *_, **kwargs: [(1, TEXT)])
    live = AsyncMock(side_effect=RuntimeError('ecW unavailable'))
    monkeypatch.setattr(ecw_backend, 'insurance_cards', live)
    actual = asyncio.run(prebooking_plan_identity.corroborate_bluecard_network('primary', DETAILS, PAYER, {},
                         '2026-12-21', None, [{'code': '99214'}], portal=False))
    assert actual == {'_prebooking_card_bluecard_ppo': 'ecw_card_cache'}
    assert asyncio.run(prebooking_plan_identity.corroborate_bluecard_network('primary', DETAILS, PAYER, {},
                         '2026-12-20', None, [{'code': '99214'}], portal=False)) == {}
    live.assert_not_awaited()


@pytest.mark.parametrize('age, ids, available', [(1, ['card:0'], True), (19, ['card:0'], False),
    (1, ['card:0', 'card:1'], True), (1, ['card:0', 'other:0'], False)])
def test_current_preview_cache_rejects_stale_and_ambiguous_documents(monkeypatch, age, ids, available):
    from datetime import datetime, timedelta, timezone
    from app.core import ecw_card_refresh, object_store
    from app.insurance.prebooking_card_evidence import cached_ecw_card_bytes
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(ecw_card_refresh, '_now', lambda: now)
    monkeypatch.setattr(ecw_card_refresh, 'status', lambda *_: {'checked_at': now-timedelta(hours=age),
        'cards': [{'id': value, 'object_key': f'object-{value}'} for value in ids]})
    fetched = []
    monkeypatch.setattr(object_store, 'get_object_bytes', lambda key: fetched.append(key) or b'card')
    assert bool(cached_ecw_card_bytes('primary', 'chart')) is available
    assert len(fetched) == (len(ids) if available else 0)
