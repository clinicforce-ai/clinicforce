from unittest.mock import AsyncMock

import pytest

from app.insurance import prebooking_recovery, prebooking_service_route


@pytest.mark.asyncio
@pytest.mark.parametrize('primary,alternate_expected', [
    ({'outcome': 'complete', 'payload': {'id': 'ec_active'}}, False),
    ({'outcome': 'unavailable', 'submission_state': 'uncertain'}, False),
    ({'outcome': 'complete', 'payload': {'errors': [{'code': '50'}]}}, True),
    ({'outcome': 'rejected', 'payload': {'code': 'historical_replay_miss'}}, True),
    ({'outcome': 'rejected', 'payload': {'code': 'retained_receipt_conflict'}}, False),
])
async def test_active_issuer_route_is_primary_and_alternate_is_justified(monkeypatch, primary, alternate_expected):
    issuer, verifier = {'stediId': 'issuer'}, {'stediId': 'verified-alternate'}
    alternate = {'outcome': 'complete', 'payload': {'id': 'ec_alternate'}}
    check = AsyncMock(side_effect=[primary, alternate])
    lookup = AsyncMock(return_value=verifier)
    monkeypatch.setattr(prebooking_recovery, 'check', check)
    monkeypatch.setattr(prebooking_recovery, 'benefits_administrator', lookup)
    used, actual = await prebooking_service_route.check(None, {}, issuer, {'npi': '123'}, '2026-10-02', [], '98', {}, 'key')
    assert check.await_args_list[0].args[2] == issuer
    assert (used, actual) == ((verifier, alternate) if alternate_expected else (None, primary))
    assert check.await_count == (2 if alternate_expected else 1)
    assert lookup.await_count == (1 if alternate_expected else 0)


def test_conditional_blue_cross_reference_names_missing_contracted_amount(monkeypatch):
    from app.insurance import prebooking_payer_call
    monkeypatch.setattr(prebooking_payer_call, '_bluecard_verifier', lambda _: True)
    result = {'estimate_status': 'conditional', 'patient_max_cents': 12345,
              'network_status': 'in_network', 'payer': 'Blue Cross and Blue Shield of Texas',
              'financial_gaps': ['clinic_rate'], 'collection': {'decision': 'deferred', 'amount_cents': 0}}
    payer = {'stediId': 'QDTRP', 'primaryPayerId': '84980', 'displayName': result['payer']}
    call = prebooking_payer_call.guidance(result, payer, [{'code': '99213', 'units': 1}], '2026-12-21',
                                         {'payerId': '84980'}, practice_id='primary', pos='11')
    assert call['phone'] == '1-800-676-2583'
    assert 'contracted allowance' in call['questions'][0]
    assert '99213' in call['script'] and 'POS 11' in call['script']
    assert not any(step['why'] == 'clinic_rate' for step in prebooking_payer_call.next_steps(result, call))
    assert prebooking_payer_call.guidance({**result, 'estimate_status': 'needs_review'}, payer, [],
                                         '2026-12-21', {}, practice_id='primary') is None
