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


@pytest.mark.parametrize('selected', [None, SELECTED])
def test_exact_cms_receipt_recovers_route_for_mbi_without_selected_medicare(monkeypatch, selected):
    from app.insurance import prebooking_patient_route as evidence
    details = {**DETAILS, 'member_id': '1AA2DD3CC45'}
    cms = {'stediId': 'JDNSN', 'primaryPayerId': 'CMS', 'displayName': 'CMS',
           'transactionSupport': {'eligibilityCheck': 'ENROLLMENT_REQUIRED'}}
    monkeypatch.setattr(evidence, 'retained_matches', lambda *_: [evidence.Candidate('CMS', None,
        {'given_name': 'Jane', 'family_name': 'Example', 'relationship': 'self'})])
    monkeypatch.setattr(evidence, 'card_matches', lambda *_: [])
    monkeypatch.setattr(evidence.stedi_payers, 'search_payer', AsyncMock(return_value=cms))
    recovered, payer = asyncio.run(prebooking_payer_selection.reconcile_patient_route('clinic', details, selected, 'key'))
    assert payer == cms
    assert recovered['given_name'] == 'Jane' and recovered['payer_id'] == 'JDNSN'


@pytest.mark.parametrize('member', ['000123456789', '1AA2DD3CC45'])
def test_exact_manager_lookup_does_not_depend_on_letter_prefix(monkeypatch, member):
    from app.insurance import prebooking_patient_route as evidence
    details = {**DETAILS, 'member_id': member}
    monkeypatch.setattr(evidence, 'retained', AsyncMock(return_value=None))
    route = ALTERNATE if member.startswith('0') else {'stediId': 'JDNSN', 'primaryPayerId': 'CMS'}
    manager = AsyncMock(return_value=({**details, 'given_name': 'Jane', 'family_name': 'Example'}, route))
    monkeypatch.setattr(evidence, 'recent_receipts', manager)
    recovered, payer = asyncio.run(prebooking_payer_selection.reconcile_patient_route('clinic', details, None, 'key',
        allowed_npis={'1234567893'}, rendering_npi='1234567893'))
    assert payer == route
    assert recovered['given_name'] == 'Jane'
    assert manager.await_args.kwargs['allow_pattern'] is False


def test_mbi_format_alone_does_not_assign_original_medicare(monkeypatch):
    from app.insurance import prebooking_patient_route as evidence
    details = {**DETAILS, 'member_id': '1AA2DD3CC45'}
    monkeypatch.setattr(evidence, 'retained', AsyncMock(return_value=None))
    monkeypatch.setattr(evidence, 'recent_receipts', AsyncMock(return_value=None))
    directory = AsyncMock()
    monkeypatch.setattr(evidence.stedi_payers, 'search_payer', directory)
    recovered, payer = asyncio.run(prebooking_payer_selection.reconcile_patient_route('clinic', details, None, 'key',
        allowed_npis={'1234567893'}, rendering_npi='1234567893'))
    assert payer is None and not recovered['given_name']
    directory.assert_not_called()


def test_named_exact_receipt_is_reused_only_after_independent_binding(monkeypatch):
    from app.insurance import prebooking_patient_route as evidence, prebooking
    patient = {**DETAILS, 'given_name': 'Jane', 'family_name': 'Example'}
    response = {'id': 'ec_safe', 'payerId': '60054', 'provider': {'npi': '1234567893'},
                'subscriber': {'memberId': DETAILS['member_id'], 'dateOfBirth': DETAILS['birth_date'],
                               'name': {'person': {'firstName': 'Jane', 'lastName': 'Example'}}}, 'plans': [{}]}
    original = prebooking.request_body(patient, ALTERNATE, {'npi': '1234567893'}, service_date='2026-12-20')
    candidate = evidence._receipt_candidate(response, DETAILS, {'request': original, 'payload': response})
    monkeypatch.setattr(evidence.stedi_payers, 'search_payer', AsyncMock(return_value=ALTERNATE))
    revised, payer = asyncio.run(evidence._resolve_candidate([candidate], DETAILS, SELECTED, 'key', npi='1234567893', day='2026-12-20'))
    assert revised['given_name'] == 'Jane'
    assert revised['_prebooking_prior_general_reply']['payload']['id'] == 'ec_safe'
    # Wrong date and other patient scope are still not reconciled.
    wrong_date, _ = asyncio.run(evidence._resolve_candidate([candidate], DETAILS, SELECTED, 'key', npi='1234567893', day='2026-12-21'))
    assert '_prebooking_prior_general_reply' not in wrong_date


