"""Regression coverage for verified receipt scopes and material financial evidence."""
import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock

import httpx
import pytest

from app.api.routers.staff_flow import staff_prebooking_financial_recovery as recovery
from app.insurance import commercial, prebooking_collection, prebooking_financial_tools, prebooking_invariants, prebooking_runtime, prebooking_transactions
from app.insurance import stedi_cob, stedi_discovery, prebooking_provider_contact
from app.insurance.stedi_benefits.diagnosis import qualifiers
from testing.prebooking_production_replay import RetainedTransport
from testing.prebooking_replay_receipts import same_request
from test_prebooking_financial_agent import DAY, NPI, OFFICE, PAYER, PERSON, payer_response


def original_request():
    return {'payerId': 'PRIMARY', 'provider': {'npi': NPI},
            'subscriber': {'memberId': 'SYNTHETIC', 'dateOfBirth': '1980-01-01',
                'name': {'person': {'firstName': 'Test', 'lastName': 'Patient'}}},
            'encounter': {'services': [{'system': 'CPT', 'value': '64612'}],
                          'dates': {'service': {'start': DAY}}, 'placeOfService': {'code': '11'}}}


@pytest.mark.parametrize('change', ['none', 'provider', 'member', 'date', 'pos', 'diagnosis', 'procedure'])
def test_verified_payer_alias_preserves_exact_inquiry_scope(change):
    original = original_request()
    requested = deepcopy(original)
    requested['payerId'] = 'CANONICAL'
    if change == 'provider': requested['provider']['npi'] = '9999999999'
    if change == 'member': requested['subscriber']['memberId'] = 'OTHER'
    if change == 'date': requested['encounter']['dates']['service']['start'] = '2026-12-19'
    if change == 'pos': requested['encounter']['placeOfService']['code'] = '22'
    if change == 'procedure': requested['encounter']['services'][0]['value'] = '99213'
    if change == 'diagnosis': requested['encounter']['diagnosis'] = {'codes': ['G245']}
    assert not same_request(original, requested)
    assert same_request(original, requested, {'primary': 'canonical', 'canonical': 'canonical'}) == (change == 'none')


def test_archived_discovery_and_cob_replay_exact_scope_only():
    requested = {'encounter': {'dateOfService': DAY}, 'subscriber': {'memberId': 'SYNTHETIC'}}
    transport = RetainedTransport([], [(stedi_cob.URL, requested, {'result': 'cob'}, 200),
        (stedi_discovery.URL, requested, {'discoveryId': 'synthetic', 'status': 'COMPLETE'}, 200)])
    async def run():
        async with httpx.AsyncClient(transport=transport) as client:
            assert (await client.post(stedi_cob.URL, json=requested)).json() == {'result': 'cob'}
            assert (await client.post(stedi_discovery.URL, json=requested)).json()['status'] == 'COMPLETE'
            assert (await client.get(stedi_discovery.URL + '/synthetic')).json()['status'] == 'COMPLETE'
            assert (await client.post(stedi_cob.URL, json={**requested, 'encounter': {}})).json()['code'] == 'historical_replay_miss'
    asyncio.run(run())
    assert [row['match_status'] for row in transport.used] == ['matched', 'matched', 'scope_not_retained']


@pytest.mark.parametrize('diagnoses,conditional,selected', [([], True, 5000), (['G24.5'], False, 5000), (['G20'], False, None)])
def test_diagnosis_qualified_procedure_terms(diagnoses, conditional, selected):
    payload = payer_response('2')
    benefits = payload['plans'][0]['benefits']
    row = {'service': {'system': 'CPT', 'value': '64612'}, 'coverageLevel': 'INDIVIDUAL',
           'network': {'indicator': 'IN_NETWORK'}, 'timePeriod': 'VISIT', 'placesOfService': [{'code': '11'}],
           'diagnosis': {'codeSystem': 'ICD-10-CM', 'codes': [{'value': 'G245'}]}, 'priorAuthIndicator': 'NOT_REQUIRED'}
    benefits['coPayment'] = [{**row, 'amount': '50'}]
    benefits['coInsurance'] = [{**row, 'percent': '0'}]
    assert qualifiers(row) == {'G245'}
    terms = commercial.normalize_stedi_271(payload, '2', True, procedure_code='64612', service_date=DAY,
        place_of_service='11', provider_npi=NPI, visit_context={'diagnoses': diagnoses})
    assert terms['copay_cents'] == selected
    assert bool(terms['diagnosis_unverified_ids']) is conditional
    if selected is not None:
        result = commercial.estimate([{'code': '64612', 'units': 1, 'allowed_cents': 8971}],
            {**terms, 'coverage_level': 'individual', 'requires_review': False, 'deductible_remaining_cents': 0,
             'deductible_applies': False, 'oop_remaining_cents': 289609}, {'cost_share': 'copay'})
        assert result['patient_cents'] == 5000
        price = {'lines': [{'benefits': terms, 'calculation': result}]}
        blocker = prebooking_collection.operational_blocker({'active': True}, price)
        assert bool(blocker and 'diagnosis' in blocker) is conditional
    else:
        assert terms['diagnosis_rejected_ids']


