import asyncio
from unittest.mock import AsyncMock

import pytest

from app.insurance import prebooking_recovery, prebooking_service_route


@pytest.mark.parametrize('primary,alternate_expected', [
    ({'outcome': 'complete', 'payload': {'id': 'ec_active'}}, False),
    ({'outcome': 'unavailable', 'submission_state': 'uncertain'}, False),
    ({'outcome': 'complete', 'payload': {'errors': [{'code': '50'}]}}, True),
    ({'outcome': 'rejected', 'payload': {'code': 'historical_replay_miss'}}, True),
    ({'outcome': 'rejected', 'payload': {'code': 'retained_receipt_conflict'}}, False),
])
def test_active_issuer_route_is_primary_and_alternate_is_justified(monkeypatch, primary, alternate_expected):
    issuer, verifier = {'stediId': 'issuer'}, {'stediId': 'verified-alternate'}
    alternate = {'outcome': 'complete', 'payload': {'id': 'ec_alternate'}}
    check = AsyncMock(side_effect=[primary, alternate])
    lookup = AsyncMock(return_value=verifier)
    monkeypatch.setattr(prebooking_recovery, 'check', check)
    monkeypatch.setattr(prebooking_recovery, 'benefits_administrator', lookup)
    used, actual = asyncio.run(prebooking_service_route.check(None, {}, issuer, {'npi': '123'}, '2026-10-02', [], '98', {}, 'key'))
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


@pytest.mark.parametrize('issuer_receipt, home_receipt, matching_group, expected_route', [
    (True, True, True, 'issuer'), (False, True, True, 'home'), (False, False, True, 'issuer'),
    (False, True, False, 'issuer'),
])
def test_exact_retained_home_receipt_precedes_fresh_paid_issuer(monkeypatch, issuer_receipt, home_receipt, matching_group, expected_route):
    from app.insurance import prebooking_runtime, prebooking_transaction_lookup
    issuer, home = {'stediId': 'issuer'}, {'stediId': 'home'}
    response = {'outcome': 'complete', 'payload': {'id': 'ec_existing', 'provider': {'npi': '123'}}}
    monkeypatch.setattr(prebooking_service_route.commercial, 'plan_details', lambda payload: {
        'verification_payer': {'payer_id': 'home'},
        'group_number': 'OTHER' if payload.get('id') and not matching_group else 'EXAMPLE'})
    monkeypatch.setattr(prebooking_service_route.prebooking, 'request_body', lambda *args, **kwargs: {})
    retained = AsyncMock(side_effect=[response if issuer_receipt else None, response if home_receipt else None])
    monkeypatch.setattr(prebooking_transaction_lookup, 'retained_general', retained)
    monkeypatch.setattr(prebooking_recovery, 'benefits_administrator', AsyncMock(return_value=home))
    inquiry = AsyncMock(return_value=response)
    monkeypatch.setattr(prebooking_recovery, 'check', inquiry)
    token = prebooking_runtime.current.set(prebooking_runtime.Execution({}, practice_id='example'))
    try:
        selected, result = asyncio.run(prebooking_service_route.check(None, {}, issuer, {'npi': '123'},
            '2026-12-21', [], '98', {}, 'key'))
    finally:
        prebooking_runtime.current.reset(token)
    assert result == response
    assert inquiry.await_count == 1
    assert inquiry.await_args.args[2]['stediId'] == expected_route
    assert (inquiry.await_args.kwargs.get('retained_reply') is not None) == (issuer_receipt or home_receipt and matching_group)
    assert selected == (home if expected_route == 'home' else None)


def test_bluecard_external_family_rule_uses_verified_provider_services(monkeypatch):
    from app.insurance import prebooking_payer_call
    monkeypatch.setattr(prebooking_payer_call, '_bluecard_verifier', lambda _: True)
    result = {'estimate_status': 'conditional', 'patient_min_cents': 1523, 'patient_max_cents': 7615,
              'network_status': 'in_network', 'payer': 'Blue Cross and Blue Shield of Texas',
              'financial_gaps': ['deductible'], 'collection': {'decision': 'deposit', 'amount_cents': 1523},
              'lines': [{'code': '99213', 'benefits': {'deductible_balance_scope': 'family_rule_unverified',
                  'accumulator_evidence': {'deductible': {'in_network': {'family': {'remaining_cents': 190703}}}}}}]}
    payer = {'stediId': 'QDTRP', 'primaryPayerId': '84980', 'displayName': result['payer']}
    call = prebooking_payer_call.guidance(result, payer, [{'code': '99213', 'units': 1}], '2026-12-21',
                                         {'payerId': '84980'}, practice_id='primary', pos='11')
    assert call['phone'] == '1-800-676-2583'
    assert len(call['questions']) == 1 and '$1,907.03 remaining' in call['questions'][0]
    assert 'aggregate or embedded' in call['questions'][0]