@pytest.mark.parametrize('status', ['1', '6'])
def test_legacy_cms_mac_response_is_route_evidence_only(status):
    from app.insurance import prebooking_patient_route as evidence

    details = {**DETAILS, 'member_id': '1AA2DD3CC45'}
    payload = {'payerId': '04412', 'payer': {'name': 'CMS'},
               'provider': {'npi': '1234567893'},
               'subscriber': {'memberId': details['member_id'], 'dateOfBirth': details['birth_date'],
                              'name': {'person': {'firstName': 'Jane', 'lastName': 'Example'}}},
               'benefitsInformation': [{'code': status, 'insuranceTypeCode': 'MB', 'serviceTypeCodes': ['30']}]}
    result = evidence._receipt_candidate(payload, details)
    assert result.payer_id == 'CMS' and result.details['given_name'] == 'Jane'
    assert not evidence.stedi_payers.original_medicare_271({**payload, 'payer': {'name': 'Other'}})
    assert not evidence.stedi_payers.original_medicare_271({**payload, 'benefitsInformation': [{'code': status, 'insuranceTypeCode': 'MA', 'serviceTypeCodes': ['30']}]})


def test_conflicting_nameless_receipts_remain_hold_after_bound_name_recovery(monkeypatch):
    from app.insurance import prebooking_patient_route as evidence, prebooking_recovery, prebooking

    npi = '1234567893'
    day = '2026-12-20'
    original = prebooking.request_body(DETAILS, ALTERNATE, {'npi': npi}, service_date=day)
    first = {'id': 'ec_first', 'payerId': '60054', 'provider': {'npi': npi},
             'subscriber': {'memberId': DETAILS['member_id'], 'dateOfBirth': DETAILS['birth_date'],
                            'name': {'person': {'firstName': 'Jane', 'lastName': 'Example'}}}, 'plans': [{}]}
    second = {**first, 'id': 'ec_second', 'plans': [{'different_benefits': True}]}
    candidates = [evidence._receipt_candidate(payload, DETAILS, {'request': original, 'payload': payload})
                  for payload in (first, second)]
    monkeypatch.setattr(evidence.stedi_payers, 'search_payer', AsyncMock(return_value=ALTERNATE))
    revised, payer = asyncio.run(evidence._resolve_candidate(candidates, DETAILS, SELECTED, 'key', npi=npi, day=day))
    client = AsyncMock()
    _, result = asyncio.run(prebooking_recovery.general_check(client, revised.copy(), payer, npi, None, 'key', day, []))
    assert result['outcome'] == 'retained_receipt_conflict'
    assert result['receipt_ids'] == ['ec_first', 'ec_second']
    assert '_scope' not in result
    client.check.assert_not_called()
    assert evidence.consume_prior(revised.copy(), payer, {'npi': npi}, '2026-12-21') is None


@pytest.mark.parametrize('explicit,dated_proof,expected', [(False, True, True), (False, False, False), (True, True, False)])
def test_text_only_insurer_can_choose_unique_date_bound_alternate(monkeypatch, explicit, dated_proof, expected):
    from app.insurance import prebooking_patient_route as evidence
    details = {**DETAILS, 'member_id': '123456789', 'insurer_text': 'Blue Cross', 'payer_id': 'BLUE' if explicit else ''}
    monkeypatch.setattr(evidence, 'retained', AsyncMock(return_value=None))
    revised = {**details, 'given_name': 'Jane', 'family_name': 'Example'}
    if dated_proof:
        revised['_prebooking_route_recovery_outcome'] = 'exact_date_bound_route'
    lookup = AsyncMock(return_value=(revised, ALTERNATE))
    monkeypatch.setattr(evidence, 'recent_receipts', lookup)
    actual, payer = asyncio.run(prebooking_payer_selection.reconcile_patient_route('clinic', details, SELECTED,
        'key', '2026-12-21', allowed_npis={'1234567893'}, rendering_npi='1234567893'))
    assert (payer == ALTERNATE) is expected
    if explicit:
        lookup.assert_not_awaited()
    else:
        assert lookup.await_args.kwargs['route_day_only'] is True
        assert not lookup.await_args.kwargs.get('allow_pattern')