@pytest.mark.parametrize('tier', ['in_network', 'out_of_network'])
@pytest.mark.parametrize('individual,family,expected', [(3500, 9000, 2500), (500, 9000, None), (2500, 2500, 2500)])
def test_actual_copay_is_invariant_across_household_caps(tier, individual, family, expected):
    terms = {'active': True, 'coverage_level': 'individual', 'network_status': tier,
             'network_source': 'payer_participation_message', 'network_evidence_ids': ['provider'],
             'copay_cents': 2500, 'coinsurance_percent': '0', 'deductible_applies': False,
             'oop_balance_scope': 'family_rule_unverified', 'accumulator_evidence': {'oop': {tier: {
                 'individual': {'remaining_cents': individual}, 'family': {'remaining_cents': family}}}}}
    line = {'code': '99213', 'units': 1, 'unit_allowed_cents': 12000, 'allowed_basis': 'payer_out_of_network', 'rate_id': 'example'}
    bounds, _ = prebooking_invariants.prove(terms, line, {'cost_share': 'payer_returned'})
    if expected is None:
        assert not bounds
    else:
        assert commercial.estimate([{**line, 'allowed_source': line['allowed_basis'], 'allowed_cents': 12000}],
            {**terms, **bounds}, {'cost_share': 'payer_returned', 'allowed_basis': line['allowed_basis']})['patient_cents'] == expected


def test_supported_collection_stops_before_display_only_recovery(monkeypatch):
    monkeypatch.setattr(recovery.prebooking_library, 'inspect', lambda *_: pytest.fail('Display-only missing field caused recovery'))
    result = {'collection': {'amount_cents': 2500, 'basis': 'office_copay'}, 'financial_gaps': [],
              'patient_min_cents': 2500, 'patient_max_cents': 2500,
              'lines': [{'benefits': {'oop_remaining_cents': 50000, 'oop_annual_cents': None}}]}
    current, _, _ = asyncio.run(recovery.reprice(lambda *_: deepcopy(result), practice_id='example', details=PERSON.copy(),
        context=OFFICE, payer=PAYER, provider={'npi': NPI}, payload=payer_response('98'), service_date=DAY,
        lines=[{'id': '99204:0', 'code': '99204', 'units': 1}], client=None, check_ids=[], unresolved=set(),
        provisional=False, uncertain=False))
    assert current['collection']['amount_cents'] == 2500
    assert current['benefit_review']['stop_reason'] == 'benefits_reconciled'


def test_uncertain_scope_reconciles_without_repeating_and_independent_scope_continues():
    async def run():
        token = prebooking_runtime.current.set(prebooking_runtime.Execution({}))
        try:
            interrupted = AsyncMock(side_effect=asyncio.CancelledError)
            with pytest.raises(asyncio.CancelledError):
                await prebooking_transactions.recorded('eligibility', {'scope': '98'}, interrupted)
            submit = AsyncMock(return_value={'outcome': 'complete'})
            looked_up = AsyncMock(return_value={'outcome': 'complete', 'submission_state': 'reconciled'})
            result = await prebooking_transactions.recorded('eligibility', {'scope': '98'}, submit, reconcile=looked_up)
            assert result['submission_state'] == 'reconciled'
            submit.assert_not_awaited()
            assert (await prebooking_transactions.recorded('eligibility', {'scope': '73'}, submit))['outcome'] == 'complete'
            submit.assert_awaited_once()
        finally:
            prebooking_runtime.current.reset(token)
    asyncio.run(run())
    tools = prebooking_financial_tools.available_inquiries({'cost_sharing', 'secondary_coverage'}, OFFICE, False,
        {}, PAYER, PERSON, {}, {'targeted_service_inquiry': 'source_deadline'}, False, ['64612:0'], ['73'])
    assert {'targeted_category_inquiry', 'verify_secondary_benefits'} <= set(tools)


def test_humana_provider_contact_is_verified_official_source():
    assert prebooking_provider_contact.discover({'displayName': 'Humana'}, 'PPO', True) == {
        'phone': '800-457-4708', 'source': 'https://provider.humana.com/help-and-support'}


