"""Discovery request reconciliation across separately opened estimate jobs."""
import asyncio
from unittest.mock import AsyncMock

import httpx

from app.insurance import prebooking_discovery, prebooking_runtime
from app.core import prebooking_discovery_receipts as store

DETAILS = {'given_name': 'Jane', 'family_name': 'Example', 'birth_date': '1980-01-01', 'service_date': '2026-12-20'}


def test_discovery_cache_replays_same_scope_without_second_post(monkeypatch):
    monkeypatch.setenv('COMMERCIAL_EVIDENCE_HMAC_KEY', 'fixture-secret')
    receipts = {}
    def reserve(practice, key):
        if (practice, key) in receipts:
            return False, receipts[practice, key]
        receipts[practice, key] = None
        return True, None
    monkeypatch.setattr(store, 'reserve', reserve)
    monkeypatch.setattr(store, 'remember', lambda practice, key, receipt: receipts.__setitem__((practice, key), receipt))
    calls = []
    def handler(request):
        calls.append(request.method)
        return httpx.Response(200, json={'discoveryId': 'example-opaque-id', 'status': 'COMPLETE', 'items': []})
    original = httpx.AsyncClient
    monkeypatch.setattr(prebooking_discovery.httpx, 'AsyncClient', lambda **options: original(transport=httpx.MockTransport(handler), **{k: v for k,v in options.items() if k != 'transport'}))
    async def lookup(details, practice):
        token = prebooking_runtime.current.set(prebooking_runtime.Execution({}, practice_id=practice))
        try:
            return await prebooking_discovery.lookup(details, '1234567893', 'key')
        finally:
            prebooking_runtime.current.reset(token)
    async def check():
        for case, practice in [(DETAILS, 'clinic'), (DETAILS, 'clinic'), ({**DETAILS, 'service_date': '2026-12-21'}, 'clinic'), (DETAILS, 'other')]:
            assert (await lookup(case, practice))['status'] == 'no_match'
    asyncio.run(check())
    assert calls == ['POST', 'GET', 'POST', 'POST']


def test_uncertain_cross_job_discovery_never_submits_again(monkeypatch):
    monkeypatch.setenv('COMMERCIAL_EVIDENCE_HMAC_KEY', 'fixture-secret')
    monkeypatch.setattr(store, 'reserve', lambda *_: (False, None))
    network = AsyncMock(side_effect=AssertionError('No new POST after uncertain reservation'))
    monkeypatch.setattr(prebooking_discovery.httpx, 'AsyncClient', network)
    async def simulate():
        token = prebooking_runtime.current.set(prebooking_runtime.Execution({}, practice_id='clinic'))
        try:
            return await prebooking_discovery.lookup(DETAILS, '1234567893', 'key')
        finally:
            prebooking_runtime.current.reset(token)
    assert asyncio.run(simulate())['status'] == 'unavailable'
    network.assert_not_called()