@pytest.mark.parametrize('defect', [None, 'date', 'dob', 'rendering_npi', 'inactive', 'wrong_request_payer', 'exact_general_conflict', 'malformed_page'])
def test_dated_route_only_receipt_cannot_supply_unmatched_financial_scope(monkeypatch, defect):
    import httpx
    from app.insurance import prebooking_patient_route as evidence, prebooking
    day, npi = '2026-12-21', '1234567893'
    details = {**DETAILS, 'member_id': '123456789'}
    patient = {**details, 'given_name': 'Jane', 'family_name': 'Example'}
    original = prebooking.request_body(patient, ALTERNATE, {'npi': npi},
        service_type='30' if defect == 'exact_general_conflict' else '98', service_date=day)
    response = {'id': 'ec_safe', 'payerId': '60054', 'provider': {'npi': npi},
        'subscriber': {'memberId': details['member_id'], 'dateOfBirth': details['birth_date'],
                       'name': {'person': {'firstName': 'Jane', 'lastName': 'Example'}}},
        'plans': [{'benefits': {'statuses': [{'status': 'ACTIVE_COVERAGE',
            'service': {'system': 'STC', 'value': '30'}, 'dates': {'service': {'start': day}}}]}}]}
    if defect == 'date':
        original['encounter']['dates']['service']['start'] = '2026-12-20'
    elif defect == 'dob':
        original['subscriber']['dateOfBirth'] = '1980-01-02'
    elif defect == 'rendering_npi':
        original['provider']['npi'] = '1234567890'
        response['provider']['npi'] = '1234567890'
    elif defect == 'inactive':
        response['plans'][0]['benefits']['statuses'][0]['status'] = 'INACTIVE_COVERAGE'
    elif defect == 'wrong_request_payer':
        original['payerId'] = 'BLUE'
    def handler(request):
        if request.url.path.endswith('/v4/request'):
            return httpx.Response(200, json={'document': original})
        if request.url.path.endswith('/v4/response'):
            if 'ec_inactive' in request.url.path:
                return httpx.Response(200, json={'document': {**response, 'id': 'ec_inactive', 'plans': [
                    {'benefits': {'statuses': [{'status': 'INACTIVE_COVERAGE', 'service': {'system': 'STC', 'value': '30'},
                                               'dates': {'service': {'start': day}}}]}}]}})
            return httpx.Response(200, json={'document': response})
        if defect == 'malformed_page' and request.url.params.get('pageToken'):
            return httpx.Response(200, json={'invalid': []})
        ids = ['ec_safe', 'ec_inactive'] if defect == 'exact_general_conflict' else ['ec_safe']
        return httpx.Response(200, json={'items': [{'id': receipt, 'subscriberMemberId': details['member_id'],
            'provider': {'npi': original['provider']['npi']}, 'submittedAt': day+'T12:00:00Z'} for receipt in ids],
            **({'nextPageToken': 'next'} if defect == 'malformed_page' else {})})
    init = httpx.AsyncClient
    monkeypatch.setattr(evidence.httpx, 'AsyncClient', lambda **kwargs: init(transport=httpx.MockTransport(handler), **kwargs))
    monkeypatch.setattr(evidence.stedi_payers, 'search_payer', AsyncMock(return_value=ALTERNATE))
    revised = asyncio.run(evidence.recent_receipts(details, SELECTED, 'key', {npi, '1234567890'}, npi=npi, day=day, route_day_only=True))
    if defect and defect != 'exact_general_conflict':
        assert revised is None
    else:
        bound, payer = revised
        assert payer == ALTERNATE and bound['_prebooking_route_recovery_outcome'] == 'exact_date_bound_route'
        assert '_prebooking_prior_general_reply' not in bound  # Financial lookup must consider all exact replies.