@pytest.mark.parametrize('relation,sequence,expected,components', [
    ('excluded', 'deductible_first', 3000, (2000, 1000, 0)),
    ('included', 'deductible_first', 2000, (2000, 0, 0)),
    ('excluded', 'copay_first', 3000, (2000, 1000, 0)),
    ('included', 'copay_first', 2000, (1000, 1000, 0)),
])
def test_mixed_cost_share_separate_caps_require_documented_relation(relation, sequence, expected, components):
    terms = {'active': True, 'coverage_level': 'individual', 'network_status': 'in_network',
             'deductible_applies': True, 'deductible_remaining_cents': 3000, 'coinsurance_percent': '20',
             'copay_cents': 2500, 'oop_remaining_cents': 2000, 'separate_copay_limit': True,
             'copay_remaining_cents': 1000, 'copay_limit_relation': relation}
    lines = [{'code': '99213', 'units': 1, 'allowed_cents': 12000}]
    rules = {'prospective_accumulators': True, 'cost_share': 'cumulative', 'cost_share_sequence': sequence}
    result = commercial.estimate(lines, terms, rules)
    assert result['patient_cents'] == expected
    assert tuple(result[key] for key in ('charged_deductible_cents', 'charged_copay_cents', 'charged_coinsurance_cents')) == components
    assert result['patient_cents'] + result['plan_cents'] == 12000
    with pytest.raises(commercial.CommercialError, match='Separate copay'):
        commercial.estimate(lines, {**terms, 'copay_limit_relation': None}, rules)


def test_calculation_audit_links_line_handles_without_private_payload():
    import json
    import logging
    from app.insurance import prebooking_trace
    from app.logs.collection_audit import logger

    events = []
    class Capture(logging.Handler):
        def emit(self, record):
            events.append(json.loads(record.getMessage()))
    capture = Capture()
    logger.addHandler(capture)
    try:
        prebooking_trace.calculation({'_pricing_scope': {'priced_rows': {
            '99213:0': {'id': '99213:0', 'allowed_cents': 10000, 'allowed_basis': 'payer_fee_schedule',
                        'benefits': {'selected_benefit_ids': ['plans[0].benefits.coInsurance[2]'],
                                     'diagnosis_rejected_ids': ['plans[0].benefits.coPayment[3]', 'private-member-identifier'],
                                     'coinsurance_percent': '20', 'member_id': 'private-member-identifier'},
                        'calculation': {'patient_cents': 2000, 'plan_cents': 8000, 'charged_coinsurance_cents': 2000}},
            '95886:1': {'id': '95886:1', 'allowed_cents': 5000, 'benefits': {'selected_benefit_ids': None},
                        'calculation': {'patient_cents': 1000, 'plan_cents': 4000}}}},
            'collection': {'amount_cents': 3000, 'basis': 'anticipated_services'}})
    finally:
        logger.removeHandler(capture)
    line = [event for event in events if event['event'] == 'prebooking_calculation_line']
    assert [event['tool_arguments']['line'] for event in line] == ['99213:0', '95886:1']
    assert line[0]['financial_values']['patient_cents'] == 2000
    assert line[0]['financial_values']['coinsurance_percent'] == '20'
    assert line[0]['evidence_paths'] == ['plans[0].benefits.coInsurance[2]']
    rejected = next(event for event in events if event['event'] == 'prebooking_calculation_evidence')
    assert rejected['tool_arguments']['line'] == '99213:0'
    assert rejected['reason_code'] == 'diagnosis_mismatch'
    assert rejected['evidence_paths'] == ['plans[0].benefits.coPayment[3]']
    assert 'private-member-identifier' not in json.dumps(events)


def test_bound_commercial_scope_prioritizes_exact_service_reply_without_discarding_other_sources():
    from app.insurance import prebooking_financial_tools
    tools = dict.fromkeys(('targeted_service_inquiry', 'inspect_raw_271', 'find_public_documents', 'read_clinical_library'))
    current = {'_pricing_scope': {'benefits': {'active': True, 'network_status': 'in_network',
        'network_source': 'clinic_library_contract'}, 'comparison': {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}}}
    current["collection_blocker"] = "The payer reported a potentially controlling out-of-pocket balance."
    assert set(prebooking_financial_tools.prioritize_exact_service(tools, current, {'deductible', 'out_of_pocket'})) == {'targeted_service_inquiry', 'inspect_raw_271'}
    assert prebooking_financial_tools.prioritize_exact_service(tools, current, {'cost_sharing', 'billing_protection'}) == tools
    current['_pricing_scope']['arrival_scenarios'] = [{'minimum_cents': 1000}]
    assert prebooking_financial_tools.prioritize_exact_service(tools, current, {'cost_sharing'}) == tools