@pytest.mark.parametrize('source, defect', [
    ('subscriber', None), ('plan', None), ('benefit', None), ('raw', None), ('plan', 'metadata_dob_missing'),
    ('subscriber', 'wrong_dob'),
    ('plan', 'wrong_request_dob'), ('plan', 'wrong_provider'), ('benefit', 'wrong_member'),
    ('plan', 'conflicting_alias'), ('subscriber', 'wrong_mbi'), ('plan', 'payer_rejection'),
    ('raw', 'conflicting_alias'), ('raw', 'related_entity_alias'), ('plan', 'selected_commercial'),
    ('plan', 'nested_only_alias'),
])
def test_manager_recovers_medicare_names_from_a_different_policy_without_reusing_benefits(monkeypatch, source, defect):
    import httpx
    from app.insurance import prebooking_patient_route as evidence

    mbi = '1AA2DD3CC45'
    cms = {'stediId': 'JDNSN', 'primaryPayerId': 'CMS', 'displayName': 'Original Medicare',
           'transactionSupport': {'eligibilityCheck': 'ENROLLMENT_REQUIRED'}}
    details = {**DETAILS, 'member_id': mbi}
    npi = '1234567893'
    original = {'payerId': 'AETNA', 'provider': {'npi': npi}, 'subscriber': {
        'memberId': 'OTHERPOLICY123', 'dateOfBirth': details['birth_date'],
        'name': {'person': {'firstName': 'Jane', 'lastName': 'Example'}}}}
    payload = {'id': 'ec_other', 'payerId': 'AETNA', 'provider': {'npi': npi},
               'subscriber': {**original['subscriber']}, 'plans': [{'name': 'Example Medicare Advantage PPO'}]}
    if source == 'subscriber':
        payload['subscriber']['additionalInformation'] = {'mbi': mbi}
    elif source == 'plan':
        payload['planInformation'] = {'hicNumber': mbi}
    elif source == 'benefit':
        payload['benefitsInformation'] = [{'code': 'R', 'serviceTypeCodes': ['30'],
                                           'benefitsAdditionalInformation': {'hicNumber': mbi}}]
    else:
        reference = f'REF*F6*{mbi}~'
        if defect == 'related_entity_alias':
            reference = f'LS*2120~NM1*PR*2*RELATED*****PI*OTHER~{reference}LE*2120~'
        payload['x12'] = ('ST*271*0001~HL*1**20*1~NM1*PR*2*EXAMPLE*****PI*AETNA~'
                          f'HL*2*1*21*1~NM1*1P*2*CLINIC*****XX*{npi}~HL*3*2*22*0~'
                          'NM1*IL*1*Example*Jane****MI*OTHERPOLICY123~DMG*D8*19800101~'
                          f'{reference}SE*10*0001~')
    if defect == 'wrong_dob': payload['subscriber']['dateOfBirth'] = '1980-01-02'
    if defect == 'wrong_request_dob': original['subscriber']['dateOfBirth'] = '1980-01-02'
    if defect == 'wrong_provider': payload['provider'] = {'npi': '1234567890'}
    if defect == 'wrong_member': payload['subscriber']['memberId'] = 'DIFFERENT'
    if defect == 'conflicting_alias': payload['subscriber']['additionalInformation'] = {'mbi': '2AA2DD3CC45'}
    if defect == 'wrong_mbi': payload['subscriber']['additionalInformation'] = {'mbi': '2AA2DD3CC45'}
    if defect == 'payer_rejection': payload['errors'] = [{'code': '73'}]
    if defect == 'nested_only_alias':
        payload['_service_payloads'] = {'98': {**payload}}
        del payload['planInformation']
    def handle(request):
        assert request.method == 'GET'
        if request.url.path.endswith('/v4/request'):
            return httpx.Response(200, json={'document': original})
        if request.url.path.endswith('/v4/response'):
            return httpx.Response(200, json={'document': payload})
        return httpx.Response(200, json={'items': [{'id': 'ec_other', 'subscriberMemberId': 'OTHERPOLICY123',
            'subscriberDateOfBirth': None if defect == 'metadata_dob_missing' else details['birth_date'],
            'provider': {'npi': npi}, 'payerId': 'AETNA'}]})
    init = httpx.AsyncClient
    monkeypatch.setattr(evidence.httpx, 'AsyncClient', lambda **kwargs: init(transport=httpx.MockTransport(handle), **kwargs))
    monkeypatch.setattr(evidence.stedi_payers, 'search_payer', AsyncMock(return_value=cms))
    found = asyncio.run(evidence.recent_receipts(details, SELECTED if defect == 'selected_commercial' else cms,
                                                'key', {npi}, npi=npi, billing_npi=npi))
    if defect and defect != 'metadata_dob_missing':
        assert found is None
    else:
        resolved, payer = found
        assert payer == cms and resolved['member_id'] == mbi
        assert (resolved['given_name'], resolved['family_name']) == ('Jane', 'Example')
        assert '_prebooking_prior_general_reply' not in resolved


def test_clinic_identity_recovers_embedded_mbi_in_checksum_verified_saved_271(monkeypatch):
    from app.insurance import prebooking_identity as evidence, prebooking_medicare_alias
    from app.core import object_store, prebooking_identity_store as store

    cms = {'stediId': 'JDNSN', 'primaryPayerId': 'CMS'}
    details = {**DETAILS, 'member_id': '1AA2DD3CC45'}
    payload = {'payerId': 'OLDMA', 'provider': {'npi': '1234567893'}, 'subscriber': {
        'memberId': 'OTHERPOLICY123', 'dateOfBirth': details['birth_date'],
        'name': {'person': {'firstName': 'Jane', 'lastName': 'Example'}},
        'additionalInformation': {'mbi': details['member_id']}}, 'plans': [{}]}
    row = {'practice_id': 'clinic', 'id': 'retained-case', 'object_key': 'clinic-owned', 'digest': 'digest',
           'original_member': 'OTHERPOLICY123', 'original_dob': details['birth_date'],
           'original_provider': '1234567893', 'original_payer': 'OLDMA',
           'original_first': 'Jane', 'original_last': 'Example'}
    monkeypatch.setattr(store, 'historical_responses', lambda *_: [])
    monkeypatch.setattr(store, 'historical_birth_responses', lambda practices, dob: [row] if practices == ['clinic'] and dob == details['birth_date'] else [])
    monkeypatch.setattr(object_store, 'owns_staff_document', lambda key, practice, case: (key, practice, case) == ('clinic-owned', 'clinic', 'retained-case'))
    monkeypatch.setattr(object_store, 'verified_json', lambda key, digest: payload if (key, digest) == ('clinic-owned', 'digest') else None)
    monkeypatch.setattr(evidence, '_intake_names', lambda *_: [])
    monkeypatch.setattr(evidence, '_recent', lambda *_: [])
    monkeypatch.setattr(evidence.prebooking_ecw, 'corroborate', AsyncMock(return_value=None))
    found = asyncio.run(evidence.resolve('clinic', details, cms, '2026-12-21'))
    assert found.outcome == 'matched' and found.retained_payer_identity
    assert found.details == {'given_name': 'Jane', 'family_name': 'Example', 'relationship': 'self'}
    # The candidate cannot acquire old payer, member or financial fields.
    assert prebooking_medicare_alias.candidate(payload, {**details, 'birth_date': '1980-01-02'}) is None
    assert prebooking_medicare_alias.candidate(payload, {**details, 'given_name': 'Different'}) is None
    for field, value in (('original_member', 'WRONG'), ('original_dob', '1980-01-02'),
                         ('original_provider', '1234567890'), ('original_payer', 'WRONG'),
                         ('original_first', 'Different')):
        monkeypatch.setattr(store, 'historical_birth_responses', lambda *_: [{**row, field: value}])
        assert prebooking_medicare_alias.retained_matches(['clinic'], details) == []


def test_reverse_mbi_search_checks_missing_metadata_birth_dates_before_requesting_patient_names(monkeypatch):
    import httpx
    from app.insurance import prebooking_patient_route as evidence

    mbi, npi = '1AA2DD3CC45', '1234567893'
    details = {**DETAILS, 'member_id': mbi}
    cms = {'stediId': 'JDNSN', 'primaryPayerId': 'CMS', 'transactionSupport': {'eligibilityCheck': 'ENROLLMENT_REQUIRED'}}
    ids = [f'ec_{i:02d}' for i in range(41)]
    request_reads, response_reads = [], []
    def handle(req):
        assert req.method == 'GET'
        if req.url.path.endswith('/v4/request'):
            receipt = req.url.path.split('/')[-3]
            request_reads.append(receipt)
            return httpx.Response(200, json={'document': {'payerId': 'AETNA', 'provider': {'npi': npi}, 'subscriber': {
                'memberId': receipt, 'dateOfBirth': details['birth_date'] if receipt == ids[-1] else '1980-01-02',
                'name': {'person': {'firstName': 'Jane', 'lastName': 'Example'}}}}})
        if req.url.path.endswith('/v4/response'):
            receipt = req.url.path.split('/')[-3]
            response_reads.append(receipt)
            assert receipt == ids[-1]
            return httpx.Response(200, json={'document': {'id': receipt, 'payerId': 'AETNA', 'provider': {'npi': npi},
                'subscriber': {'memberId': receipt, 'dateOfBirth': details['birth_date'],
                    'name': {'person': {'firstName': 'Jane', 'lastName': 'Example'}}, 'additionalInformation': {'mbi': mbi}}}})
        return httpx.Response(200, json={'items': [{'id': rid, 'subscriberMemberId': rid,
                                                    'provider': {'npi': npi}} for rid in ids]})
    init = httpx.AsyncClient
    monkeypatch.setattr(evidence.httpx, 'AsyncClient', lambda **kwargs: init(transport=httpx.MockTransport(handle), **kwargs))
    monkeypatch.setattr(evidence.stedi_payers, 'search_payer', AsyncMock(return_value=cms))
    resolved, route = asyncio.run(evidence.recent_receipts(details, cms, 'key', {npi}))
    assert route == cms and resolved['given_name'] == 'Jane' and resolved['member_id'] == mbi
    assert sorted(request_reads) == sorted(ids) and response_reads == [ids[-1]]


@pytest.mark.parametrize('different', ['none', 'other_dob', 'other_provider', 'dependent', 'wrong_payer'])
def test_birth_date_reversal_requires_verified_prior_subscriber(different):
    from app.insurance import prebooking_patient_route as evidence

    entered = {**DETAILS, 'birth_date': '1980-04-08'}
    request = {'payerId': 'BLUE', 'provider': {'npi': '1234567890'},
               'subscriber': {'memberId': DETAILS['member_id'], 'dateOfBirth': '1980-08-04'}}
    payload = {**request, 'subscriber': {**request['subscriber'], 'name': {'person': {'firstName': 'Jane', 'lastName': 'Example'}}},
               'plans': [{'benefitsInformation': [{'code': '1'}]}]}
    if different == 'other_dob':
        payload['subscriber']['dateOfBirth'] = '1980-08-05'
    elif different == 'other_provider':
        payload['provider'] = {'npi': '9999999999'}
    elif different == 'dependent':
        payload['dependent'] = {'dateOfBirth': '1980-08-04'}
    elif different == 'wrong_payer':
        payload['payerId'] = 'OTHER'
    assert evidence.verified_birth_date_transposition([{'request': request, 'payload': payload}], entered, SELECTED) is (different == 'none')
    assert entered['given_name'] == '' and entered['birth_date'] == '1980-04-08'


def test_commercial_retained_271_recovers_raw_names_and_rejects_conflicts(monkeypatch):
    from app.insurance import prebooking_patient_route as evidence, prebooking_identity
    from testing.test_prebooking_financial_agent import PERSON, PAYER, RAW, payer_response

    payload = payer_response('30', x12=RAW)
    payload['subscriber'].pop('name')
    entered = {**PERSON, 'given_name': '', 'family_name': ''}
    candidate = evidence._receipt_candidate(payload, entered)
    assert candidate and candidate.details['given_name'] == 'PAT'
    monkeypatch.setattr(prebooking_identity.object_store, 'owns_staff_document', lambda *_: True)
    monkeypatch.setattr(prebooking_identity.object_store, 'verified_json', lambda *_: payload)
    row = {'practice_id': 'fixture', 'id': 'fixture', 'object_key': 'case', 'digest': 'checksum'}
    result, _ = prebooking_identity._historical_candidate(row, entered, PAYER)
    assert result and result['family_name'] == 'EXAMPLE'
    payload['subscriber']['name'] = {'person': {'firstName': 'Unrelated', 'lastName': 'Other'}}
    assert evidence._receipt_candidate(payload, entered) is None
    assert prebooking_identity._historical_candidate(row, entered, PAYER)[0] is None
